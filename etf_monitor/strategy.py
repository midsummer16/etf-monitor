"""Portfolio evaluation, rebalancing, MA250 dividend strategy, and cash allocation."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

from etf_monitor.calendar_utils import today_shanghai
from etf_monitor.config import PortfolioConfig
from etf_monitor.market_data import TickerQuote


@dataclass
class HoldingEvaluation:
    """Computed metrics and rebalance action for a single ETF."""

    code: str
    name: str
    group: str
    volatility_tier: str
    shares: int
    cost_price: float
    price: float
    prev_close: float
    pct_change: float
    trade_date: date
    source: str
    market_value: float
    cost_value: float
    pnl: float
    pnl_pct: float
    weight: float
    target_weight: float
    min_weight: float
    max_weight: float
    status: str  # ok | overweight | underweight | ignored_small | cash_component
    rebalance_action: Optional[str] = None  # BUY | SELL | None
    rebalance_shares: int = 0
    rebalance_amount: float = 0.0
    raw_target_diff_amount: float = 0.0
    below_min_trade: bool = False
    ma250: Optional[float] = None
    bias250: Optional[float] = None
    suspected_ex_dividend: bool = False
    ex_dividend_ratio_change: Optional[float] = None


@dataclass
class DefensiveCashEvaluation:
    """Combined defensive cash bucket evaluation."""

    name: str
    cash: float
    bridge_holdings: list[HoldingEvaluation]
    total_value: float
    weight: float
    target_weight: float
    min_weight: float
    max_weight: float
    status: str  # ok | overweight | underweight | ignored_small
    diff_amount: float


@dataclass
class DividendSignal:
    """MA250 BIAS and resonance signal for a dividend ETF."""

    code: str
    name: str
    price: float
    ma250: Optional[float]
    bias250: Optional[float]
    ma_zone: str  # deep_buy | low_buy | normal | high_warn | unavailable
    position_status: str
    resonance: str  # strong_buy | strong_sell | none
    summary: str


@dataclass
class FundingBridgeAdvice:
    """Advice to liquidate T+0 short-bond ETF (e.g. 511360) when cash is insufficient."""

    bridge_code: str
    bridge_name: str
    bridge_price: float
    bridge_held_shares: int
    total_buy_amount: float
    total_sell_amount: float
    available_cash: float
    gross_shortfall: float
    net_shortfall: float
    sell_shares_for_gross: int
    sell_amount_for_gross: float
    sell_shares_for_net: int
    sell_amount_for_net: float
    uncovered_net_shortfall: float


@dataclass
class EvaluationResult:
    """Complete snapshot evaluation result."""

    as_of_date: date
    total_assets: float
    total_market_value: float
    total_cost: float
    total_pnl: float
    total_pnl_pct: float
    cash: float
    is_empty_portfolio: bool
    holdings: list[HoldingEvaluation]
    defensive_cash: DefensiveCashEvaluation
    dividend_signals: list[DividendSignal]
    funding_bridge: Optional[FundingBridgeAdvice]
    ex_dividend_codes: list[str] = field(default_factory=list)
    triggered_rebalance: bool = False
    triggered_dividend_ma: bool = False
    triggered_ex_dividend: bool = False
    alert_reasons: list[str] = field(default_factory=list)


@dataclass
class AllocationItem:
    """Buy-only allocation suggestion for a single ETF."""

    code: str
    name: str
    group: str
    price: float
    current_value: float
    current_weight: float
    target_weight: float
    gap_amount: float
    buy_shares: int
    buy_amount: float
    projected_value: float
    projected_weight: float


@dataclass
class AllocationResult:
    """Result of incremental buy-only cash allocation."""

    as_of_date: date
    new_amount: float
    current_total_assets: float
    projected_total_assets: float
    keep_cash: float
    items: list[AllocationItem]
    bridge_code: Optional[str]
    bridge_name: Optional[str]
    bridge_price: Optional[float]
    bridge_buy_shares: int
    bridge_buy_amount: float
    remaining_cash: float
    projected_defensive_weight: float
    defensive_target_weight: float


def _round_to_lots(shares: float, lot_size: int) -> int:
    if shares <= 0:
        return 0
    return int(round(shares / lot_size)) * lot_size


def _ceil_to_lots(amount: float, price: float, lot_size: int) -> int:
    if amount <= 0 or price <= 0:
        return 0
    unit_cost = price * lot_size
    return int(math.ceil(amount / unit_cost)) * lot_size


def evaluate_portfolio(
    config: PortfolioConfig, quotes: dict[str, TickerQuote]
) -> EvaluationResult:
    """Evaluate current holdings, rebalance targets, dividend MA250, and cash bridge."""
    lot_size = config.strategy.lot_size
    min_trade = config.strategy.min_trade_amount

    # Compute raw market values first
    raw_items: list[tuple[Any, Optional[TickerQuote], float, float]] = []
    total_mv = 0.0
    total_cost = 0.0
    trade_dates: list[date] = []

    for h in config.holdings:
        q = quotes.get(h.code)
        price = q.price if q is not None else h.cost_price
        if q is not None:
            trade_dates.append(q.trade_date)
        mv = round(h.shares * price, 2)
        cv = round(h.shares * h.cost_price, 2)
        total_mv += mv
        total_cost += cv
        raw_items.append((h, q, mv, cv))

    total_assets = round(total_mv + config.cash, 2)
    is_empty = total_assets <= 0
    total_pnl = round(total_mv - total_cost, 2)
    total_pnl_pct = (total_pnl / total_cost) if total_cost > 0 else 0.0
    as_of_date = max(trade_dates) if trade_dates else today_shanghai()

    eval_holdings: list[HoldingEvaluation] = []
    defensive_holdings: list[HoldingEvaluation] = []
    alert_reasons: list[str] = []
    ex_dividend_codes: list[str] = []
    triggered_rebalance = False
    triggered_dividend_ma = False
    triggered_ex_dividend = False

    for h, q, mv, cv in raw_items:
        price = q.price if q is not None else h.cost_price
        prev_close = q.prev_close if q is not None else price
        pct_change = q.pct_change if q is not None else 0.0
        t_date = q.trade_date if q is not None else as_of_date
        source = q.source if q is not None else "missing"

        pnl = round(mv - cv, 2)
        pnl_pct = (pnl / cv) if cv > 0 else 0.0
        weight = (mv / total_assets) if total_assets > 0 else 0.0
        raw_diff = round((h.target_weight * total_assets) - mv, 2) if total_assets > 0 else 0.0

        suspected_ex_div = bool(q and q.suspected_ex_dividend)
        if suspected_ex_div:
            ex_dividend_codes.append(h.code)
            triggered_ex_dividend = True

        status = "cash_component" if h.group == "defensive_cash" else "ok"
        rebalance_action: Optional[str] = None
        rebalance_shares = 0
        rebalance_amount = 0.0
        below_min_trade = False

        if not is_empty and h.group in {"main", "dividend"} and price > 0:
            if weight > h.max_weight:
                ideal_sell = abs(raw_diff) / price
                lots_shares = min(h.shares, _round_to_lots(ideal_sell, lot_size))
                est_amt = round(lots_shares * price, 2)
                if lots_shares > 0 and est_amt >= min_trade:
                    status = "overweight"
                    rebalance_action = "SELL"
                    rebalance_shares = lots_shares
                    rebalance_amount = est_amt
                    triggered_rebalance = True
                    alert_reasons.append(
                        f"{h.code}({h.name}) 仓位 {weight*100:.2f}% > 上限 {h.max_weight*100:.2f}%，建议卖出 {lots_shares} 份"
                    )
                else:
                    status = "ignored_small"
                    below_min_trade = True
            elif weight < h.min_weight:
                ideal_buy = max(0.0, raw_diff) / price
                lots_shares = _round_to_lots(ideal_buy, lot_size)
                est_amt = round(lots_shares * price, 2)
                if lots_shares > 0 and est_amt >= min_trade:
                    status = "underweight"
                    rebalance_action = "BUY"
                    rebalance_shares = lots_shares
                    rebalance_amount = est_amt
                    triggered_rebalance = True
                    alert_reasons.append(
                        f"{h.code}({h.name}) 仓位 {weight*100:.2f}% < 下限 {h.min_weight*100:.2f}%，建议买入 {lots_shares} 份"
                    )
                else:
                    status = "ignored_small"
                    below_min_trade = True

        he = HoldingEvaluation(
            code=h.code,
            name=h.name,
            group=h.group,
            volatility_tier=h.volatility_tier,
            shares=h.shares,
            cost_price=h.cost_price,
            price=price,
            prev_close=prev_close,
            pct_change=pct_change,
            trade_date=t_date,
            source=source,
            market_value=mv,
            cost_value=cv,
            pnl=pnl,
            pnl_pct=pnl_pct,
            weight=weight,
            target_weight=h.target_weight,
            min_weight=h.min_weight,
            max_weight=h.max_weight,
            status=status,
            rebalance_action=rebalance_action,
            rebalance_shares=rebalance_shares,
            rebalance_amount=rebalance_amount,
            raw_target_diff_amount=raw_diff,
            below_min_trade=below_min_trade,
            ma250=q.ma250 if q else None,
            bias250=q.bias250 if q else None,
            suspected_ex_dividend=suspected_ex_div,
            ex_dividend_ratio_change=q.ex_dividend_ratio_change if q else None,
        )
        eval_holdings.append(he)
        if h.group == "defensive_cash":
            defensive_holdings.append(he)

    # Evaluate defensive cash bucket
    def_cfg = config.defensive_cash
    def_total = round(config.cash + sum(x.market_value for x in defensive_holdings), 2)
    def_weight = (def_total / total_assets) if total_assets > 0 else 0.0
    def_diff = round(def_total - (def_cfg.target_weight * total_assets), 2) if total_assets > 0 else 0.0
    def_status = "ok"

    if not is_empty:
        if def_weight > def_cfg.max_weight:
            if abs(def_diff) >= min_trade:
                def_status = "overweight"
                triggered_rebalance = True
                alert_reasons.append(
                    f"{def_cfg.name} 占比 {def_weight*100:.2f}% > 上限 {def_cfg.max_weight*100:.2f}%（现金/短融偏高约 {def_diff:,.0f} 元）"
                )
            else:
                def_status = "ignored_small"
        elif def_weight < def_cfg.min_weight:
            if abs(def_diff) >= min_trade:
                def_status = "underweight"
                triggered_rebalance = True
                alert_reasons.append(
                    f"{def_cfg.name} 占比 {def_weight*100:.2f}% < 下限 {def_cfg.min_weight*100:.2f}%（防守资金偏低约 {abs(def_diff):,.0f} 元）"
                )
            else:
                def_status = "ignored_small"

    def_eval = DefensiveCashEvaluation(
        name=def_cfg.name,
        cash=config.cash,
        bridge_holdings=defensive_holdings,
        total_value=def_total,
        weight=def_weight,
        target_weight=def_cfg.target_weight,
        min_weight=def_cfg.min_weight,
        max_weight=def_cfg.max_weight,
        status=def_status,
        diff_amount=def_diff,
    )

    # Evaluate dividend ETF(s) MA250 + resonance
    div_cfg = config.dividend_strategy
    dividend_signals: list[DividendSignal] = []
    for he in eval_holdings:
        if he.group != "dividend":
            continue
        if he.ma250 is None or he.bias250 is None:
            ma_zone = "unavailable"
            zone_text = f"暂缺足够交易日数据计算 MA{div_cfg.ma_period}"
        elif he.bias250 <= div_cfg.deep_buy_bias:
            ma_zone = "deep_buy"
            triggered_dividend_ma = True
            zone_text = (
                f"深度低吸区（低于年线 {abs(he.bias250)*100:.2f}%，已破 {div_cfg.deep_buy_bias*100:.0f}%）"
            )
            alert_reasons.append(
                f"{he.code}({he.name}) 前复权年线乖离率 {he.bias250*100:+.2f}% 处于深度低吸区"
            )
        elif he.bias250 <= div_cfg.low_buy_bias:
            ma_zone = "low_buy"
            triggered_dividend_ma = True
            zone_text = (
                f"低吸加仓区（低于年线 {abs(he.bias250)*100:.2f}%，触发 {div_cfg.low_buy_bias*100:.0f}% 线）"
            )
            alert_reasons.append(
                f"{he.code}({he.name}) 前复权年线乖离率 {he.bias250*100:+.2f}% 进入低吸区"
            )
        elif he.bias250 >= div_cfg.high_warn_bias:
            ma_zone = "high_warn"
            triggered_dividend_ma = True
            zone_text = (
                f"偏热止盈警惕区（高于年线 {he.bias250*100:.2f}%，超 +{div_cfg.high_warn_bias*100:.0f}%）"
            )
            alert_reasons.append(
                f"{he.code}({he.name}) 前复权年线乖离率 {he.bias250*100:+.2f}% 处于偏热警惕区"
            )
        else:
            ma_zone = "normal"
            zone_text = "正常持有区（年线附近稳健收息）"

        resonance = "none"
        if ma_zone in {"low_buy", "deep_buy"} and he.status == "underweight":
            resonance = "strong_buy"
            zone_text += " ｜ 🔥 强加仓共振（年线低吸 + 仓位低于下限）"
        elif ma_zone == "high_warn" and he.status == "overweight":
            resonance = "strong_sell"
            zone_text += " ｜ 🔥 强止盈共振（年线偏热 + 仓位高于上限）"

        dividend_signals.append(
            DividendSignal(
                code=he.code,
                name=he.name,
                price=he.price,
                ma250=he.ma250,
                bias250=he.bias250,
                ma_zone=ma_zone,
                position_status=he.status,
                resonance=resonance,
                summary=zone_text,
            )
        )

    if ex_dividend_codes:
        alert_reasons.append(
            f"疑似分红/除息异动：{', '.join(ex_dividend_codes)}（请核对分红到账现金与成本价）"
        )

    # Funding bridge calculation (e.g. 511360 T+0)
    total_buy_amount = round(
        sum(h.rebalance_amount for h in eval_holdings if h.rebalance_action == "BUY"),
        2,
    )
    total_sell_amount = round(
        sum(h.rebalance_amount for h in eval_holdings if h.rebalance_action == "SELL"),
        2,
    )
    funding_bridge: Optional[FundingBridgeAdvice] = None
    if total_buy_amount > 0 and def_cfg.bridge_code:
        gross_shortfall = round(max(0.0, total_buy_amount - config.cash), 2)
        net_shortfall = round(max(0.0, total_buy_amount - total_sell_amount - config.cash), 2)
        if gross_shortfall > 0 or net_shortfall > 0:
            bridge_h = next(
                (h for h in eval_holdings if h.code == def_cfg.bridge_code), None
            )
            if bridge_h is not None and bridge_h.price > 0:
                sell_gross = min(
                    bridge_h.shares,
                    _ceil_to_lots(gross_shortfall, bridge_h.price, lot_size),
                )
                sell_net = min(
                    bridge_h.shares,
                    _ceil_to_lots(net_shortfall, bridge_h.price, lot_size),
                )
                sell_net_amt = round(sell_net * bridge_h.price, 2)
                funding_bridge = FundingBridgeAdvice(
                    bridge_code=bridge_h.code,
                    bridge_name=bridge_h.name,
                    bridge_price=bridge_h.price,
                    bridge_held_shares=bridge_h.shares,
                    total_buy_amount=total_buy_amount,
                    total_sell_amount=total_sell_amount,
                    available_cash=config.cash,
                    gross_shortfall=gross_shortfall,
                    net_shortfall=net_shortfall,
                    sell_shares_for_gross=sell_gross,
                    sell_amount_for_gross=round(sell_gross * bridge_h.price, 2),
                    sell_shares_for_net=sell_net,
                    sell_amount_for_net=sell_net_amt,
                    uncovered_net_shortfall=round(max(0.0, net_shortfall - sell_net_amt), 2),
                )

    return EvaluationResult(
        as_of_date=as_of_date,
        total_assets=total_assets,
        total_market_value=round(total_mv, 2),
        total_cost=round(total_cost, 2),
        total_pnl=total_pnl,
        total_pnl_pct=total_pnl_pct,
        cash=config.cash,
        is_empty_portfolio=is_empty,
        holdings=eval_holdings,
        defensive_cash=def_eval,
        dividend_signals=dividend_signals,
        funding_bridge=funding_bridge,
        ex_dividend_codes=ex_dividend_codes,
        triggered_rebalance=triggered_rebalance,
        triggered_dividend_ma=triggered_dividend_ma,
        triggered_ex_dividend=triggered_ex_dividend,
        alert_reasons=alert_reasons,
    )


def allocate_new_funds(
    config: PortfolioConfig,
    quotes: dict[str, TickerQuote],
    new_amount: float,
    keep_cash: float = 0.0,
) -> AllocationResult:
    """Compute buy-only allocation for new incoming funds toward target weights."""
    if new_amount <= 0:
        raise ValueError("new_amount must be positive.")
    if keep_cash < 0:
        raise ValueError("keep_cash cannot be negative.")

    eval_res = evaluate_portfolio(config, quotes)
    lot_size = config.strategy.lot_size
    projected_total = round(eval_res.total_assets + new_amount, 2)

    equity_holdings = [h for h in eval_res.holdings if h.group in {"main", "dividend"}]
    equity_gaps: dict[str, float] = {}
    for h in equity_holdings:
        target_val = h.target_weight * projected_total
        equity_gaps[h.code] = max(0.0, target_val - h.market_value)

    def_target_val = config.defensive_cash.target_weight * projected_total
    def_gap = max(0.0, def_target_val - eval_res.defensive_cash.total_value)
    total_gap = sum(equity_gaps.values()) + def_gap

    alloc_items: list[AllocationItem] = []
    spent_equities = 0.0

    for h in equity_holdings:
        gap = equity_gaps[h.code]
        if total_gap > 0 and gap > 0:
            budget = new_amount * (gap / total_gap)
        elif total_gap == 0:
            budget = new_amount * h.target_weight
        else:
            budget = 0.0

        buy_shares = int(budget // (h.price * lot_size)) * lot_size if h.price > 0 else 0
        buy_amount = round(buy_shares * h.price, 2)
        spent_equities += buy_amount

        proj_val = round(h.market_value + buy_amount, 2)
        proj_w = (proj_val / projected_total) if projected_total > 0 else 0.0

        alloc_items.append(
            AllocationItem(
                code=h.code,
                name=h.name,
                group=h.group,
                price=h.price,
                current_value=h.market_value,
                current_weight=h.weight,
                target_weight=h.target_weight,
                gap_amount=round(gap, 2),
                buy_shares=buy_shares,
                buy_amount=buy_amount,
                projected_value=proj_val,
                projected_weight=proj_w,
            )
        )

    # Greedy 1-lot top-up for underweight equity items if they had leftover budget
    # and the overall equity slice still has room without cannibalizing defensive gap
    max_equity_spend = (
        new_amount * (sum(equity_gaps.values()) / total_gap)
        if total_gap > 0
        else new_amount * (1.0 - config.defensive_cash.target_weight)
    )
    remaining_equity_room = round(max(0.0, max_equity_spend - spent_equities), 2)
    remaining_cash_pool = round(new_amount - spent_equities, 2)

    while True:
        best_item: Optional[AllocationItem] = None
        best_shortfall = 0.0
        for item in alloc_items:
            if item.price <= 0:
                continue
            lot_cost = item.price * lot_size
            target_val = item.target_weight * projected_total
            post_shortfall = target_val - item.projected_value
            if (
                post_shortfall >= lot_cost * 0.5
                and lot_cost <= remaining_cash_pool
                and lot_cost <= remaining_equity_room + lot_cost * 0.5
            ):
                if post_shortfall > best_shortfall:
                    best_shortfall = post_shortfall
                    best_item = item
        if best_item is None:
            break
        lot_cost = round(best_item.price * lot_size, 2)
        best_item.buy_shares += lot_size
        best_item.buy_amount = round(best_item.buy_amount + lot_cost, 2)
        best_item.projected_value = round(best_item.projected_value + lot_cost, 2)
        best_item.projected_weight = (
            best_item.projected_value / projected_total if projected_total > 0 else 0.0
        )
        spent_equities = round(spent_equities + lot_cost, 2)
        remaining_cash_pool = round(new_amount - spent_equities, 2)
        remaining_equity_room = round(max(0.0, max_equity_spend - spent_equities), 2)

    bridge_code: Optional[str] = None
    bridge_name: Optional[str] = None
    bridge_price: Optional[float] = None
    bridge_buy_shares = 0
    bridge_buy_amount = 0.0

    bridge_h = next(
        (h for h in eval_res.holdings if h.code == config.defensive_cash.bridge_code),
        None,
    )
    if bridge_h is not None and bridge_h.price > 0:
        bridge_code = bridge_h.code
        bridge_name = bridge_h.name
        bridge_price = bridge_h.price
        deployable_for_bridge = max(0.0, remaining_cash_pool - keep_cash)
        bridge_buy_shares = (
            int(deployable_for_bridge // (bridge_price * lot_size)) * lot_size
        )
        bridge_buy_amount = round(bridge_buy_shares * bridge_price, 2)

    remaining_cash = round(remaining_cash_pool - bridge_buy_amount, 2)
    projected_def_val = round(eval_res.defensive_cash.total_value + remaining_cash_pool, 2)
    projected_def_w = (
        projected_def_val / projected_total if projected_total > 0 else 0.0
    )

    return AllocationResult(
        as_of_date=eval_res.as_of_date,
        new_amount=round(new_amount, 2),
        current_total_assets=eval_res.total_assets,
        projected_total_assets=projected_total,
        keep_cash=round(keep_cash, 2),
        items=alloc_items,
        bridge_code=bridge_code,
        bridge_name=bridge_name,
        bridge_price=bridge_price,
        bridge_buy_shares=bridge_buy_shares,
        bridge_buy_amount=bridge_buy_amount,
        remaining_cash=remaining_cash,
        projected_defensive_weight=projected_def_w,
        defensive_target_weight=config.defensive_cash.target_weight,
    )
