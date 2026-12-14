"""Tests for multi-source market data fetcher, fallback chain, and ex-dividend detection."""

from datetime import date, timedelta
from pathlib import Path
import sys
import unittest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from etf_monitor.config import HoldingConfig, PortfolioConfig
from etf_monitor.market_data import (
    KlineBar,
    MarketDataFetcher,
    detect_ex_dividend,
    infer_market,
)


class _FakeResponse:
    def __init__(self, status_code=200, json_data=None, text_data=""):
        self.status_code = status_code
        self._json = json_data
        self.text = text_data
        self.encoding = "utf-8"

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._json


class _FakeSession:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=10.0):
        self.calls.append((url, params, headers))
        return self.handler(url, params or {}, headers or {})


def _make_holding(code="515180", name="100红利ETF", group="dividend"):
    return HoldingConfig(
        code=code,
        name=name,
        group=group,
        volatility_tier="dividend",
        shares=10000,
        cost_price=1.35,
        target_weight=0.20,
        min_weight=0.17,
        max_weight=0.23,
    )


class MarketDataTests(unittest.TestCase):
    def test_infer_market(self) -> None:
        self.assertEqual(infer_market("510300"), "sh")
        self.assertEqual(infer_market("511360"), "sh")
        self.assertEqual(infer_market("515180"), "sh")
        self.assertEqual(infer_market("159781"), "sz")
        self.assertEqual(infer_market("159781", "sh"), "sh")

    def test_detect_ex_dividend(self) -> None:
        d1 = date(2026, 12, 10)
        d2 = date(2026, 12, 11)
        # Normal day: raw == qfq
        raw = [KlineBar(d1, 1.40), KlineBar(d2, 1.41)]
        qfq = [KlineBar(d1, 1.40), KlineBar(d2, 1.41)]
        ex, _ = detect_ex_dividend(raw, qfq)
        self.assertFalse(ex)

        # Ex-dividend day: yesterday raw 1.40 adjusted in QFQ down to 1.35, today raw=qfq=1.35
        raw2 = [KlineBar(d1, 1.40), KlineBar(d2, 1.35)]
        qfq2 = [KlineBar(d1, 1.35), KlineBar(d2, 1.35)]
        ex2, chg = detect_ex_dividend(raw2, qfq2, threshold=0.002)
        self.assertTrue(ex2)
        self.assertGreater(chg, 0.03)

    def test_eastmoney_primary_and_ma250(self) -> None:
        base_day = date(2025, 11, 1)
        klines_qfq = []
        for i in range(260):
            d = (base_day + timedelta(days=i)).isoformat()
            close = 1.000 if i < 259 else 1.100  # MA250 = (249*1.0 + 1.1)/250 = 1.0004
            klines_qfq.append(f"{d},1.00,{close:.3f},1.01,0.99,1000,1000,1.0,0.5,0.005,0.5")

        klines_raw = [
            f"{(base_day + timedelta(days=258)).isoformat()},1.00,1.000,1.01,0.99,1000,1000,1.0,0.0,0.0,0.5",
            f"{(base_day + timedelta(days=259)).isoformat()},1.00,1.100,1.11,0.99,1000,1000,1.0,0.5,0.005,0.5",
        ]

        def handler(url, params, _headers):
            self.assertIn("push2his.eastmoney.com", url)
            if params.get("fqt") == "1":
                return _FakeResponse(json_data={"data": {"name": "100红利ETF", "klines": klines_qfq}})
            return _FakeResponse(json_data={"data": {"name": "100红利ETF", "klines": klines_raw}})

        fetcher = MarketDataFetcher(session=_FakeSession(handler), retries=1)
        q = fetcher.fetch_ticker(_make_holding())
        self.assertEqual(q.source, "eastmoney")
        self.assertAlmostEqual(q.price, 1.100, places=4)
        self.assertIsNotNone(q.ma250)
        self.assertAlmostEqual(q.ma250, 1.0004, places=4)
        self.assertGreater(q.bias250, 0.09)
        self.assertFalse(q.suspected_ex_dividend)

    def test_fallback_to_tencent_then_sina(self) -> None:
        # Case 1: EastMoney fails -> Tencent succeeds
        def tencent_handler(url, params, _headers):
            if "eastmoney" in url:
                return _FakeResponse(status_code=500)
            if "ifzq.gtimg.cn" in url:
                is_qfq = "qfq" in params.get("param", "")
                key = "qfqday" if is_qfq else "day"
                bars = [["2026-12-10", "1.30", "1.31", "1.32", "1.29", "1000"],
                        ["2026-12-11", "1.31", "1.33", "1.34", "1.30", "1200"]]
                return _FakeResponse(json_data={"data": {"sh515180": {key: bars}}})
            if "qt.gtimg.cn" in url:
                return _FakeResponse(text_data='v_sh515180="1~100红利ETF~515180~1.33~1.31~";')
            raise AssertionError(f"Unexpected URL {url}")

        fetcher = MarketDataFetcher(session=_FakeSession(tencent_handler), retries=1)
        q = fetcher.fetch_ticker(_make_holding(), ma_period=2)
        self.assertEqual(q.source, "tencent")
        self.assertAlmostEqual(q.price, 1.33, places=4)
        self.assertAlmostEqual(q.ma250, 1.32, places=4)

        # Case 2: EastMoney + Tencent fail -> Sina rescues quote
        def sina_handler(url, _params, headers):
            if "eastmoney" in url or "gtimg" in url:
                return _FakeResponse(status_code=503)
            if "sinajs.cn" in url:
                self.assertEqual(headers.get("Referer"), "https://finance.sina.com.cn")
                fields = ["100红利ETF", "1.31", "1.31", "1.34", "1.35", "1.30"] + ["0"] * 24 + ["2026-12-11", "15:00:00"]
                return _FakeResponse(text_data=f'var hq_str_sh515180="{",".join(fields)}";')
            raise AssertionError(f"Unexpected URL {url}")

        fetcher2 = MarketDataFetcher(session=_FakeSession(sina_handler), retries=1)
        q2 = fetcher2.fetch_ticker(_make_holding())
        self.assertEqual(q2.source, "sina")
        self.assertAlmostEqual(q2.price, 1.34, places=4)
        self.assertEqual(q2.trade_date, date(2026, 12, 11))
        self.assertIsNone(q2.ma250)

    def test_all_sources_fail_captured_in_fetch_all(self) -> None:
        def fail_all(_url, _params, _headers):
            return _FakeResponse(status_code=502)

        cfg = PortfolioConfig(cash=1000.0, holdings=[_make_holding()])
        fetcher = MarketDataFetcher(session=_FakeSession(fail_all), retries=1)
        quotes, errors = fetcher.fetch_all(cfg)
        self.assertEqual(quotes, {})
        self.assertIn("515180", errors)
        self.assertIn("eastmoney", errors["515180"])
        self.assertIn("tencent", errors["515180"])
        self.assertIn("sina", errors["515180"])


if __name__ == "__main__":
    unittest.main()
