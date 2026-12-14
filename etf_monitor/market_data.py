"""Lightweight multi-source HTTP market data fetcher for A-share ETFs."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Optional

import requests

from etf_monitor.config import HoldingConfig, PortfolioConfig

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
}


class MarketDataError(RuntimeError):
    """Raised when all market data sources fail for a ticker."""


@dataclass
class KlineBar:
    """Daily OHLC/close bar."""

    trade_date: date
    close: float
    pct_change: Optional[float] = None


@dataclass
class TickerQuote:
    """Resolved market quote and MA250/ex-dividend metadata for one ETF."""

    code: str
    name: str
    price: float
    prev_close: float
    pct_change: float
    trade_date: date
    source: str
    qfq_closes: list[float] = field(default_factory=list)
    ma250: Optional[float] = None
    bias250: Optional[float] = None
    suspected_ex_dividend: bool = False
    ex_dividend_ratio_change: Optional[float] = None


def infer_market(code: str, explicit_market: Optional[str] = None) -> str:
    """Infer exchange prefix ('sh' or 'sz') from 6-digit A-share ETF code."""
    if explicit_market:
        m = explicit_market.strip().lower()
        if m in {"sh", "sz"}:
            return m
    if code.startswith(("5", "6")):
        return "sh"
    return "sz"


def detect_ex_dividend(
    raw_bars: list[KlineBar],
    qfq_bars: list[KlineBar],
    threshold: float = 0.002,
) -> tuple[bool, Optional[float]]:
    """Detect suspected ex-dividend/split via raw/QFQ close ratio jump on latest day."""
    raw_by_date = {b.trade_date: b.close for b in raw_bars if b.close > 0}
    qfq_by_date = {b.trade_date: b.close for b in qfq_bars if b.close > 0}
    common_dates = sorted(set(raw_by_date.keys()) & set(qfq_by_date.keys()))
    if len(common_dates) < 2:
        return False, None

    d_prev, d_curr = common_dates[-2], common_dates[-1]
    ratio_prev = raw_by_date[d_prev] / qfq_by_date[d_prev]
    ratio_curr = raw_by_date[d_curr] / qfq_by_date[d_curr]
    if ratio_prev <= 0:
        return False, None

    rel_change = abs(ratio_curr / ratio_prev - 1.0)
    return (rel_change > threshold), rel_change


def _compute_ma_and_bias(
    price: float, qfq_closes: list[float], ma_period: int
) -> tuple[Optional[float], Optional[float]]:
    if len(qfq_closes) < ma_period:
        return None, None
    window = qfq_closes[-ma_period:]
    ma_val = sum(window) / ma_period
    if ma_val <= 0:
        return None, None
    bias = (price - ma_val) / ma_val
    return round(ma_val, 4), bias


class MarketDataFetcher:
    """Multi-source ETF market data fetcher (EastMoney -> Tencent -> Sina)."""

    def __init__(
        self,
        session: Optional[requests.Session] = None,
        timeout: float = 10.0,
        retries: int = 2,
    ) -> None:
        self.session = session or requests.Session()
        self.timeout = timeout
        self.retries = max(1, retries)

    def _get(self, url: str, params: Optional[dict[str, Any]] = None, headers: Optional[dict[str, str]] = None) -> requests.Response:
        merged_headers = dict(DEFAULT_HEADERS)
        if headers:
            merged_headers.update(headers)
        last_exc: Optional[Exception] = None
        for attempt in range(self.retries):
            try:
                resp = self.session.get(
                    url, params=params, headers=merged_headers, timeout=self.timeout
                )
                resp.raise_for_status()
                return resp
            except Exception as exc:
                last_exc = exc
                if attempt + 1 < self.retries:
                    time.sleep(0.3 * (attempt + 1))
        assert last_exc is not None
        raise last_exc

    def _fetch_eastmoney_klines(
        self, secid: str, fqt: int, lmt: int
    ) -> tuple[str, list[KlineBar]]:
        url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
        params = {
            "secid": secid,
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
            "klt": "101",
            "fqt": str(fqt),
            "end": "20500101",
            "lmt": str(lmt),
            "ut": "fa5fd1943c7b386f172d6893dbfba10b",
        }
        resp = self._get(url, params=params, headers={"Referer": "https://quote.eastmoney.com/"})
        payload = resp.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        if not data or not data.get("klines"):
            raise MarketDataError(f"EastMoney returned empty klines for {secid} (fqt={fqt})")

        name = str(data.get("name") or "").strip()
        bars: list[KlineBar] = []
        for row in data["klines"]:
            parts = str(row).split(",")
            if len(parts) < 3:
                continue
            d = date.fromisoformat(parts[0].strip())
            close = float(parts[2])
            pct = float(parts[8]) / 100.0 if len(parts) > 8 and parts[8] not in {"", "-"} else None
            bars.append(KlineBar(trade_date=d, close=close, pct_change=pct))
        if not bars:
            raise MarketDataError(f"EastMoney parsed zero valid bars for {secid}")
        return name, bars

    def _fetch_from_eastmoney(
        self, holding: HoldingConfig, ma_period: int, ex_dividend_threshold: float
    ) -> TickerQuote:
        market = infer_market(holding.code, holding.market)
        secid = f"{'1' if market == 'sh' else '0'}.{holding.code}"
        lmt_qfq = max(300, ma_period + 30)

        name_qfq, qfq_bars = self._fetch_eastmoney_klines(secid, fqt=1, lmt=lmt_qfq)
        name_raw, raw_bars = self._fetch_eastmoney_klines(secid, fqt=0, lmt=10)

        latest_raw = raw_bars[-1]
        latest_qfq = qfq_bars[-1]
        price = latest_raw.close

        if len(qfq_bars) >= 2 and qfq_bars[-2].close > 0:
            prev_close = qfq_bars[-2].close
        else:
            prev_close = price

        if latest_qfq.pct_change is not None:
            pct_change = latest_qfq.pct_change
        elif prev_close > 0:
            pct_change = (latest_qfq.close - prev_close) / prev_close
        else:
            pct_change = 0.0

        qfq_closes = [b.close for b in qfq_bars]
        ma250, bias250 = _compute_ma_and_bias(price, qfq_closes, ma_period)
        ex_div, ratio_chg = detect_ex_dividend(
            raw_bars, qfq_bars, threshold=ex_dividend_threshold
        )

        return TickerQuote(
            code=holding.code,
            name=holding.name or name_raw or name_qfq or holding.code,
            price=price,
            prev_close=prev_close,
            pct_change=pct_change,
            trade_date=latest_raw.trade_date,
            source="eastmoney",
            qfq_closes=qfq_closes,
            ma250=ma250,
            bias250=bias250,
            suspected_ex_dividend=ex_div,
            ex_dividend_ratio_change=ratio_chg,
        )

    def _fetch_tencent_klines(
        self, symbol: str, qfq: bool, count: int
    ) -> list[KlineBar]:
        url = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
        fq_flag = "qfq" if qfq else ""
        params = {"param": f"{symbol},day,,,{count},{fq_flag}"}
        resp = self._get(url, params=params, headers={"Referer": "https://gu.qq.com/"})
        payload = resp.json()
        sym_data = ((payload or {}).get("data") or {}).get(symbol)
        if not isinstance(sym_data, dict):
            raise MarketDataError(f"Tencent missing data for {symbol}")

        raw_rows = (
            sym_data.get("qfqday") if qfq else sym_data.get("day")
        ) or sym_data.get("day")
        if not isinstance(raw_rows, list) or not raw_rows:
            raise MarketDataError(f"Tencent returned empty klines for {symbol}")

        bars: list[KlineBar] = []
        for row in raw_rows:
            if not isinstance(row, list) or len(row) < 3:
                continue
            d = date.fromisoformat(str(row[0]).strip())
            close = float(row[2])
            bars.append(KlineBar(trade_date=d, close=close))
        if not bars:
            raise MarketDataError(f"Tencent parsed zero valid bars for {symbol}")
        return bars

    def _fetch_tencent_quote_meta(self, symbol: str) -> tuple[Optional[str], Optional[float]]:
        """Best-effort query qt.gtimg.cn for name and pct_change."""
        try:
            resp = self._get(f"https://qt.gtimg.cn/q={symbol}")
            resp.encoding = "gbk"
            m = re.search(r'="([^"]*)"', resp.text)
            if not m:
                return None, None
            parts = m.group(1).split("~")
            name = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
            pct = float(parts[32]) / 100.0 if len(parts) > 32 and parts[32] else None
            return name, pct
        except Exception:
            return None, None

    def _fetch_from_tencent(
        self, holding: HoldingConfig, ma_period: int, ex_dividend_threshold: float
    ) -> TickerQuote:
        market = infer_market(holding.code, holding.market)
        symbol = f"{market}{holding.code}"
        count_qfq = max(300, ma_period + 30)

        qfq_bars = self._fetch_tencent_klines(symbol, qfq=True, count=count_qfq)
        raw_bars = self._fetch_tencent_klines(symbol, qfq=False, count=10)
        qt_name, qt_pct = self._fetch_tencent_quote_meta(symbol)

        latest_raw = raw_bars[-1]
        latest_qfq = qfq_bars[-1]
        price = latest_raw.close
        prev_close = qfq_bars[-2].close if len(qfq_bars) >= 2 else price

        if len(qfq_bars) >= 2 and prev_close > 0:
            pct_change = (latest_qfq.close - prev_close) / prev_close
        elif qt_pct is not None:
            pct_change = qt_pct
        else:
            pct_change = 0.0

        qfq_closes = [b.close for b in qfq_bars]
        ma250, bias250 = _compute_ma_and_bias(price, qfq_closes, ma_period)
        ex_div, ratio_chg = detect_ex_dividend(
            raw_bars, qfq_bars, threshold=ex_dividend_threshold
        )

        return TickerQuote(
            code=holding.code,
            name=holding.name or qt_name or holding.code,
            price=price,
            prev_close=prev_close,
            pct_change=pct_change,
            trade_date=latest_raw.trade_date,
            source="tencent",
            qfq_closes=qfq_closes,
            ma250=ma250,
            bias250=bias250,
            suspected_ex_dividend=ex_div,
            ex_dividend_ratio_change=ratio_chg,
        )

    def _fetch_from_sina(self, holding: HoldingConfig) -> TickerQuote:
        market = infer_market(holding.code, holding.market)
        symbol = f"{market}{holding.code}"
        resp = self._get(
            f"https://hq.sinajs.cn/list={symbol}",
            headers={"Referer": "https://finance.sina.com.cn"},
        )
        resp.encoding = "gbk"
        m = re.search(r'="([^"]*)"', resp.text)
        if not m or not m.group(1):
            raise MarketDataError(f"Sina returned empty quote for {symbol}")
        parts = m.group(1).split(",")
        if len(parts) < 31:
            raise MarketDataError(f"Sina malformed quote for {symbol}")

        name = parts[0].strip()
        prev_close = float(parts[2])
        price = float(parts[3])
        if price <= 0 and prev_close > 0:
            price = prev_close
        trade_date = date.fromisoformat(parts[30].strip())
        pct_change = (price - prev_close) / prev_close if prev_close > 0 else 0.0

        return TickerQuote(
            code=holding.code,
            name=holding.name or name or holding.code,
            price=price,
            prev_close=prev_close,
            pct_change=pct_change,
            trade_date=trade_date,
            source="sina",
            qfq_closes=[],
            ma250=None,
            bias250=None,
            suspected_ex_dividend=False,
            ex_dividend_ratio_change=None,
        )

    def fetch_ticker(
        self,
        holding: HoldingConfig,
        ma_period: int = 250,
        ex_dividend_threshold: float = 0.002,
    ) -> TickerQuote:
        """Fetch market quote with fallback chain: EastMoney -> Tencent -> Sina."""
        errors: list[str] = []
        for source_name, fn in (
            ("eastmoney", lambda: self._fetch_from_eastmoney(holding, ma_period, ex_dividend_threshold)),
            ("tencent", lambda: self._fetch_from_tencent(holding, ma_period, ex_dividend_threshold)),
            ("sina", lambda: self._fetch_from_sina(holding)),
        ):
            try:
                return fn()
            except Exception as exc:
                errors.append(f"{source_name}: {exc}")

        raise MarketDataError(
            f"All sources failed for {holding.code} ({holding.name}): " + " | ".join(errors)
        )

    def fetch_all(
        self, config: PortfolioConfig
    ) -> tuple[dict[str, TickerQuote], dict[str, str]]:
        """Fetch quotes for all configured holdings, capturing per-ticker errors."""
        quotes: dict[str, TickerQuote] = {}
        errors: dict[str, str] = {}
        for holding in config.holdings:
            try:
                quotes[holding.code] = self.fetch_ticker(
                    holding,
                    ma_period=config.dividend_strategy.ma_period,
                    ex_dividend_threshold=config.strategy.ex_dividend_threshold,
                )
            except Exception as exc:
                errors[holding.code] = str(exc)
        return quotes, errors
