"""Markdown and JSON formatting for Hermes chat notifications and CLI output."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import date
from typing import Any, Optional

from etf_monitor.history import WeeklyComparison
from etf_monitor.strategy import AllocationResult, EvaluationResult


def _fmt_pct(val: Optional[float], signed: bool = False) -> str:
    if val is None:
        return "-"
    return f"{val * 100:+.2f}%" if signed else f"{val * 100:.2f}%"


def _fmt_money(val: float, signed: bool = False) -> str:
    return f"{val:+,.2f}" if signed else f"{val:,.2f}"


def _status_badge(status: str) -> str:
    return {
        "ok": "✅ 正常",
        "overweight": "🔴 超上限(卖)",
        "underweight": "🟢 低破限(买)",
        "ignored_small": "⚪ 微偏(<门槛)",
        "cash_component": "🛡️ 防守明细",
    }.get(status, status)


def format_markdown_report(
    evaluation: EvaluationResult,
    trigger_tags: list[str],
    *,
    weekly_diff: Optional[WeeklyComparison] = None,
    payday_notice: Optional[str] = None,
    fetch_errors: Optional[dict[str, str]] = None,
    is_mock: bool = False,
) -> str:
    """Render concise Markdown report optimized for Hermes messaging channels."""
    tags_str = " ".join(f"`[{t}]`" for t in trigger_tags) if trigger_tags else "`[持仓速览]`"
    mock_prefix = "【模拟演练】" if is_mock else ""
    lines: list[str] = [
        f"## {mock_prefix}📊 ETF 持仓监控报告 ({evaluation.as_of_date.isoformat()})",
        f"触发标签：{tags_str}",
        "",
    ]

    if evaluation.is_empty_portfolio:
        lines.extend(
            [
                "> ⚠️ **尚未填写实际持仓与现金**：当前总资产为 `0.00` 元。",
                "> 请编辑 `portfolio.yaml` 填入实际持仓份额 (`shares`)、成本价 (`cost_price`) 和可用现金 (`cash`)，",
                "> 或运行 `python3 monitor.py update --interactive` 录入。",
                "",
            ]
        )

    # Core summary
    lines.extend(
        [
            "### 1. 组合总览",
            f"- **总资产**：`{_fmt_money(evaluation.total_assets)}` 元（持仓市值 `{_fmt_money(evaluation.total_market_value)}` + 现金 `{_fmt_money(evaluation.cash)}`）",
            f"- **累计盈亏**：`{_fmt_money(evaluation.total_pnl, signed=True)}` 元（`{_fmt_pct(evaluation.total_pnl_pct, signed=True)}`）",
            f"- **广义现金**：`{_fmt_money(evaluation.defensive_cash.total_value)}` 元（占比 `{_fmt_pct(evaluation.defensive_cash.weight)}`，目标 `{_fmt_pct(evaluation.defensive_cash.target_weight)}`，区间 `{_fmt_pct(evaluation.defensive_cash.min_weight)}~{_fmt_pct(evaluation.defensive_cash.max_weight)}`）",
            "",
        ]
    )

    # Unified holdings & defensive cash table
    lines.extend(
        [
            "### 2. 持仓与仓位分布（统一总资产分母）",
            "| 标的 | 现价 (日涨跌) | 市值 (元) | 累计盈亏 | 当前占比 | 目标 (区间) | 状态 |",
            "| :--- | ---: | ---: | ---: | ---: | :---: | :--- |",
        ]
    )

    for h in evaluation.holdings:
        if h.group == "defensive_cash":
            continue
        price_str = f"{h.price:.3f} ({_fmt_pct(h.pct_change, signed=True)})"
        pnl_str = f"{_fmt_money(h.pnl, signed=True)} ({_fmt_pct(h.pnl_pct, signed=True)})"
        band_str = f"{_fmt_pct(h.target_weight)} ({_fmt_pct(h.min_weight)}~{_fmt_pct(h.max_weight)})"
        lines.append(
            f"| {h.code} {h.name} | {price_str} | {_fmt_money(h.market_value)} | "
            f"{pnl_str} | {_fmt_pct(h.weight)} | {band_str} | {_status_badge(h.status)} |"
        )

    # Defensive cash components + combined row
    dc = evaluation.defensive_cash
    for h in dc.bridge_holdings:
        price_str = f"{h.price:.3f} ({_fmt_pct(h.pct_change, signed=True)})"
        pnl_str = f"{_fmt_money(h.pnl, signed=True)} ({_fmt_pct(h.pnl_pct, signed=True)})"
        lines.append(
            f"| ↳ {h.code} {h.name} | {price_str} | {_fmt_money(h.market_value)} | "
            f"{pnl_str} | {_fmt_pct(h.weight)} | 并入广义现金 | {_status_badge(h.status)} |"
        )
    lines.append(
        f"| ↳ 可用现金 | - | {_fmt_money(dc.cash)} | - | "
        f"{_fmt_pct(dc.cash / evaluation.total_assets if evaluation.total_assets > 0 else 0.0)} | 并入广义现金 | 🛡️ 防守明细 |"
    )
    dc_band = f"{_fmt_pct(dc.target_weight)} ({_fmt_pct(dc.min_weight)}~{_fmt_pct(dc.max_weight)})"
    lines.append(
        f"| **{dc.name}** | - | **{_fmt_money(dc.total_value)}** | - | "
        f"**{_fmt_pct(dc.weight)}** | {dc_band} | **{_status_badge(dc.status)}** |"
    )
    lines.append("")

    # Dedicated dividend section
    if evaluation.dividend_signals:
        lines.append("### 3. 红利专项监控（前复权年线 MA250 + 仓位共振）")
        for sig in evaluation.dividend_signals:
            ma_str = f"{sig.ma250:.3f}" if sig.ma250 is not None else "N/A"
            bias_str = _fmt_pct(sig.bias250, signed=True) if sig.bias250 is not None else "N/A"
            lines.extend(
                [
                    f"- **{sig.code} {sig.name}**：现价 `{sig.price:.3f}` ｜ 前复权 MA250 `{ma_str}` ｜ 年线乖离率 `{bias_str}`",
                    f"  - 信号判定：{sig.summary}",
                ]
            )
        lines.append("")

    # Actionable rebalance instructions + 511360 bridge
    actions = [h for h in evaluation.holdings if h.rebalance_action is not None]
    if actions or dc.status in {"overweight", "underweight"}:
        lines.append("### 4. 调仓建议清单")
        for h in actions:
            verb = "卖出" if h.rebalance_action == "SELL" else "买入"
            lots = h.rebalance_shares // 100
            lines.append(
                f"- **{verb} `{h.code}` {h.name}**：`{h.rebalance_shares}` 份（`{lots}` 手），"
                f"预估金额 `{_fmt_money(h.rebalance_amount)}` 元（拉回目标 `{_fmt_pct(h.target_weight)}`）"
            )
        if dc.status == "overweight":
            lines.append(
                f"- **广义现金偏高**：超出目标约 `{_fmt_money(dc.diff_amount)}` 元，可留意权益标的低估买入机会。"
            )
        elif dc.status == "underweight":
            lines.append(
                f"- **广义现金偏低**：低于目标约 `{_fmt_money(abs(dc.diff_amount))}` 元，注意控制权益加仓节奏或适度止盈。"
            )

        fb = evaluation.funding_bridge
        if fb is not None:
            lines.append("")
            lines.append(f"**💰 {fb.bridge_code}（{fb.bridge_name}）T+0 资金补足提示**：")
            if fb.net_shortfall > 0:
                lines.append(
                    f"- 扣除建议卖出回笼后，仍缺口 `{_fmt_money(fb.net_shortfall)}` 元："
                    f"建议先卖出 `{fb.bridge_code}` **`{fb.sell_shares_for_net}` 份**（约 `{_fmt_money(fb.sell_amount_for_net)}` 元）。"
                )
                if fb.uncovered_net_shortfall > 0:
                    lines.append(
                        f"- ⚠️ 注意：即使全部卖出 `{fb.bridge_code}`（当前持有 `{fb.bridge_held_shares}` 份），仍差 `{_fmt_money(fb.uncovered_net_shortfall)}` 元。"
                    )
            elif fb.gross_shortfall > 0:
                lines.append(
                    f"- 当前可用现金 `{_fmt_money(fb.available_cash)}` 元不足直接覆盖全部买入（`{_fmt_money(fb.total_buy_amount)}` 元），"
                    f"但配合建议卖出回笼（`{_fmt_money(fb.total_sell_amount)}` 元）后资金充足；"
                    f"若先行买入再卖出，可临时卖出 `{fb.bridge_code}` **`{fb.sell_shares_for_gross}` 份**（约 `{_fmt_money(fb.sell_amount_for_gross)}` 元）。"
                )
        lines.append("")

    # Weekly comparison
    if weekly_diff is not None:
        lines.extend(
            [
                f"### 5. 本周变动对比（对比基准 `{weekly_diff.baseline_date.isoformat()}`）",
                f"- **总资产周变化**：`{_fmt_money(weekly_diff.assets_delta, signed=True)}` 元（`{_fmt_pct(weekly_diff.assets_delta_pct, signed=True)}`）",
                f"- **累计盈亏周变化**：`{_fmt_money(weekly_diff.pnl_delta, signed=True)}` 元",
            ]
        )
        for hd in weekly_diff.holdings:
            lines.append(
                f"  - `{hd.code}` {hd.name}：现价 `{hd.curr_price:.3f}`（周涨跌 `{_fmt_pct(hd.price_chg_pct, signed=True)}`），"
                f"盈亏变化 `{_fmt_money(hd.pnl_delta, signed=True) if hd.pnl_delta is not None else '-'}` 元"
            )
        lines.append("")

    # Payday reminder
    if payday_notice:
        lines.extend(
            [
                "### 📅 月度发薪日提醒",
                f"- {payday_notice}",
                "- 可发送指令或在终端运行 `python3 monitor.py allocate <本月新增资金>` 试算只买不卖分配方案，投入后用 `update` 更新持仓与现金。",
                "",
            ]
        )

    # Ex-dividend reminder
    if evaluation.ex_dividend_codes:
        lines.extend(
            [
                "### 🏷️ 疑似分红/除息提醒",
                f"- 检测到 `{', '.join(evaluation.ex_dividend_codes)}` 前复权/不复权比值单日显著变化，可能发生**分红派息或折算**。",
                "- 请核对券商账户到账分红现金与持仓成本价，必要时更新 `portfolio.yaml`。",
                "",
            ]
        )

    # Fetch errors
    if fetch_errors:
        lines.append("### ⚠️ 行情获取异常告警")
        for code, err in fetch_errors.items():
            lines.append(f"- `{code}` 获取失败（主备源均不可用）：`{err}`")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def format_allocation_markdown(alloc: AllocationResult) -> str:
    """Format buy-only incremental cash allocation plan in Markdown."""
    lines = [
        f"## 💵 新增资金只买不卖分配方案 ({alloc.as_of_date.isoformat()})",
        f"- **新增投入**：`{_fmt_money(alloc.new_amount)}` 元（当前总资产 `{_fmt_money(alloc.current_total_assets)}` → 投入后 `{_fmt_money(alloc.projected_total_assets)}` 元）",
        "",
        "| 标的 | 现价 | 目标缺口 (元) | 建议买入 (份/手) | 投入金额 (元) | 投入前→后占比 (目标) |",
        "| :--- | ---: | ---: | ---: | ---: | :---: |",
    ]
    for item in alloc.items:
        lots = item.buy_shares // 100
        lines.append(
            f"| {item.code} {item.name} | {item.price:.3f} | {_fmt_money(item.gap_amount)} | "
            f"**{item.buy_shares} 份** ({lots}手) | {_fmt_money(item.buy_amount)} | "
            f"{_fmt_pct(item.current_weight)} → {_fmt_pct(item.projected_weight)} ({_fmt_pct(item.target_weight)}) |"
        )

    lines.append("")
    lines.append("### 余留资金（广义现金端）")
    if alloc.bridge_code and alloc.bridge_buy_shares > 0:
        lines.append(
            f"- 建议买入 **`{alloc.bridge_code}` {alloc.bridge_name}**：`{alloc.bridge_buy_shares}` 份"
            f"（`{alloc.bridge_buy_shares // 100}` 手，约 `{_fmt_money(alloc.bridge_buy_amount)}` 元）"
        )
    lines.append(f"- 保留可用现金：`{_fmt_money(alloc.remaining_cash)}` 元")
    lines.append(
        f"- 投入后广义现金总占比：`{_fmt_pct(alloc.projected_defensive_weight)}`（目标 `{_fmt_pct(alloc.defensive_target_weight)}`）"
    )
    return "\n".join(lines) + "\n"


def _json_default(obj: Any) -> Any:
    if isinstance(obj, date):
        return obj.isoformat()
    raise TypeError(f"Object of type {type(obj)} is not JSON serializable")


def format_json_output(payload: Any) -> str:
    """Serialize dataclass or dict payload cleanly to JSON."""
    if hasattr(payload, "__dataclass_fields__"):
        payload = asdict(payload)
    return json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default)
