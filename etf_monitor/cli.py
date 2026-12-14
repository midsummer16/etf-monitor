"""Command-line interface for the A-share ETF portfolio monitor."""

from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

from etf_monitor.calendar_utils import (
    check_payday_reminder,
    is_last_trading_day_of_week,
    is_trading_day,
    load_holidays,
    today_shanghai,
)
from etf_monitor.config import PortfolioConfig, load_config, update_portfolio_file
from etf_monitor.history import (
    WeeklyComparison,
    HoldingWeeklyDelta,
    append_snapshot,
    get_weekly_comparison,
    load_history,
    load_state,
    save_state,
)
from etf_monitor.market_data import MarketDataFetcher, TickerQuote
from etf_monitor.report import (
    format_allocation_markdown,
    format_json_output,
    format_markdown_report,
)
from etf_monitor.strategy import allocate_new_funds, evaluate_portfolio

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = PROJECT_ROOT / "portfolio.yaml"
DEFAULT_HOLIDAYS = PROJECT_ROOT / "holidays.yaml"
DEFAULT_HISTORY = PROJECT_ROOT / "data" / "history.csv"
DEFAULT_STATE = PROJECT_ROOT / "data" / "state.json"


def _log_verbose(enabled: bool, message: str) -> None:
    if enabled:
        print(message, file=sys.stderr)


def _build_mock_context(
    config: PortfolioConfig, ref_date: date
) -> tuple[PortfolioConfig, dict[str, TickerQuote], WeeklyComparison]:
    """Build realistic offline mock portfolio & quotes for test-notify --mock."""
    mock_holdings = []
    sample_positions = {
        "159781": (36000, 0.720, 0.920, 0.021, None, None),     # overweight (>31.25%)
        "510300": (6000, 3.850, 4.020, 0.005, None, None),      # normal
        "515180": (11500, 1.410, 1.320, -0.008, 1.380, -0.0435), # underweight + MA250 low buy (-4.35%)
        "511360": (250, 110.200, 110.500, 0.0002, None, None),  # defensive bridge
    }
    has_real_positions = config.cash > 0 or any(h.shares > 0 for h in config.holdings)

    quotes: dict[str, TickerQuote] = {}
    for h in config.holdings:
        sample = sample_positions.get(h.code)
        if sample:
            s_shares, s_cost, s_price, s_pct, s_ma, s_bias = sample
        else:
            s_shares, s_cost, s_price, s_pct, s_ma, s_bias = (
                10000,
                1.000,
                1.050,
                0.006,
                None,
                None,
            )

        if has_real_positions:
            mock_holdings.append(h)
        else:
            mock_holdings.append(replace(h, shares=s_shares, cost_price=s_cost))

        quotes[h.code] = TickerQuote(
            code=h.code,
            name=h.name,
            price=s_price,
            prev_close=round(s_price / (1 + s_pct), 4),
            pct_change=s_pct,
            trade_date=ref_date,
            source="mock",
            qfq_closes=[s_price] * 250,
            ma250=s_ma,
            bias250=s_bias,
            suspected_ex_dividend=False,
        )

    mock_cash = config.cash if has_real_positions else 3200.0
    mock_cfg = replace(config, cash=mock_cash, holdings=mock_holdings)
    eval_res = evaluate_portfolio(mock_cfg, quotes)

    weekly_diff = WeeklyComparison(
        baseline_date=ref_date - timedelta(days=7),
        prev_total_assets=round(eval_res.total_assets - 1850.0, 2),
        curr_total_assets=eval_res.total_assets,
        assets_delta=1850.0,
        assets_delta_pct=1850.0 / max(1.0, eval_res.total_assets - 1850.0),
        prev_total_pnl=round(eval_res.total_pnl - 1850.0, 2),
        curr_total_pnl=eval_res.total_pnl,
        pnl_delta=1850.0,
        holdings=[
            HoldingWeeklyDelta(
                code=h.code,
                name=h.name,
                prev_price=round(h.price * 0.985, 4),
                curr_price=h.price,
                price_chg_pct=0.015,
                pnl_delta=round(h.shares * h.price * 0.015, 2),
            )
            for h in eval_res.holdings
        ],
    )
    return mock_cfg, quotes, weekly_diff


