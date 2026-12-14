"""Tests for YAML updating, history snapshots, weekly diff, and CLI flows."""

from contextlib import redirect_stdout
from datetime import date
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from etf_monitor.cli import main as cli_main
from etf_monitor.config import load_config, update_portfolio_file
from etf_monitor.history import append_snapshot, get_weekly_comparison, load_history
from etf_monitor.market_data import TickerQuote
from etf_monitor.strategy import evaluate_portfolio


def _make_quotes(trade_date: date, scale: float = 1.0, bias_515180: float = 0.0) -> dict[str, TickerQuote]:
    return {
        "159781": TickerQuote("159781", "双创50ETF", round(1.0 * scale, 4), 1.0, 0.0, trade_date, "mock"),
        "510300": TickerQuote("510300", "沪深300ETF", round(4.0 * scale, 4), 4.0, 0.0, trade_date, "mock"),
        "515180": TickerQuote(
            "515180", "100红利ETF", round(1.0 * scale, 4), 1.0, 0.0, trade_date, "mock",
            ma250=1.0, bias250=bias_515180
        ),
        "511360": TickerQuote("511360", "短融ETF", 100.0, 100.0, 0.0, trade_date, "mock"),
    }


class CliAndHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="etf_mon_test_"))
        self.cfg_path = self.tmpdir / "portfolio.yaml"
        self.holidays_path = self.tmpdir / "holidays.yaml"
        self.history_path = self.tmpdir / "history.csv"
        self.state_path = self.tmpdir / "state.json"

        shutil.copy2(PROJECT_ROOT / "portfolio.yaml", self.cfg_path)
        shutil.copy2(PROJECT_ROOT / "holidays.yaml", self.holidays_path)

        # Populate balanced initial holdings (100,000 RMB total)
        update_portfolio_file(self.cfg_path, cash=10000.0)
        update_portfolio_file(self.cfg_path, code="159781", shares=25000, cost_price=0.95)
        update_portfolio_file(self.cfg_path, code="510300", shares=6250, cost_price=3.90)
        update_portfolio_file(self.cfg_path, code="515180", shares=20000, cost_price=0.98)
        update_portfolio_file(self.cfg_path, code="511360", shares=200, cost_price=100.0)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_yaml_update_preserves_comments_and_weighted_cost(self) -> None:
        raw_text = self.cfg_path.read_text(encoding="utf-8")
        self.assertIn("统一分母计算仓位比例", raw_text)

        # Add 10000 shares of 159781 at 1.05 with deduct_cash
        # Old: 25000 @ 0.95 (=23750); New add: 10000 @ 1.05 (=10500) -> 35000 @ 0.9786
        # Cash: 10000 -> wait insufficient if 10500 > 10000; test add 5000 shares @ 1.05 (=5250)
        res = update_portfolio_file(
            self.cfg_path,
            code="159781",
            add_shares=5000,
            buy_price=1.05,
            deduct_cash=True,
        )
        self.assertEqual(res["holding"]["new_shares"], 30000)
        self.assertAlmostEqual(res["holding"]["new_cost_price"], (25000 * 0.95 + 5000 * 1.05) / 30000, places=4)
        self.assertAlmostEqual(res["cash"]["new_cash"], 10000.0 - 5250.0, places=2)

        # Reload via load_config to ensure valid YAML
        reloaded = load_config(self.cfg_path)
        self.assertAlmostEqual(reloaded.cash, 4750.0)
        # Comments still preserved
        self.assertIn("统一分母计算仓位比例", self.cfg_path.read_text(encoding="utf-8"))

    def test_history_upsert_and_weekly_comparison(self) -> None:
        cfg = load_config(self.cfg_path)
        # Prior week Friday: 2026-12-04
        eval_prev = evaluate_portfolio(cfg, _make_quotes(date(2026, 12, 4), scale=1.0))
        append_snapshot(self.history_path, eval_prev)

        # Current week Friday: 2026-12-11 (prices up +5%)
        eval_curr = evaluate_portfolio(cfg, _make_quotes(date(2026, 12, 11), scale=1.05))
        append_snapshot(self.history_path, eval_curr)
        # Re-upsert same date should not create duplicate rows
        append_snapshot(self.history_path, eval_curr)

        rows = load_history(self.history_path)
        self.assertEqual(len(rows), 2)

        diff = get_weekly_comparison(self.history_path, eval_curr)
        self.assertIsNotNone(diff)
        assert diff is not None
        self.assertEqual(diff.baseline_date, date(2026, 12, 4))
        self.assertGreater(diff.assets_delta, 0)

    def test_cli_run_silent_weekend_payday_weekly_and_dry_run(self) -> None:
        common = [
            "--config", str(self.cfg_path),
            "--holidays", str(self.holidays_path),
            "--history", str(self.history_path),
            "--state", str(self.state_path),
        ]

        # 1. Weekend 2026-12-13 -> completely silent
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["run", *common, "--date", "2026-12-13"])
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue(), "")

        # 2. Normal Tuesday 2026-12-08 (balanced, not payday, not weekly) -> silent, but saves history
        with patch("etf_monitor.cli.MarketDataFetcher.fetch_all", return_value=(_make_quotes(date(2026, 12, 8)), {})):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["run", *common, "--date", "2026-12-08"])
            self.assertEqual(rc, 0)
            self.assertEqual(buf.getvalue(), "")
        self.assertTrue(self.history_path.exists())

        # 3. Payday 2026-12-10 -> notifies once and writes state.json
        with patch("etf_monitor.cli.MarketDataFetcher.fetch_all", return_value=(_make_quotes(date(2026, 12, 10)), {})):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["run", *common, "--date", "2026-12-10"])
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("发薪日提醒", out)
            state_data = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.assertEqual(state_data["last_payday_notified"], "2026-12")

            # Re-running same payday should now be silent because state recorded 2026-12
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli_main(["run", *common, "--date", "2026-12-10"])
            self.assertEqual(rc2, 0)
            self.assertEqual(buf2.getvalue(), "")

        # 4. Friday 2026-12-11 -> weekly report with diff against 2026-12-08? Wait: 2026-12-08 is same ISO week.
        # Add prior week 2026-12-04 snapshot so weekly diff renders too!
        cfg = load_config(self.cfg_path)
        append_snapshot(self.history_path, evaluate_portfolio(cfg, _make_quotes(date(2026, 12, 4), scale=0.98)))

        with patch("etf_monitor.cli.MarketDataFetcher.fetch_all", return_value=(_make_quotes(date(2026, 12, 11)), {})):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["run", *common, "--date", "2026-12-11"])
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("周五周报", out)
            self.assertIn("本周变动对比", out)
            self.assertIn("2026-12-04", out)

        # 5. Dry-run does not mutate state or history
        state_before = self.state_path.read_text(encoding="utf-8")
        with patch("etf_monitor.cli.MarketDataFetcher.fetch_all", return_value=(_make_quotes(date(2026, 11, 10)), {})):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["run", *common, "--date", "2026-11-10", "--dry-run"])
            self.assertEqual(rc, 0)
            self.assertIn("发薪日提醒", buf.getvalue())
        self.assertEqual(self.state_path.read_text(encoding="utf-8"), state_before)

    def test_test_notify_mock_cli(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["test-notify", "--config", str(PROJECT_ROOT / "portfolio.yaml"), "--mock"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("159781", out)
        self.assertIn("515180", out)
        self.assertIn("511360", out)
        self.assertIn("MA250", out)


if __name__ == "__main__":
    unittest.main()
