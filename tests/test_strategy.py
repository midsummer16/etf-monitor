"""Tests for portfolio evaluation, volatility bands, MA250 resonance, 511360 bridge, and allocation."""

from dataclasses import replace
from datetime import date
from pathlib import Path
import sys
import unittest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from etf_monitor.config import load_config
from etf_monitor.market_data import TickerQuote
from etf_monitor.strategy import allocate_new_funds, evaluate_portfolio


def _quote(code: str, name: str, price: float, ma250=None, bias250=None, ex_div=False) -> TickerQuote:
    return TickerQuote(
        code=code,
        name=name,
        price=price,
        prev_close=price,
        pct_change=0.0,
        trade_date=date(2026, 12, 11),
        source="mock",
        ma250=ma250,
        bias250=bias250,
        suspected_ex_dividend=ex_div,
    )


class StrategyTests(unittest.TestCase):
    def test_default_portfolio_yaml_bands(self) -> None:
        cfg = load_config(PROJECT_ROOT / "portfolio.yaml")
        by_code = {h.code: h for h in cfg.holdings}

        # 159781: 25% high -> ±6.25% -> [18.75%, 31.25%]
        self.assertAlmostEqual(by_code["159781"].min_weight, 0.1875)
        self.assertAlmostEqual(by_code["159781"].max_weight, 0.3125)

        # 510300: 25% medium -> ±4.50% -> [20.50%, 29.50%]
        self.assertAlmostEqual(by_code["510300"].min_weight, 0.205)
        self.assertAlmostEqual(by_code["510300"].max_weight, 0.295)

        # 515180: 20% dividend -> ±3.00% -> [17.00%, 23.00%]
        self.assertAlmostEqual(by_code["515180"].min_weight, 0.17)
        self.assertAlmostEqual(by_code["515180"].max_weight, 0.23)

        # defensive_cash: 30% ±5% -> [25%, 35%]
        self.assertAlmostEqual(cfg.defensive_cash.min_weight, 0.25)
        self.assertAlmostEqual(cfg.defensive_cash.max_weight, 0.35)
        self.assertEqual(cfg.payday.day, 10)

    def test_empty_portfolio_safe(self) -> None:
        cfg = load_config(PROJECT_ROOT / "portfolio.yaml")
        quotes = {
            "159781": _quote("159781", "双创50ETF", 0.8),
            "510300": _quote("510300", "沪深300ETF", 4.0),
            "515180": _quote("515180", "100红利ETF", 1.35, 1.38, -0.0217),
            "511360": _quote("511360", "短融ETF", 110.5),
        }
        res = evaluate_portfolio(cfg, quotes)
        self.assertTrue(res.is_empty_portfolio)
        self.assertEqual(res.total_assets, 0.0)
        self.assertFalse(res.triggered_rebalance)

    def test_rebalance_min_trade_bridge_and_dividend_resonance(self) -> None:
        base_cfg = load_config(PROJECT_ROOT / "portfolio.yaml")
        # Construct 100,000 RMB portfolio:
        # 159781: 35,000 (35% > 31.25% -> SELL ~10,000 / 10000 shares @ 1.0)
        # 510300: 25,000 (25% -> ok)
        # 515180: 15,000 (15% < 17% -> BUY ~5,000 / 5000 shares @ 1.0) + BIAS250=-5% -> strong_buy resonance
        # 511360: 24,000 (240 shares @ 100) + cash 1,000 = 25,000 (25% -> ok)
        updated_holdings = []
        for h in base_cfg.holdings:
            if h.code == "159781":
                updated_holdings.append(replace(h, shares=35000, cost_price=0.9))
            elif h.code == "510300":
                updated_holdings.append(replace(h, shares=6250, cost_price=3.9))
            elif h.code == "515180":
                updated_holdings.append(replace(h, shares=15000, cost_price=1.05))
            elif h.code == "511360":
                updated_holdings.append(replace(h, shares=240, cost_price=99.5))

        cfg = replace(base_cfg, cash=1000.0, holdings=updated_holdings)
        quotes = {
            "159781": _quote("159781", "双创50ETF", 1.0),
            "510300": _quote("510300", "沪深300ETF", 4.0),
            "515180": _quote("515180", "100红利ETF", 1.0, ma250=1.05, bias250=-0.05),
            "511360": _quote("511360", "短融ETF", 100.0),
        }

        res = evaluate_portfolio(cfg, quotes)
        self.assertAlmostEqual(res.total_assets, 100000.0)
        self.assertTrue(res.triggered_rebalance)
        self.assertTrue(res.triggered_dividend_ma)

        by_code = {h.code: h for h in res.holdings}
        self.assertEqual(by_code["159781"].rebalance_action, "SELL")
        self.assertEqual(by_code["159781"].rebalance_shares, 10000)
        self.assertEqual(by_code["510300"].status, "ok")
        self.assertEqual(by_code["515180"].rebalance_action, "BUY")
        self.assertEqual(by_code["515180"].rebalance_shares, 5000)

        # Dividend resonance: underweight + low_buy -> strong_buy
        self.assertEqual(len(res.dividend_signals), 1)
        self.assertEqual(res.dividend_signals[0].ma_zone, "low_buy")
        self.assertEqual(res.dividend_signals[0].resonance, "strong_buy")

        # Bridge: total_buy=5000, cash=1000 -> gross_shortfall=4000 (40 lots=40 shares? no 40*100=4000? Wait lot_size=100 -> 100 shares=10000 RMB)
        self.assertIsNotNone(res.funding_bridge)
        assert res.funding_bridge is not None
        self.assertEqual(res.funding_bridge.gross_shortfall, 4000.0)
        self.assertEqual(res.funding_bridge.net_shortfall, 0.0)
        self.assertEqual(res.funding_bridge.sell_shares_for_gross, 100)

    def test_net_shortfall_with_511360_bridge_and_min_trade_filter(self) -> None:
        base_cfg = load_config(PROJECT_ROOT / "portfolio.yaml")
        # Small portfolio (4,000 total) where a breach is < min_trade_amount (1000)
        # Wait: let's test BOTH min_trade filter and net_shortfall bridge separately.
        # First: net_shortfall bridge (159781 ok 25k, 510300 ok 25k, 515180 underweight 10k -> buy 10k, cash=2k, 511360=38k (380 shares @ 100))
        updated_holdings = []
        for h in base_cfg.holdings:
            if h.code == "159781":
                updated_holdings.append(replace(h, shares=25000, cost_price=1.0))
            elif h.code == "510300":
                updated_holdings.append(replace(h, shares=6250, cost_price=4.0))
            elif h.code == "515180":
                updated_holdings.append(replace(h, shares=10000, cost_price=1.0))
            elif h.code == "511360":
                updated_holdings.append(replace(h, shares=380, cost_price=100.0))

        cfg = replace(base_cfg, cash=2000.0, holdings=updated_holdings)
        quotes = {
            "159781": _quote("159781", "双创50ETF", 1.0),
            "510300": _quote("510300", "沪深300ETF", 4.0),
            "515180": _quote("515180", "100红利ETF", 1.0, ma250=0.85, bias250=0.1765),
            "511360": _quote("511360", "短融ETF", 100.0),
        }
        res = evaluate_portfolio(cfg, quotes)
        self.assertIsNotNone(res.funding_bridge)
        assert res.funding_bridge is not None
        # Buy 515180 = 10,000; cash = 2,000; net shortfall = 8,000 -> ceil(8000/(100*100))*100 = 100 shares (10,000)
        self.assertEqual(res.funding_bridge.net_shortfall, 8000.0)
        self.assertEqual(res.funding_bridge.sell_shares_for_net, 100)

        # Min trade amount filter test: total = 4,000, 515180 = 600 (15% < 17%), diff=200 < 1000 -> ignored_small
        tiny_holdings = [replace(h, shares=(h.shares // 25)) for h in updated_holdings]
        tiny_cfg = replace(base_cfg, cash=80.0, holdings=tiny_holdings)
        tiny_res = evaluate_portfolio(tiny_cfg, quotes)
        by_code = {h.code: h for h in tiny_res.holdings}
        self.assertEqual(by_code["515180"].status, "ignored_small")
        self.assertTrue(by_code["515180"].below_min_trade)
        self.assertFalse(tiny_res.triggered_rebalance)

    def test_allocate_new_funds_buy_only(self) -> None:
        base_cfg = load_config(PROJECT_ROOT / "portfolio.yaml")
        # 159781 is overweight (35,000), others underweight; inject 10,000
        updated_holdings = []
        for h in base_cfg.holdings:
            if h.code == "159781":
                updated_holdings.append(replace(h, shares=35000, cost_price=1.0))
            elif h.code == "510300":
                updated_holdings.append(replace(h, shares=5000, cost_price=4.0))  # 20,000
            elif h.code == "515180":
                updated_holdings.append(replace(h, shares=15000, cost_price=1.0))  # 15,000
            elif h.code == "511360":
                updated_holdings.append(replace(h, shares=200, cost_price=100.0))  # 20,000

        cfg = replace(base_cfg, cash=0.0, holdings=updated_holdings)  # current total = 90,000
        quotes = {
            "159781": _quote("159781", "双创50ETF", 1.0),
            "510300": _quote("510300", "沪深300ETF", 4.0),
            "515180": _quote("515180", "100红利ETF", 1.0),
            "511360": _quote("511360", "短融ETF", 100.0),
        }
        alloc = allocate_new_funds(cfg, quotes, new_amount=10000.0, keep_cash=500.0)
        by_code = {x.code: x for x in alloc.items}

        # Overweight 159781 must get 0 buy (buy-only!)
        self.assertEqual(by_code["159781"].buy_shares, 0)
        self.assertGreater(by_code["510300"].buy_shares, 0)
        self.assertGreater(by_code["515180"].buy_shares, 0)
        # Total spent + bridge + remaining_cash == 10,000
        total_spent = sum(x.buy_amount for x in alloc.items) + alloc.bridge_buy_amount + alloc.remaining_cash
        self.assertAlmostEqual(total_spent, 10000.0, places=2)
        self.assertGreaterEqual(alloc.remaining_cash, 500.0)


if __name__ == "__main__":
    unittest.main()