def cmd_run(args: argparse.Namespace) -> int:
    run_date = date.fromisoformat(args.date) if args.date else today_shanghai()
    holidays = load_holidays(args.holidays)

    if not is_trading_day(run_date, holidays) and not args.force_notify:
        _log_verbose(args.verbose, f"[skip] {run_date.isoformat()} 非A股交易日，跳过执行。")
        if args.json:
            print(format_json_output({"should_notify": False, "date": run_date, "skip_reason": "non_trading_day"}))
        return 0

    config = load_config(args.config)
    fetcher = MarketDataFetcher()
    quotes, fetch_errors = fetcher.fetch_all(config)

    # Extra holiday guard during live scheduled runs: if quotes exist and none match today
    if args.date is None and quotes and not args.force_notify:
        latest_quote_date = max(q.trade_date for q in quotes.values())
        if latest_quote_date < run_date:
            _log_verbose(
                args.verbose,
                f"[skip] 行情最新交易日 ({latest_quote_date.isoformat()}) 早于今日 ({run_date.isoformat()})，疑似休市。",
            )
            if args.json:
                print(
                    format_json_output(
                        {
                            "should_notify": False,
                            "date": run_date,
                            "latest_quote_date": latest_quote_date,
                            "skip_reason": "stale_market_date",
                        }
                    )
                )
            return 0

    evaluation = evaluate_portfolio(config, quotes)

    trigger_tags: list[str] = []
    is_weekly_day = is_last_trading_day_of_week(run_date, holidays)
    if is_weekly_day:
        trigger_tags.append("周五周报" if run_date.weekday() == 4 else "本周最后交易日周报")
    if evaluation.triggered_rebalance:
        trigger_tags.append("调仓提醒")
    if evaluation.triggered_dividend_ma:
        trigger_tags.append("红利年线信号")
    if evaluation.triggered_ex_dividend:
        trigger_tags.append("疑似除息")

    state_path = Path(args.state)
    state = load_state(state_path)
    is_payday = False
    ym_key: Optional[str] = None
    payday_notice: Optional[str] = None

    if config.payday.enabled:
        is_payday, ym_key, scheduled_raw = check_payday_reminder(
            run_date,
            config.payday.day,
            holidays,
            last_notified_ym=state.get("last_payday_notified"),
        )
        if is_payday:
            trigger_tags.append("发薪日提醒")
            if scheduled_raw and scheduled_raw != run_date:
                payday_notice = (
                    f"本月发薪日原定 `{scheduled_raw.isoformat()}`（遇休市顺延至今日 `{run_date.isoformat()}`），"
                    "请记得更新本月新投入资金与最新持仓！"
                )
            else:
                payday_notice = (
                    f"今日为本月 `{config.payday.day}` 号发薪日（`{run_date.isoformat()}`），"
                    "请记得更新本月新投入资金与最新持仓！"
                )

    if fetch_errors:
        trigger_tags.append("行情异常")

    should_notify = bool(trigger_tags) or args.force_notify

    if not args.dry_run:
        append_snapshot(args.history, evaluation)
        if is_payday and ym_key:
            state["last_payday_notified"] = ym_key
            save_state(state_path, state)

    weekly_diff = (
        get_weekly_comparison(args.history, evaluation)
        if (is_weekly_day or args.force_notify)
        else None
    )

    if not should_notify:
        _log_verbose(args.verbose, f"[silent] {run_date.isoformat()} 一切正常且非周报/发薪日，无需提醒。")
        if args.json:
            print(
                format_json_output(
                    {
                        "should_notify": False,
                        "date": run_date,
                        "trigger_tags": [],
                        "evaluation": evaluation,
                    }
                )
            )
        return 0

    if args.json:
        print(
            format_json_output(
                {
                    "should_notify": True,
                    "date": run_date,
                    "trigger_tags": trigger_tags,
                    "payday_notice": payday_notice,
                    "weekly_diff": weekly_diff,
                    "fetch_errors": fetch_errors,
                    "evaluation": evaluation,
                }
            )
        )
    else:
        print(
            format_markdown_report(
                evaluation,
                trigger_tags,
                weekly_diff=weekly_diff,
                payday_notice=payday_notice,
                fetch_errors=fetch_errors or None,
            ),
            end="",
        )
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    quotes, fetch_errors = MarketDataFetcher().fetch_all(config)
    evaluation = evaluate_portfolio(config, quotes)
    weekly_diff = get_weekly_comparison(args.history, evaluation)

    tags = ["实时查询"]
    if evaluation.triggered_rebalance:
        tags.append("调仓提醒")
    if evaluation.triggered_dividend_ma:
        tags.append("红利年线信号")
    if evaluation.triggered_ex_dividend:
        tags.append("疑似除息")
    if fetch_errors:
        tags.append("行情异常")

    if args.json:
        print(
            format_json_output(
                {
                    "trigger_tags": tags,
                    "weekly_diff": weekly_diff,
                    "fetch_errors": fetch_errors,
                    "evaluation": evaluation,
                }
            )
        )
    else:
        print(
            format_markdown_report(
                evaluation,
                tags,
                weekly_diff=weekly_diff,
                fetch_errors=fetch_errors or None,
            ),
            end="",
        )
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    config_path = Path(args.config)
    if args.interactive:
        cfg = load_config(config_path)
        print(f"=== 交互式更新持仓配置 ({config_path}) ===")
        cash_in = input(f"可用现金 [当前 {cfg.cash:.2f}，直接回车保持不变]: ").strip()
        if cash_in:
            res = update_portfolio_file(config_path, cash=float(cash_in))
            c = res["cash"]
            print(f"  -> 现金更新: {c['old_cash']:.2f} -> {c['new_cash']:.2f}")

        for h in cfg.holdings:
            print(f"\n[{h.code} {h.name}] 当前份额={h.shares}，成本价={h.cost_price}")
            s_in = input("  新持仓份额 (回车不变): ").strip()
            c_in = input("  新成本价 (回车不变): ").strip()
            if s_in or c_in:
                res = update_portfolio_file(
                    config_path,
                    code=h.code,
                    shares=int(s_in) if s_in else None,
                    cost_price=float(c_in) if c_in else None,
                )
                hi = res["holding"]
                print(
                    f"  -> {hi['code']} 更新完成: 份额 {hi['old_shares']} -> {hi['new_shares']}, "
                    f"成本 {hi['old_cost_price']} -> {hi['new_cost_price']}"
                )
        print("\n✅ 配置更新完成。")
        return 0

    if (
        args.code is None
        and args.cash is None
        and args.add_cash is None
    ):
        raise SystemExit("请指定 --code / --cash / --add-cash 或使用 --interactive 交互模式。")

    res = update_portfolio_file(
        config_path,
        code=args.code,
        shares=args.shares,
        add_shares=args.add_shares,
        cost_price=args.cost,
        buy_price=args.buy_price,
        cash=args.cash,
        add_cash=args.add_cash,
        deduct_cash=args.deduct_cash,
    )
    print("✅ 持仓配置已更新：")
    if "holding" in res:
        h = res["holding"]
        print(
            f"- {h['code']} {h['name']}: 份额 `{h['old_shares']}` → `{h['new_shares']}`，"
            f"成本价 `{h['old_cost_price']}` → `{h['new_cost_price']}`"
        )
    if "cash" in res:
        c = res["cash"]
        print(f"- 可用现金: `{c['old_cash']:.2f}` → `{c['new_cash']:.2f}` 元")
    return 0


