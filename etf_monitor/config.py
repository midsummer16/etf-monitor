"""Configuration loading, validation, and safe YAML updating."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import yaml

VALID_GROUPS = {"main", "dividend", "defensive_cash"}
VALID_TIERS = {"high", "medium", "dividend", "cash"}

# Volatility-tiered default bandwidths: (relative_factor, max_absolute_band)
VOLATILITY_BAND_RULES: dict[str, tuple[float, float]] = {
    "high": (0.25, 0.07),
    "medium": (0.18, 0.05),
    "dividend": (0.15, 0.04),
    "cash": (0.0, 0.0),
}


@dataclass
class StrategyConfig:
    """Global rebalancing and anomaly detection settings."""

    min_trade_amount: float = 1000.0
    lot_size: int = 100
    ex_dividend_threshold: float = 0.002


@dataclass
class PaydayConfig:
    """Monthly payday reminder configuration."""

    enabled: bool = True
    day: int = 10


@dataclass
class DefensiveCashConfig:
    """Combined defensive cash bucket configuration (e.g. 511360 + cash)."""

    name: str = "广义现金(短融+现金)"
    target_weight: float = 0.30
    band_abs: float = 0.05
    min_weight: float = 0.25
    max_weight: float = 0.35
    bridge_code: str = "511360"


@dataclass
class DividendStrategyConfig:
    """MA250 BIAS strategy settings for dividend ETFs."""

    ma_period: int = 250
    low_buy_bias: float = -0.03
    deep_buy_bias: float = -0.08
    high_warn_bias: float = 0.15


@dataclass
class HoldingConfig:
    """Single ETF holding configuration."""

    code: str
    name: str
    group: str
    volatility_tier: str
    shares: int
    cost_price: float
    target_weight: float
    min_weight: float
    max_weight: float
    market: Optional[str] = None


@dataclass
class PortfolioConfig:
    """Top-level portfolio configuration."""

    cash: float
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    payday: PaydayConfig = field(default_factory=PaydayConfig)
    defensive_cash: DefensiveCashConfig = field(default_factory=DefensiveCashConfig)
    dividend_strategy: DividendStrategyConfig = field(
        default_factory=DividendStrategyConfig
    )
    holdings: list[HoldingConfig] = field(default_factory=list)
    source_path: Optional[Path] = None


def compute_default_band(target_weight: float, volatility_tier: str) -> float:
    """Compute default half-bandwidth from target weight and volatility tier."""
    rel_factor, max_abs = VOLATILITY_BAND_RULES.get(volatility_tier, (0.18, 0.05))
    if rel_factor <= 0 or target_weight <= 0:
        return 0.0
    return round(min(target_weight * rel_factor, max_abs), 6)


def _normalize_code(raw_code: Any) -> str:
    code = str(raw_code).strip()
    if code.isdigit() and len(code) < 6:
        code = code.zfill(6)
    if not re.fullmatch(r"\d{6}", code):
        raise ValueError(f"Invalid ETF code '{raw_code}': expected 6 digits.")
    return code


def load_config(config_path: str | Path) -> PortfolioConfig:
    """Load and validate portfolio configuration from YAML file."""
    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"Portfolio config not found: {path}")

    with path.open("r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    if not isinstance(raw, dict):
        raise ValueError("Invalid portfolio.yaml: top-level must be a mapping.")

    cash = float(raw.get("cash", 0.0))
    if cash < 0:
        raise ValueError("cash cannot be negative.")

    strat_raw = raw.get("strategy") or {}
    strategy = StrategyConfig(
        min_trade_amount=float(strat_raw.get("min_trade_amount", 1000.0)),
        lot_size=int(strat_raw.get("lot_size", 100)),
        ex_dividend_threshold=float(strat_raw.get("ex_dividend_threshold", 0.002)),
    )
    if strategy.lot_size <= 0:
        raise ValueError("strategy.lot_size must be positive.")
    if strategy.min_trade_amount < 0:
        raise ValueError("strategy.min_trade_amount cannot be negative.")

    payday_raw = raw.get("payday") or {}
    payday = PaydayConfig(
        enabled=bool(payday_raw.get("enabled", True)),
        day=int(payday_raw.get("day", 10)),
    )
    if not (1 <= payday.day <= 31):
        raise ValueError("payday.day must be between 1 and 31.")

    def_raw = raw.get("defensive_cash") or {}
    def_target = float(def_raw.get("target_weight", 0.30))
    def_band = float(def_raw.get("band_abs", 0.05))
    def_min = (
        float(def_raw["min_weight"])
        if def_raw.get("min_weight") is not None
        else round(max(0.0, def_target - def_band), 6)
    )
    def_max = (
        float(def_raw["max_weight"])
        if def_raw.get("max_weight") is not None
        else round(min(1.0, def_target + def_band), 6)
    )
    if def_min > def_target or def_max < def_target:
        raise ValueError("defensive_cash min_weight <= target_weight <= max_weight required.")

    bridge_raw = def_raw.get("bridge_code", "511360")
    bridge_code = _normalize_code(bridge_raw) if bridge_raw else ""

    defensive_cash = DefensiveCashConfig(
        name=str(def_raw.get("name", "广义现金(短融+现金)")),
        target_weight=def_target,
        band_abs=def_band,
        min_weight=def_min,
        max_weight=def_max,
        bridge_code=bridge_code,
    )

    div_raw = raw.get("dividend_strategy") or {}
    dividend_strategy = DividendStrategyConfig(
        ma_period=int(div_raw.get("ma_period", 250)),
        low_buy_bias=float(div_raw.get("low_buy_bias", -0.03)),
        deep_buy_bias=float(div_raw.get("deep_buy_bias", -0.08)),
        high_warn_bias=float(div_raw.get("high_warn_bias", 0.15)),
    )
    if dividend_strategy.ma_period <= 1:
        raise ValueError("dividend_strategy.ma_period must be > 1.")
    if dividend_strategy.deep_buy_bias > dividend_strategy.low_buy_bias:
        raise ValueError("dividend_strategy.deep_buy_bias must be <= low_buy_bias.")

    holdings_raw = raw.get("holdings")
    if not isinstance(holdings_raw, list) or not holdings_raw:
        raise ValueError("holdings must be a non-empty list.")

    holdings: list[HoldingConfig] = []
    seen_codes: set[str] = set()
    equity_weight_sum = 0.0

    for item in holdings_raw:
        if not isinstance(item, dict):
            raise ValueError("Each holding entry must be a mapping.")
        code = _normalize_code(item["code"])
        if code in seen_codes:
            raise ValueError(f"Duplicate holding code: {code}")
        seen_codes.add(code)

        group = str(item.get("group", "main")).strip()
        if group not in VALID_GROUPS:
            raise ValueError(f"Holding {code} has invalid group '{group}'.")

        tier = str(item.get("volatility_tier", "medium")).strip()
        if tier not in VALID_TIERS:
            raise ValueError(f"Holding {code} has invalid volatility_tier '{tier}'.")

        shares = int(item.get("shares", 0))
        cost_price = float(item.get("cost_price", 0.0))
        target_weight = float(item.get("target_weight", 0.0))
        if shares < 0 or cost_price < 0 or target_weight < 0:
            raise ValueError(
                f"Holding {code} cannot have negative shares, cost_price, or target_weight."
            )

        if group == "defensive_cash" and target_weight > 0:
            raise ValueError(
                f"Holding {code} is in defensive_cash; set its target_weight to 0.0 "
                "and configure target_weight under defensive_cash."
            )

        band = compute_default_band(target_weight, tier)
        min_w = (
            float(item["min_weight"])
            if item.get("min_weight") is not None
            else round(max(0.0, target_weight - band), 6)
        )
        max_w = (
            float(item["max_weight"])
            if item.get("max_weight") is not None
            else round(min(1.0, target_weight + band), 6)
        )
        if min_w > target_weight or max_w < target_weight:
            raise ValueError(
                f"Holding {code}: min_weight <= target_weight <= max_weight required."
            )

        market_raw = item.get("market")
        market = str(market_raw).strip().lower() if market_raw else None
        if market and market not in {"sh", "sz"}:
            raise ValueError(f"Holding {code} has invalid market '{market}'.")

        holdings.append(
            HoldingConfig(
                code=code,
                name=str(item.get("name", code)),
                group=group,
                volatility_tier=tier,
                shares=shares,
                cost_price=cost_price,
                target_weight=target_weight,
                min_weight=min_w,
                max_weight=max_w,
                market=market,
            )
        )
        if group in {"main", "dividend"}:
            equity_weight_sum += target_weight

    total_target = equity_weight_sum + defensive_cash.target_weight
    if abs(total_target - 1.0) > 0.005:
        raise ValueError(
            f"Target weights must sum to 1.0 (currently {total_target:.4f}: "
            f"equities={equity_weight_sum:.4f}, defensive_cash={defensive_cash.target_weight:.4f})."
        )

    return PortfolioConfig(
        cash=cash,
        strategy=strategy,
        payday=payday,
        defensive_cash=defensive_cash,
        dividend_strategy=dividend_strategy,
        holdings=holdings,
        source_path=path,
    )


def _replace_yaml_scalar_line(
    lines: list[str],
    start_idx: int,
    end_idx: int,
    key: str,
    new_value_str: str,
) -> bool:
    """Replace scalar field value inside [start_idx, end_idx) preserving comments."""
    pattern = re.compile(rf"^(\s*{re.escape(key)}:\s*)([^#\r\n]*?)(\s*(?:#.*)?)$")
    for idx in range(start_idx, end_idx):
        m = pattern.match(lines[idx])
        if m:
            prefix, _old, suffix = m.groups()
            lines[idx] = f"{prefix}{new_value_str}{suffix}\n"
            return True
    return False


def update_portfolio_file(
    config_path: str | Path,
    *,
    code: Optional[str] = None,
    shares: Optional[int] = None,
    add_shares: Optional[int] = None,
    cost_price: Optional[float] = None,
    buy_price: Optional[float] = None,
    cash: Optional[float] = None,
    add_cash: Optional[float] = None,
    deduct_cash: bool = False,
) -> dict[str, Any]:
    """Update cash and/or a holding's shares and cost_price in portfolio.yaml.

    Preserves existing YAML comments when standard field lines are present.
    Returns a summary dict of old and new values.
    """
    path = Path(config_path)
    cfg = load_config(path)
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)

    summary: dict[str, Any] = {"config_path": str(path)}
    new_cash = cfg.cash

    if cash is not None and add_cash is not None:
        raise ValueError("Cannot specify both cash and add_cash.")
    if shares is not None and add_shares is not None:
        raise ValueError("Cannot specify both shares and add_shares.")

    if cash is not None:
        if cash < 0:
            raise ValueError("cash cannot be negative.")
        new_cash = round(float(cash), 2)
    elif add_cash is not None:
        new_cash = round(cfg.cash + float(add_cash), 2)
        if new_cash < 0:
            raise ValueError(f"Resulting cash would be negative ({new_cash:.2f}).")

    if code is not None:
        norm_code = _normalize_code(code)
        target_holding = next((h for h in cfg.holdings if h.code == norm_code), None)
        if target_holding is None:
            raise ValueError(f"Holding code {norm_code} not found in {path}.")

        old_shares = target_holding.shares
        old_cost = target_holding.cost_price
        new_shares = old_shares
        new_cost = old_cost

        if shares is not None:
            if shares < 0:
                raise ValueError("shares cannot be negative.")
            new_shares = int(shares)
        elif add_shares is not None:
            new_shares = old_shares + int(add_shares)
            if new_shares < 0:
                raise ValueError(
                    f"Cannot reduce {norm_code} shares below 0 "
                    f"(held {old_shares}, delta {add_shares})."
                )

        if cost_price is not None:
            if cost_price < 0:
                raise ValueError("cost_price cannot be negative.")
            new_cost = round(float(cost_price), 4)
        elif add_shares is not None and buy_price is not None:
            if buy_price < 0:
                raise ValueError("buy_price cannot be negative.")
            if add_shares > 0 and new_shares > 0:
                total_cost = old_shares * old_cost + add_shares * float(buy_price)
                new_cost = round(total_cost / new_shares, 4)
            elif new_shares == 0:
                new_cost = 0.0

        if deduct_cash and add_shares is not None:
            trade_price = buy_price if buy_price is not None else cost_price
            if trade_price is None:
                raise ValueError(
                    "deduct_cash requires --buy-price or --cost when using --add-shares."
                )
            new_cash = round(new_cash - (add_shares * float(trade_price)), 2)
            if new_cash < 0:
                raise ValueError(
                    f"Insufficient cash after trade: resulting cash would be {new_cash:.2f}."
                )

        # Locate the holding block in YAML lines
        code_re = re.compile(rf'^\s*-\s*code:\s*["\']?{re.escape(norm_code)}["\']?\s*(?:#.*)?$')
        next_item_re = re.compile(r"^\s*-\s*code:\s*")
        start_idx = None
        for idx, line in enumerate(lines):
            if code_re.match(line.rstrip("\r\n")):
                start_idx = idx
                break
        if start_idx is None:
            raise ValueError(f"Could not locate holding block for {norm_code} in {path}.")

        end_idx = len(lines)
        for idx in range(start_idx + 1, len(lines)):
            if next_item_re.match(lines[idx]) or (
                lines[idx].strip()
                and not lines[idx].startswith(" ")
                and not lines[idx].lstrip().startswith("#")
            ):
                end_idx = idx
                break

        if not _replace_yaml_scalar_line(lines, start_idx, end_idx, "shares", str(new_shares)):
            raise ValueError(f"Could not locate 'shares:' line for {norm_code} in {path}.")
        if not _replace_yaml_scalar_line(
            lines, start_idx, end_idx, "cost_price", f"{new_cost:.4f}".rstrip("0").rstrip(".") or "0.0"
        ):
            raise ValueError(f"Could not locate 'cost_price:' line for {norm_code} in {path}.")

        summary["holding"] = {
            "code": norm_code,
            "name": target_holding.name,
            "old_shares": old_shares,
            "new_shares": new_shares,
            "old_cost_price": old_cost,
            "new_cost_price": new_cost,
        }

    if new_cash != cfg.cash or cash is not None or add_cash is not None or deduct_cash:
        if not _replace_yaml_scalar_line(lines, 0, len(lines), "cash", f"{new_cash:.2f}"):
            raise ValueError(f"Could not locate top-level 'cash:' line in {path}.")
        summary["cash"] = {"old_cash": cfg.cash, "new_cash": new_cash}

    path.write_text("".join(lines), encoding="utf-8")
    # Re-validate after writing
    load_config(path)
    return summary
