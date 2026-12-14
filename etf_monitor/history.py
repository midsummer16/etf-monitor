"""Daily snapshot persistence, weekly comparison, and notification state store."""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

from etf_monitor.strategy import EvaluationResult

CSV_HEADERS = [
    "date",
    "total_assets",
    "total_cost",
    "total_pnl",
    "total_pnl_pct",
    "cash",
    "holdings_json",
]


@dataclass
class HistoryRow:
    """One daily portfolio snapshot loaded from history.csv."""

    snapshot_date: date
    total_assets: float
    total_cost: float
    total_pnl: float
    total_pnl_pct: float
    cash: float
    holdings: dict[str, dict[str, Any]]


@dataclass
class HoldingWeeklyDelta:
    """Weekly price and PnL change for one ETF."""

    code: str
    name: str
    prev_price: Optional[float]
    curr_price: float
    price_chg_pct: Optional[float]
    pnl_delta: Optional[float]


@dataclass
class WeeklyComparison:
    """Week-over-week comparison against previous week's last snapshot."""

    baseline_date: date
    prev_total_assets: float
    curr_total_assets: float
    assets_delta: float
    assets_delta_pct: Optional[float]
    prev_total_pnl: float
    curr_total_pnl: float
    pnl_delta: float
    holdings: list[HoldingWeeklyDelta]


def load_history(history_path: str | Path) -> list[HistoryRow]:
    """Load all daily snapshots sorted ascending by date."""
    path = Path(history_path)
    if not path.exists():
        return []

    rows: list[HistoryRow] = []
    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for item in reader:
            if not item.get("date"):
                continue
            holdings_map = json.loads(item.get("holdings_json") or "{}")
            rows.append(
                HistoryRow(
                    snapshot_date=date.fromisoformat(item["date"].strip()),
                    total_assets=float(item["total_assets"]),
                    total_cost=float(item["total_cost"]),
                    total_pnl=float(item["total_pnl"]),
                    total_pnl_pct=float(item["total_pnl_pct"]),
                    cash=float(item["cash"]),
                    holdings=holdings_map,
                )
            )
    rows.sort(key=lambda r: r.snapshot_date)
    return rows


def append_snapshot(history_path: str | Path, evaluation: EvaluationResult) -> None:
    """Upsert today's snapshot into history.csv (skips empty 0-asset portfolios)."""
    if evaluation.is_empty_portfolio:
        return

    path = Path(history_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    holdings_payload = {
        h.code: {
            "name": h.name,
            "shares": h.shares,
            "price": round(h.price, 4),
            "market_value": round(h.market_value, 2),
            "pnl": round(h.pnl, 2),
            "weight": round(h.weight, 6),
        }
        for h in evaluation.holdings
    }
    new_row = HistoryRow(
        snapshot_date=evaluation.as_of_date,
        total_assets=round(evaluation.total_assets, 2),
        total_cost=round(evaluation.total_cost, 2),
        total_pnl=round(evaluation.total_pnl, 2),
        total_pnl_pct=round(evaluation.total_pnl_pct, 6),
        cash=round(evaluation.cash, 2),
        holdings=holdings_payload,
    )

    existing = {r.snapshot_date: r for r in load_history(path)}
    existing[new_row.snapshot_date] = new_row
    ordered = sorted(existing.values(), key=lambda r: r.snapshot_date)

    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_HEADERS)
        for r in ordered:
            writer.writerow(
                [
                    r.snapshot_date.isoformat(),
                    f"{r.total_assets:.2f}",
                    f"{r.total_cost:.2f}",
                    f"{r.total_pnl:.2f}",
                    f"{r.total_pnl_pct:.6f}",
                    f"{r.cash:.2f}",
                    json.dumps(r.holdings, ensure_ascii=False, separators=(",", ":")),
                ]
            )


def get_weekly_comparison(
    history_path: str | Path, evaluation: EvaluationResult
) -> Optional[WeeklyComparison]:
    """Compare current evaluation against the latest snapshot before this Monday."""
    rows = load_history(history_path)
    if not rows:
        return None

    current_monday = evaluation.as_of_date - timedelta(
        days=evaluation.as_of_date.weekday()
    )
    prior_rows = [r for r in rows if r.snapshot_date < current_monday]
    if not prior_rows:
        return None

    base = prior_rows[-1]
    assets_delta = round(evaluation.total_assets - base.total_assets, 2)
    assets_delta_pct = (
        (assets_delta / base.total_assets) if base.total_assets > 0 else None
    )
    pnl_delta = round(evaluation.total_pnl - base.total_pnl, 2)

    holding_deltas: list[HoldingWeeklyDelta] = []
    for h in evaluation.holdings:
        prev = base.holdings.get(h.code)
        prev_price = float(prev["price"]) if prev and prev.get("price") else None
        price_chg_pct = (
            ((h.price - prev_price) / prev_price)
            if prev_price is not None and prev_price > 0
            else None
        )
        prev_pnl = float(prev["pnl"]) if prev and prev.get("pnl") is not None else None
        h_pnl_delta = round(h.pnl - prev_pnl, 2) if prev_pnl is not None else None
        holding_deltas.append(
            HoldingWeeklyDelta(
                code=h.code,
                name=h.name,
                prev_price=prev_price,
                curr_price=h.price,
                price_chg_pct=price_chg_pct,
                pnl_delta=h_pnl_delta,
            )
        )

    return WeeklyComparison(
        baseline_date=base.snapshot_date,
        prev_total_assets=base.total_assets,
        curr_total_assets=evaluation.total_assets,
        assets_delta=assets_delta,
        assets_delta_pct=assets_delta_pct,
        prev_total_pnl=base.total_pnl,
        curr_total_pnl=evaluation.total_pnl,
        pnl_delta=pnl_delta,
        holdings=holding_deltas,
    )


def load_state(state_path: str | Path) -> dict[str, Any]:
    """Load JSON state file (e.g. last_payday_notified)."""
    path = Path(state_path)
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(state_path: str | Path, state: dict[str, Any]) -> None:
    """Persist JSON state file."""
    path = Path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