def cmd_allocate(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    quotes, fetch_errors = MarketDataFetcher().fetch_all(config)
    if fetch_errors:
        print("⚠️ 部分标的行情获取失败，无法精准试算：", file=sys.stderr)
        for code, err in fetch_errors.items():
            print(f"  - {code}: {err}", file=sys.stderr)
        if not quotes:
            return 1

    alloc = allocate_new_funds(
        config, quotes, new_amount=args.amount, keep_cash=args.keep_cash
    )
    if args.json:
        print(format_json_output(alloc))
    else:
        print(format_allocation_markdown(alloc), end="")
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    rows = load_history(args.history)
    if not rows:
        print("暂无历史快照记录（运行 `monitor.py run` 后会自动记录每日收盘快照）。")
        return 0

    tail = rows[-args.days :]
    if args.json:
        print(format_json_output(tail))
        return 0

    lines = [
        f"## 📈 历史每日快照（最近 {len(tail)} 条）",
        "| 日期 | 总资产 (元) | 持仓成本 (元) | 累计盈亏 (元) | 收益率 | 可用现金 (元) |",
        "| :--- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in tail:
        lines.append(
            f"| {r.snapshot_date.isoformat()} | {r.total_assets:,.2f} | {r.total_cost:,.2f} | "
            f"{r.total_pnl:+,.2f} | {r.total_pnl_pct*100:+.2f}% | {r.cash:,.2f} |"
        )
    print("\n".join(lines))
    return 0


def cmd_test_notify(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    today = today_shanghai()
    if args.mock:
        mock_cfg, quotes, weekly_diff = _build_mock_context(config, today)
        evaluation = evaluate_portfolio(mock_cfg, quotes)
        tags = ["模拟周报", "调仓提醒", "红利年线信号", "发薪日提醒"]
        payday_notice = (
            f"今日为本月 `{mock_cfg.payday.day}` 号发薪日（模拟示例），"
            "请记得更新本月新投入资金与最新持仓！"
        )
        if args.json:
            print(
                format_json_output(
                    {
                        "is_mock": True,
                        "trigger_tags": tags,
                        "evaluation": evaluation,
                        "weekly_diff": weekly_diff,
                    }
                )
            )
        else:
            print(
                format_markdown_report(
                    evaluation,
                    tags,
                    weekly_diff=weekly_diff,
                    payday_notice=payday_notice,
                    is_mock=True,
                ),
                end="",
            )
        return 0

    quotes, fetch_errors = MarketDataFetcher().fetch_all(config)
    evaluation = evaluate_portfolio(config, quotes)
    weekly_diff = get_weekly_comparison(args.history, evaluation)
    tags = ["演练测试"]
    if evaluation.triggered_rebalance:
        tags.append("调仓提醒")
    if evaluation.triggered_dividend_ma:
        tags.append("红利年线信号")
    if fetch_errors:
        tags.append("行情异常")

    if args.json:
        print(format_json_output({"trigger_tags": tags, "evaluation": evaluation, "fetch_errors": fetch_errors}))
    else:
        print(
            format_markdown_report(
                evaluation,
                tags,
                weekly_diff=weekly_diff,
                fetch_errors=fetch_errors or None,
            ),
            end="",
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="monitor.py",
        description="A股 ETF 持仓监控脚本（统一资产口径 / 波动分级再平衡 / 红利MA250 / Hermes 推送）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common_paths(p: argparse.ArgumentParser, include_history: bool = True) -> None:
        p.add_argument("--config", default=str(DEFAULT_CONFIG), help="portfolio.yaml 路径")
        p.add_argument("--holidays", default=str(DEFAULT_HOLIDAYS), help="holidays.yaml 路径")
        if include_history:
            p.add_argument("--history", default=str(DEFAULT_HISTORY), help="history.csv 路径")
            p.add_argument("--state", default=str(DEFAULT_STATE), help="state.json 路径")

    # run
    p_run = sub.add_parser("run", help="定时监控主入口（满足条件才输出 Markdown，否则静默退出）")
    add_common_paths(p_run)
    p_run.add_argument("--dry-run", action="store_true", help="试运行：不写入 history.csv 和 state.json")
    p_run.add_argument("--force-notify", action="store_true", help="强制输出完整报告（忽略静默/休市限制）")
    p_run.add_argument("--date", default=None, help="模拟指定运行日期 YYYY-MM-DD（用于测试周报/发薪日）")
    p_run.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    p_run.add_argument("--verbose", action="store_true", help="将跳过原因打印到 stderr")
    p_run.set_defaults(func=cmd_run)

    # check
    p_check = sub.add_parser("check", help="随时手动查仓（强制输出实时报告，不写历史快照）")
    add_common_paths(p_check)
    p_check.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    p_check.set_defaults(func=cmd_check)

    # update
    p_upd = sub.add_parser("update", help="更新 portfolio.yaml 中的持仓份额、成本价或可用现金")
    p_upd.add_argument("--config", default=str(DEFAULT_CONFIG), help="portfolio.yaml 路径")
    p_upd.add_argument("--code", default=None, help="6位 ETF 代码（如 159781）")
    p_upd.add_argument("--shares", type=int, default=None, help="直接设置最新总持仓份额")
    p_upd.add_argument("--add-shares", type=int, default=None, help="增减持仓份额（正数买入，负数卖出）")
    p_upd.add_argument("--cost", type=float, default=None, help="直接设置最新持仓成本价")
    p_upd.add_argument("--buy-price", type=float, default=None, help="本次买入成交价（配合 --add-shares 自动重算加权成本）")
    p_upd.add_argument("--cash", type=float, default=None, help="直接设置最新可用现金（元）")
    p_upd.add_argument("--add-cash", type=float, default=None, help="增减可用现金（元，正数转入，负数转出）")
    p_upd.add_argument("--deduct-cash", action="store_true", help="配合 --add-shares 自动按成交金额扣减/回笼现金")
    p_upd.add_argument("--interactive", action="store_true", help="进入逐项交互式录入模式")
    p_upd.set_defaults(func=cmd_update)

    # allocate
    p_alloc = sub.add_parser("allocate", help="发薪日新增资金“只买不卖”分配试算")
    p_alloc.add_argument("amount", type=float, help="本次新投入金额（元）")
    p_alloc.add_argument("--config", default=str(DEFAULT_CONFIG), help="portfolio.yaml 路径")
    p_alloc.add_argument("--keep-cash", type=float, default=0.0, help="保留不买 511360 的最低预留现金（元）")
    p_alloc.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    p_alloc.set_defaults(func=cmd_allocate)

    # history
    p_hist = sub.add_parser("history", help="查看每日资产与盈亏历史快照")
    p_hist.add_argument("--history", default=str(DEFAULT_HISTORY), help="history.csv 路径")
    p_hist.add_argument("--days", type=int, default=15, help="展示最近 N 条记录（默认 15）")
    p_hist.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    p_hist.set_defaults(func=cmd_history)

    # test-notify
    p_test = sub.add_parser("test-notify", help="预览通知报告排版（支持 --mock 离线模拟演练）")
    add_common_paths(p_test)
    p_test.add_argument("--mock", action="store_true", help="使用内置离线模拟行情和示例仓位演练")
    p_test.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    p_test.set_defaults(func=cmd_test_notify)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
