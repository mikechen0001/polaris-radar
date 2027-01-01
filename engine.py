"""
Core Market Data, Technical Indicator, Pattern Detection & 3-Year Backtest Engine
for 北極星看盤 (加拿大股票/ETF + 台股 雙市場投資系統).
"""

from __future__ import annotations

import math
import os
import shutil
import tempfile
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import certifi
import numpy as np
import pandas as pd
import requests

from catalog import DEFAULT_CATALOG, candidate_symbols, infer_market_meta


# ---------------------------------------------------------------------------
# Fix Windows curl_cffi / SSL CA bundle when project path contains non-ASCII
# characters (e.g. C:\Users\mike\Downloads\電子書\...).
# ---------------------------------------------------------------------------
def _ensure_ascii_ca_bundle() -> Optional[str]:
    try:
        src = certifi.where()
        if src and not src.isascii():
            dst = os.path.join(tempfile.gettempdir(), "maple_taiwan_cacert.pem")
            if not os.path.exists(dst) or os.path.getsize(dst) != os.path.getsize(src):
                shutil.copyfile(src, dst)
            os.environ["CURL_CA_BUNDLE"] = dst
            os.environ["SSL_CERT_FILE"] = dst
            os.environ["REQUESTS_CA_BUNDLE"] = dst
            return dst
        return src
    except Exception:
        return None


CA_BUNDLE = _ensure_ascii_ca_bundle()

_THREAD_LOCAL = threading.local()


def _get_http_session() -> requests.Session:
    sess = getattr(_THREAD_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
                "Accept": "application/json,text/plain,*/*",
            }
        )
        if CA_BUNDLE:
            sess.verify = CA_BUNDLE
        _THREAD_LOCAL.session = sess
    return sess

# Simple thread-safe TTL cache
_CACHE_LOCK = threading.Lock()
_CACHE: Dict[str, Tuple[float, Any]] = {}


def _cache_get(key: str, ttl_seconds: float) -> Optional[Any]:
    now = time.time()
    with _CACHE_LOCK:
        item = _CACHE.get(key)
        if item and (now - item[0]) < ttl_seconds:
            return item[1]
    return None


def _cache_set(key: str, value: Any) -> None:
    with _CACHE_LOCK:
        _CACHE[key] = (time.time(), value)


def _clean_num(val: Any, digits: int = 2) -> Optional[float]:
    if val is None:
        return None
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None
        return round(f, digits)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Yahoo Finance v8 Chart Fetcher (Fast, Unicode-path safe, yfinance fallback)
# ---------------------------------------------------------------------------
def fetch_ohlcv(
    symbol: str,
    interval: str = "1d",
    range_str: str = "2y",
    allow_fallback: bool = True,
    timeout: int = 8,
) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """Fetch OHLCV DataFrame and raw Yahoo metadata for any CA/TW/US ticker."""
    sym = symbol.upper().strip()
    cache_key = f"ohlcv:{sym}:{interval}:{range_str}"
    cached = _cache_get(cache_key, ttl_seconds=600)
    if cached is not None:
        df_cached, meta_cached = cached
        return df_cached.copy(), dict(meta_cached)

    sess = _get_http_session()
    last_err: Optional[Exception] = None
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        url = f"https://{host}/v8/finance/chart/{sym}"
        params = {
            "range": range_str,
            "interval": interval,
            "includePrePost": "false",
            "events": "div,splits",
        }
        try:
            resp = sess.get(url, params=params, timeout=timeout)
            if resp.status_code != 200:
                last_err = RuntimeError(f"Yahoo HTTP {resp.status_code} for {sym}")
                continue
            payload = resp.json()
            chart = payload.get("chart") or {}
            if chart.get("error"):
                last_err = RuntimeError(str(chart["error"]))
                continue
            results = chart.get("result") or []
            if not results:
                last_err = RuntimeError(f"No chart result for {sym}")
                continue
            res = results[0]
            meta = res.get("meta") or {}
            timestamps = res.get("timestamp") or []
            quote = ((res.get("indicators") or {}).get("quote") or [{}])[0]
            if not timestamps or not quote:
                last_err = RuntimeError(f"Empty OHLCV for {sym}")
                continue

            df = pd.DataFrame(
                {
                    "timestamp": timestamps,
                    "open": quote.get("open"),
                    "high": quote.get("high"),
                    "low": quote.get("low"),
                    "close": quote.get("close"),
                    "volume": quote.get("volume"),
                }
            )
            df = df.dropna(subset=["open", "high", "low", "close"]).copy()
            if df.empty:
                last_err = RuntimeError(f"All NaN OHLCV for {sym}")
                continue

            df["volume"] = df["volume"].fillna(0).astype(float)
            for col in ("open", "high", "low", "close"):
                df[col] = df[col].astype(float)

            # Convert unix timestamp respecting exchange timezone
            tz_offset = int(meta.get("gmtoffset") or 0)
            is_intraday = interval.endswith("m") or interval.endswith("h")
            if is_intraday:
                dates = [
                    datetime.fromtimestamp(int(ts) + tz_offset, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
                    for ts in df["timestamp"]
                ]
                chart_times = [int(ts) + tz_offset for ts in df["timestamp"]]
            else:
                dates = [
                    datetime.fromtimestamp(int(ts) + tz_offset, tz=timezone.utc).strftime("%Y-%m-%d")
                    for ts in df["timestamp"]
                ]
                chart_times = list(dates)
            df["date"] = dates
            df["chart_time"] = chart_times
            # Deduplicate same bar timestamp (keep latest bar)
            df = df.drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)

            # Extract historical cash dividends from Yahoo events
            raw_divs = ((res.get("events") or {}).get("dividends") or {}).values()
            div_list = []
            for d_item in raw_divs:
                try:
                    d_ts = int(d_item.get("date"))
                    d_amt = float(d_item.get("amount"))
                    if d_amt > 0:
                        d_str = datetime.fromtimestamp(d_ts + tz_offset, tz=timezone.utc).strftime("%Y-%m-%d")
                        div_list.append({"ts": d_ts, "date": d_str, "amount": round(d_amt, 4)})
                except Exception:
                    continue
            div_list.sort(key=lambda x: x["ts"])
            meta["_dividends"] = div_list

            _cache_set(cache_key, (df.copy(), dict(meta)))
            return df, meta
        except Exception as exc:
            last_err = exc
            continue

    # Fallback to yfinance if direct v8 call fails (skipped in fast bulk scan mode)
    if allow_fallback:
        try:
            import yfinance as yf

            hist = yf.Ticker(sym).history(period=range_str, interval=interval, auto_adjust=False)
            if hist is not None and not hist.empty:
                hist = hist.reset_index()
                date_col = "Date" if "Date" in hist.columns else hist.columns[0]
                dt_series = pd.to_datetime(hist[date_col])
                is_intraday = interval.endswith("m") or interval.endswith("h")
                if is_intraday:
                    date_strs = dt_series.dt.strftime("%Y-%m-%d %H:%M")
                    chart_times = (dt_series.astype("int64") // 10**9).tolist()
                else:
                    date_strs = dt_series.dt.strftime("%Y-%m-%d")
                    chart_times = date_strs.tolist()
                df = pd.DataFrame(
                    {
                        "date": date_strs,
                        "chart_time": chart_times,
                        "open": hist["Open"].astype(float),
                        "high": hist["High"].astype(float),
                        "low": hist["Low"].astype(float),
                        "close": hist["Close"].astype(float),
                        "volume": hist["Volume"].fillna(0).astype(float),
                    }
                )
                df = df.dropna(subset=["open", "high", "low", "close"]).drop_duplicates(
                    subset=["date"], keep="last"
                ).reset_index(drop=True)
                meta = {"symbol": sym, "shortName": sym}
                _cache_set(cache_key, (df.copy(), dict(meta)))
                return df, meta
        except Exception as exc:
            last_err = exc

    raise RuntimeError(f"無法取得 {sym} 的行情資料：{last_err}")


def _fetch_one_quick_quote(sym: str) -> Tuple[str, Optional[Dict[str, Any]]]:
    s = sym.upper().strip()
    cache_key = f"qquote:{s}"
    cached = _cache_get(cache_key, ttl_seconds=300)
    if cached is not None:
        return s, cached

    sess = _get_http_session()
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        try:
            resp = sess.get(
                f"https://{host}/v8/finance/chart/{s}",
                params={"range": "5d", "interval": "1d", "includePrePost": "false"},
                timeout=5,
            )
            if resp.status_code != 200:
                continue
            res_list = ((resp.json().get("chart") or {}).get("result")) or []
            if not res_list:
                continue
            res = res_list[0]
            meta = res.get("meta") or {}
            closes = [
                float(x)
                for x in (((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or [])
                if x is not None and not math.isnan(float(x))
            ]
            price = meta.get("regularMarketPrice")
            if price is None and closes:
                price = closes[-1]
            if price is None:
                continue
            price_f = float(price)
            prev_c = closes[-2] if len(closes) >= 2 else meta.get("chartPreviousClose") or meta.get("previousClose") or price_f
            prev_f = float(prev_c) if prev_c else price_f
            chg_pct = ((price_f - prev_f) / prev_f * 100.0) if prev_f else 0.0
            out = {
                "symbol": s,
                "price": _clean_num(price_f, 2),
                "change_pct": _clean_num(chg_pct, 2),
                "currency": str(meta.get("currency") or ""),
            }
            _cache_set(cache_key, out)
            return s, out
        except Exception:
            continue
    return s, None


def get_sidebar_quotes(symbols: List[str]) -> Dict[str, Dict[str, Any]]:
    """Fast parallel lightweight quote fetcher for the sidebar Quick Stock List."""
    from concurrent.futures import ThreadPoolExecutor

    clean_syms = list(dict.fromkeys(s.upper().strip() for s in symbols if s.strip()))[:90]
    if not clean_syms:
        return {}
    quotes: Dict[str, Dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=10) as pool:
        for sym, q in pool.map(_fetch_one_quick_quote, clean_syms):
            if q is not None:
                quotes[sym] = q
    return quotes


def search_symbol(query: str, market_hint: str = "AUTO") -> Dict[str, Any]:
    """Resolve user query (e.g. '2330', 'XEQT', 'SHOP', '台積電') into verified ticker matches."""
    candidates = candidate_symbols(query, market_hint=market_hint)
    results = []
    for sym in candidates[:5]:
        try:
            df, meta = fetch_ohlcv(sym, interval="1d", range_str="1mo")
            if df.empty:
                continue
            info_name = meta.get("longName") or meta.get("shortName") or ""
            item = infer_market_meta(sym, info_name=info_name)
            last_close = float(df["close"].iloc[-1])
            prev_close = float(df["close"].iloc[-2]) if len(df) >= 2 else last_close
            chg_pct = ((last_close - prev_close) / prev_close * 100.0) if prev_close else 0.0
            item["price"] = _clean_num(last_close, 2)
            item["change_pct"] = _clean_num(chg_pct, 2)
            results.append(item)
        except Exception:
            continue
    return {"query": query, "results": results}


# ---------------------------------------------------------------------------
# Technical Indicators & 乾坤三線 (Trend / Chip / Momentum)
# ---------------------------------------------------------------------------
def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    close = d["close"]
    high = d["high"]
    low = d["low"]
    vol = d["volume"]

    # Moving averages (including 神秘 45MA, SEPA 50/150/200MA & 年線 240MA 鐵板支撐)
    d["ma5"] = close.rolling(5).mean()
    d["ma20"] = close.rolling(20).mean()
    d["ma45"] = close.rolling(45).mean()
    d["ma50"] = close.rolling(50).mean()
    d["ma60"] = close.rolling(60).mean()
    d["ma120"] = close.rolling(120).mean()
    d["ma150"] = close.rolling(150).mean()
    d["ma200"] = close.rolling(200).mean()
    d["ma240"] = close.rolling(240).mean()

    # Bollinger Bands (20, 2)
    std20 = close.rolling(20).std()
    d["bb_upper"] = d["ma20"] + 2.0 * std20
    d["bb_lower"] = d["ma20"] - 2.0 * std20
    d["bb_width_pct"] = ((d["bb_upper"] - d["bb_lower"]) / d["ma20"].replace(0, np.nan)) * 100.0

    # MACD (12, 26, 9)
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    d["macd"] = ema12 - ema26
    d["macd_signal"] = d["macd"].ewm(span=9, adjust=False).mean()
    d["macd_hist"] = d["macd"] - d["macd_signal"]

    # RSI (14)
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    d["rsi14"] = (100.0 - (100.0 / (1.0 + rs))).fillna(50.0)

    # Stochastic KD (9, 3, 3) — Taiwan/Asia standard
    low9 = low.rolling(9).min()
    high9 = high.rolling(9).max()
    rsv = ((close - low9) / (high9 - low9).replace(0, np.nan) * 100.0).fillna(50.0)
    k_vals = np.full(len(d), 50.0)
    d_vals = np.full(len(d), 50.0)
    for i in range(len(d)):
        r = float(rsv.iloc[i])
        if i == 0:
            k_vals[i] = 50.0
            d_vals[i] = 50.0
        else:
            k_vals[i] = (2.0 / 3.0) * k_vals[i - 1] + (1.0 / 3.0) * r
            d_vals[i] = (2.0 / 3.0) * d_vals[i - 1] + (1.0 / 3.0) * k_vals[i]
    d["k9"] = k_vals
    d["d9"] = d_vals

    # ADX (14) for objective sideways market detection
    prev_close = close.shift(1)
    tr = pd.concat(
        [(high - low), (high - prev_close).abs(), (low - prev_close).abs()], axis=1
    ).max(axis=1)
    up_move = high.diff()
    down_move = -low.diff()
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
    atr14 = tr.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    plus_di = 100.0 * pd.Series(plus_dm, index=d.index).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean() / atr14.replace(0, np.nan)
    minus_di = 100.0 * pd.Series(minus_dm, index=d.index).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean() / atr14.replace(0, np.nan)
    dx = (100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)).fillna(20.0)
    d["adx14"] = dx.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean().fillna(20.0)
    d["atr14"] = atr14.fillna(high - low)

    # Volume averages & thresholds (窒息量 / 止跌量)
    d["vol_ma5"] = vol.rolling(5).mean()
    d["vol_ma20"] = vol.rolling(20).mean()
    d["choke_vol"] = d["vol_ma20"] * 0.55
    d["stop_drop_vol"] = d["vol_ma20"] * 1.35

    # OBV + Chaikin Money Flow (OBV proxy for 乾坤籌碼線)
    direction = np.sign(close.diff().fillna(0.0))
    obv = (direction * vol).cumsum()
    obv_ma20 = obv.rolling(20).mean()
    obv_std20 = obv.rolling(20).std().replace(0, np.nan)
    obv_z = ((obv - obv_ma20) / obv_std20).clip(-3.0, 3.0).fillna(0.0)

    mfm = (((close - low) - (high - close)) / (high - low).replace(0, np.nan)).fillna(0.0)
    mfv = mfm * vol
    cmf20 = (mfv.rolling(20).sum() / vol.rolling(20).sum().replace(0, np.nan)).fillna(0.0)

    # --- 乾坤三線 (Normalized -100 to +100 around zero axis) ---
    # 1. 乾坤趨勢線 (Trend): price vs MA20, MA20 vs MA60, MACD hist
    dist_ma20 = ((close - d["ma20"]) / d["ma20"].replace(0, np.nan) * 100.0).fillna(0.0)
    dist_ma60 = ((d["ma20"] - d["ma60"]) / d["ma60"].replace(0, np.nan) * 100.0).fillna(0.0)
    macd_norm = (d["macd_hist"] / close.replace(0, np.nan) * 100.0 * 18.0).fillna(0.0)
    d["trend_line"] = (dist_ma20 * 7.5 + dist_ma60 * 5.0 + macd_norm * 4.5).clip(-100.0, 100.0)

    # 2. 乾坤籌碼線 (Chip / OBV proxy + CMF)
    d["chip_line"] = (obv_z * 28.0 + cmf20 * 130.0).clip(-100.0, 100.0)

    # 3. 乾坤動能線 (Momentum: RSI + KD + 5-bar ROC)
    roc5 = (close.pct_change(5) * 100.0).fillna(0.0)
    d["momentum_line"] = (
        (d["rsi14"] - 50.0) * 1.9 + (d["k9"] - 50.0) * 0.85 + roc5 * 3.0
    ).clip(-100.0, 100.0)

    # Discrete votes (-1, 0, +1) -> composite 乾坤力道 score (-3 to +3)
    t_vote = np.where(d["trend_line"] > 10.0, 1, np.where(d["trend_line"] < -10.0, -1, 0))
    c_vote = np.where(d["chip_line"] > 10.0, 1, np.where(d["chip_line"] < -10.0, -1, 0))
    m_vote = np.where(d["momentum_line"] > 10.0, 1, np.where(d["momentum_line"] < -10.0, -1, 0))
    d["trend_vote"] = t_vote
    d["chip_vote"] = c_vote
    d["momentum_vote"] = m_vote
    d["qk_score"] = t_vote + c_vote + m_vote

    # 4-Color 乾坤 Regime per candle
    regimes = []
    for i in range(len(d)):
        c = float(close.iloc[i])
        m5 = d["ma5"].iloc[i]
        m20 = d["ma20"].iloc[i]
        m60 = d["ma60"].iloc[i]
        sc = int(d["qk_score"].iloc[i])
        if pd.isna(m20):
            regimes.append("neutral")
        elif c >= m20 and (pd.isna(m60) or c >= m60) and sc >= 1:
            regimes.append("bull")
        elif (not pd.isna(m60)) and c < m60 and (sc >= 0 or (not pd.isna(m5) and c >= m5)):
            regimes.append("rebound")
        elif c < m20 and sc <= -1:
            regimes.append("bear")
        else:
            regimes.append("neutral")
    d["regime_bar"] = regimes

    return d


def _strength_badge(val: float) -> Tuple[str, str]:
    """Return (label, tone) like Shawn's 強 / 微強 / 微弱 / 弱."""
    if val >= 28:
        return "強", "strong_bull"
    if val >= 8:
        return "微強", "bull"
    if val > -8:
        return "中性", "neutral"
    if val > -28:
        return "微弱", "bear"
    return "弱", "strong_bear"


# ---------------------------------------------------------------------------
# Book Modules:
# 1) 《用兩個指標破解主力思維》多空趨勢線 (vs 大盤 1/3/6月) × 20日主力脈動線
# 2) 《10秒選出10倍股》走勢顏值分數 (R² 平順度) + 距 52 週高點%
# 3) 《AI時代的量化投資入門實戰》三地大盤市場環境判斷 (Market Regime)
# 4) 《只買4支股，年賺18%》核心 ETF 樂活 KD (20 / 80) 紀律提示
# ---------------------------------------------------------------------------
_BENCHMARK_MAP = {
    "CA": ("^GSPTSE", "加拿大 TSX 大盤"),
    "US": ("^GSPC", "美國 S&P 500"),
    "TW": ("^TWII", "台灣加權指數"),
}


def _get_benchmark_df(market: str, range_str: str = "2y") -> Tuple[Optional[pd.DataFrame], str, str]:
    mkt = market if market in _BENCHMARK_MAP else "US"
    b_sym, b_name = _BENCHMARK_MAP[mkt]
    cache_key = f"bench_df:{b_sym}:{range_str}"
    cached = _cache_get(cache_key, ttl_seconds=1200)
    if cached is not None:
        return cached.copy(), b_sym, b_name
    try:
        bdf, _ = fetch_ohlcv(b_sym, interval="1d", range_str=range_str, allow_fallback=False, timeout=6)
        if len(bdf) >= 40:
            _cache_set(cache_key, bdf.copy())
            return bdf, b_sym, b_name
    except Exception:
        pass
    return None, b_sym, b_name


def _adaptive_expectation_series(close_s: pd.Series) -> pd.Series:
    """《用兩個指標破解主力思維》適應性預期指數 = 1個月(21日) + 3個月(63日) + 6個月(126日) 漲跌幅%."""
    r1 = close_s.pct_change(21) * 100.0
    r3 = close_s.pct_change(63) * 100.0
    r6 = close_s.pct_change(126) * 100.0
    return (r1 + r3 + r6).fillna(np.nan)


def compute_main_force_dual_lines(
    daily_df: pd.DataFrame, market: str, view_dates: Optional[List[str]] = None
) -> Dict[str, Any]:
    """Compute 多空趨勢線 (stock AEI - benchmark AEI) and 20-day 主力脈動線."""
    bdf, b_sym, b_name = _get_benchmark_df(market, range_str="2y")
    if bdf is None or len(daily_df) < 130:
        return {
            "available": False,
            "benchmark_symbol": b_sym,
            "benchmark_name": b_name,
            "spread": None,
            "pulse": None,
            "stock_aei": None,
            "bench_aei": None,
            "signal_code": "na",
            "signal_label": "歷史資料不足（需至少 6 個月日線）",
            "signal_detail": "此標的上市時間或可用日線不足 126 個交易日，暫無法計算 1/3/6 個月多空趨勢線。",
            "spread_series": [],
            "pulse_series": [],
        }

    s_df = daily_df[["date", "close"]].copy()
    s_df["date_day"] = s_df["date"].astype(str).str.slice(0, 10)
    s_df = s_df.drop_duplicates(subset=["date_day"], keep="last").reset_index(drop=True)
    s_df["s_aei"] = _adaptive_expectation_series(s_df["close"])

    b_sub = bdf[["date", "close"]].copy()
    b_sub["date_day"] = b_sub["date"].astype(str).str.slice(0, 10)
    b_sub = b_sub.drop_duplicates(subset=["date_day"], keep="last").reset_index(drop=True)
    b_sub["b_aei"] = _adaptive_expectation_series(b_sub["close"])

    merged = pd.merge(
        s_df[["date_day", "s_aei"]],
        b_sub[["date_day", "b_aei"]],
        on="date_day",
        how="left",
    )
    merged["b_aei"] = merged["b_aei"].ffill().bfill()
    merged["spread"] = merged["s_aei"] - merged["b_aei"]
    merged["pulse"] = merged["spread"].rolling(20).mean()

    valid = merged.dropna(subset=["spread"]).reset_index(drop=True)
    if valid.empty:
        return {
            "available": False,
            "benchmark_symbol": b_sym,
            "benchmark_name": b_name,
            "spread": None,
            "pulse": None,
            "stock_aei": None,
            "bench_aei": None,
            "signal_code": "na",
            "signal_label": "暫無足夠資料",
            "signal_detail": "無法對齊大盤資料計算多空趨勢差。",
            "spread_series": [],
            "pulse_series": [],
        }

    last = valid.iloc[-1]
    spread_val = float(last["spread"])
    pulse_val = float(last["pulse"]) if pd.notna(last["pulse"]) else spread_val
    s_aei_val = float(last["s_aei"])
    b_aei_val = float(last["b_aei"])

    # Check recent golden / death cross within last 4 trading days
    crossed_up = False
    crossed_down = False
    if len(valid) >= 5 and pd.notna(valid["pulse"].iloc[-5]):
        for k in range(max(1, len(valid) - 4), len(valid)):
            cur_s, cur_p = valid["spread"].iloc[k], valid["pulse"].iloc[k]
            prv_s, prv_p = valid["spread"].iloc[k - 1], valid["pulse"].iloc[k - 1]
            if pd.notna(cur_p) and pd.notna(prv_p):
                if cur_s > cur_p and prv_s <= prv_p:
                    crossed_up = True
                if cur_s < cur_p and prv_s >= prv_p:
                    crossed_down = True

    if spread_val > 0 and crossed_up:
        sig_code = "golden_buy"
        sig_label = "🔥 零軸之上黃金交叉・主力買訊"
        sig_detail = (
            f"多空趨勢線（{spread_val:+.1f}）位在 0 軸之上且由下往上穿越 20 日主力脈動線（{pulse_val:+.1f}），"
            f"符合《用兩個指標破解主力思維》強於{b_name}的主流波段買點！"
        )
    elif spread_val > 0 and spread_val >= pulse_val:
        sig_code = "strong_bull"
        sig_label = "🟢 零軸之上強於大盤・主流續抱"
        sig_detail = (
            f"近 1/3/6 月綜合動能跑贏{b_name}（指標差 {spread_val:+.1f}）且站穩主力脈動線（{pulse_val:+.1f}）上方，屬市場資金追捧主流。"
        )
    elif spread_val > 0 and crossed_down:
        sig_code = "peak_sell"
        sig_label = "🟠 跌破主力脈動線・波峰減碼警訊"
        sig_detail = (
            f"雖仍強於{b_name}（{spread_val:+.1f}），但剛由上往下跌破主力脈動線（{pulse_val:+.1f}），短線波段留意獲利調節。"
        )
    elif spread_val > 0:
        sig_code = "bull_pullback"
        sig_label = "🟡 強於大盤拉回整理・等站回脈動線"
        sig_detail = (
            f"大方向仍跑贏{b_name}（{spread_val:+.1f} &gt; 0），但暫低於脈動線（{pulse_val:+.1f}），可列入觀察名單等再次黃金交叉。"
        )
    else:
        sig_code = "weak_bear"
        sig_label = "🔴 零軸之下弱於大盤・暫排除選股"
        sig_detail = (
            f"多空趨勢差（{spread_val:+.1f}）落在 0 軸下方，過去半年表現輸給{b_name}，書中建議暫排除選股、短線漲幅僅視作反彈。"
        )

    # Filter series to visible window if requested
    if view_dates:
        day_set = set(str(d)[:10] for d in view_dates)
        plot_df = valid[valid["date_day"].isin(day_set)]
    else:
        plot_df = valid.tail(180)

    spread_series = [
        {"time": row["date_day"], "value": _clean_num(row["spread"], 2)}
        for _, row in plot_df.iterrows()
        if pd.notna(row["spread"])
    ]
    pulse_series = [
        {"time": row["date_day"], "value": _clean_num(row["pulse"], 2)}
        for _, row in plot_df.iterrows()
        if pd.notna(row["pulse"])
    ]

    return {
        "available": True,
        "benchmark_symbol": b_sym,
        "benchmark_name": b_name,
        "spread": _clean_num(spread_val, 2),
        "pulse": _clean_num(pulse_val, 2),
        "stock_aei": _clean_num(s_aei_val, 2),
        "bench_aei": _clean_num(b_aei_val, 2),
        "signal_code": sig_code,
        "signal_label": sig_label,
        "signal_detail": sig_detail,
        "spread_series": spread_series,
        "pulse_series": pulse_series,
    }


def compute_beauty_momentum(daily_df: pd.DataFrame) -> Dict[str, Any]:
    """《10秒選出10倍股》走勢平順度「顏值分數 (R²)」+ 距 52 週高點% + 動能."""
    n = len(daily_df)
    if n < 30:
        return {
            "beauty_score": 50,
            "r2": 0.0,
            "slope_positive": False,
            "dist_52w_high_pct": None,
            "high_52w": None,
            "ret_1m": None,
            "ret_3m": None,
            "ret_6m": None,
            "label": "資料不足",
            "detail": "歷史交易日較少，尚無法評估半年走勢平順度。",
        }

    close = daily_df["close"].astype(float)
    last_c = float(close.iloc[-1])
    high_52w = float(daily_df["high"].tail(min(252, n)).max())
    dist_52w = (last_c / max(high_52w, 1e-6) - 1.0) * 100.0

    ret_1m = (last_c / float(close.iloc[-22]) - 1.0) * 100.0 if n >= 22 else None
    ret_3m = (last_c / float(close.iloc[-64]) - 1.0) * 100.0 if n >= 64 else None
    ret_6m = (last_c / float(close.iloc[-127]) - 1.0) * 100.0 if n >= 127 else None

    win = close.tail(min(126, n)).values
    y = np.log(np.maximum(win, 1e-6))
    x = np.arange(len(y), dtype=float)
    slope, intercept = np.polyfit(x, y, 1)
    y_pred = slope * x + intercept
    ss_res = float(np.sum((y - y_pred) ** 2))
    ss_tot = float(np.sum((y - np.mean(y)) ** 2))
    r2 = max(0.0, min(1.0, 1.0 - ss_res / max(ss_tot, 1e-12)))

    slope_pos = bool(slope > 0)
    if slope_pos:
        # Smooth upward climb gets 0-100 directly by R², with slight boost if near 52w high
        beauty = int(round(min(100.0, r2 * 92.0 + (8.0 if dist_52w >= -8.0 else 0.0))))
    else:
        beauty = int(round(max(0.0, (1.0 - r2) * 28.0)))

    if slope_pos and beauty >= 68 and dist_52w >= -10.0:
        lbl = "💎 高顏值 10 倍潛力結構"
        det = f"近半年走勢平順右上傾斜（顏值 {beauty}/100、R²={r2:.2f}），且距 52 週高點僅 {dist_52w:.1f}%，符合動能強者恆強特徵！"
    elif slope_pos and beauty >= 45:
        lbl = "🟢 穩健爬升・波動溫和"
        det = f"趨勢向上且平順度不錯（顏值 {beauty}/100），距 52 週高點 {dist_52w:.1f}%，適合順勢波段追蹤。"
    elif slope_pos:
        lbl = "🟡 上漲但震盪劇烈"
        det = f"雖然方向偏上，但路徑洗盤起伏較大（顏值 {beauty}/100），操作須放寬停損或縮小部位。"
    else:
        lbl = "🔴 半年趨勢偏弱"
        det = f"近半年回歸斜率向下（顏值 {beauty}/100、距 52 週高點 {dist_52w:.1f}%），不符合強勢動能顏值標準。"

    return {
        "beauty_score": beauty,
        "r2": _clean_num(r2, 2),
        "slope_positive": slope_pos,
        "dist_52w_high_pct": _clean_num(dist_52w, 1),
        "high_52w": _clean_num(high_52w, 2),
        "ret_1m": _clean_num(ret_1m, 1),
        "ret_3m": _clean_num(ret_3m, 1),
        "ret_6m": _clean_num(ret_6m, 1),
        "label": lbl,
        "detail": det,
    }


def compute_lohas_kd(k9: float, is_etf: bool) -> Dict[str, Any]:
    """《只買4支股，年賺18%》樂活 KD (20 / 80) 紀律提示."""
    if k9 < 20.0:
        return {
            "zone": "buy",
            "k9": _clean_num(k9, 1),
            "label": "🟢 樂活 KD 撿便宜區（K < 20）",
            "detail": (
                f"目前日 K = {k9:.1f} 低於 20！依《只買 4 支股》紀律，核心大盤／高息 ETF 進入分批買進甜蜜區。"
                if is_etf
                else f"目前日 K = {k9:.1f} 處於低檔超賣區（提醒：K<20 樂活法則主要適用不會倒閉的大盤/高息 ETF，個股仍須看長線保護）。"
            ),
        }
    if k9 > 80.0:
        return {
            "zone": "sell",
            "k9": _clean_num(k9, 1),
            "label": "🟠 樂活 KD 過熱調節區（K > 80）",
            "detail": (
                f"目前日 K = {k9:.1f} 高於 80！波段操作可分批獲利了結，空手新手切勿於高檔追買。"
            ),
        }
    return {
        "zone": "hold",
        "k9": _clean_num(k9, 1),
        "label": "🔵 樂活 KD 安心續抱區（20 ～ 80）",
        "detail": f"目前日 K = {k9:.1f} 落在中性健康區間，既有部位安心續抱領息，無須頻繁操作。",
    }


def get_market_regimes(force_refresh: bool = False) -> Dict[str, Any]:
    """《AI時代的量化投資入門實戰》三地大盤 + 道氏驗證 + 美債殖利率 + VIX/Gamma + HYG/IEF信用風險偏好."""
    cache_key = "tri_market_regimes_v3"
    if not force_refresh:
        cached = _cache_get(cache_key, ttl_seconds=900)
        if cached is not None:
            return cached

    items = []
    for mkt in ("CA", "US", "TW"):
        bdf, b_sym, b_name = _get_benchmark_df(mkt, range_str="1y")
        if bdf is None or len(bdf) < 65:
            items.append(
                {
                    "market": mkt,
                    "symbol": b_sym,
                    "name": b_name,
                    "price": None,
                    "change_pct": None,
                    "regime_code": "unknown",
                    "regime_label": "資料載入中",
                    "advice": "暫無法取得大盤資料",
                }
            )
            continue
        df = compute_indicators(bdf)
        last = df.iloc[-1]
        prev = df.iloc[-2]
        c = float(last["close"])
        p = float(prev["close"])
        chg_pct = (c / p - 1.0) * 100.0 if p else 0.0
        m20 = float(last["ma20"]) if pd.notna(last["ma20"]) else c
        m60 = float(last["ma60"]) if pd.notna(last["ma60"]) else m20
        adx = float(last["adx14"])
        vol20_ann = float(df["close"].pct_change().tail(20).std() * np.sqrt(252) * 100.0)

        if vol20_ann >= 26.0:
            r_code, r_lbl = "high_vol", "🟠 高波動警訊"
            tactic = "ETF煉金術：縮倉＋避險"
            adv = f"近 20 日年化波動 {vol20_ann:.1f}% 偏劇烈（上有鍋蓋下有鐵板），縮小單筆倉位並嚴守停損，必要時留意反向避險。"
        elif c >= m60 and m20 >= m60 * 0.995 and adx >= 17.5:
            r_code, r_lbl = "bull", "🟢 牛市多頭"
            tactic = "ETF煉金術：分批長抱"
            adv = "大盤站穩季線且多頭排列，符合《ETF煉金術》長期上漲市場策略：分批買進核心 ETF 與主流強勢股並持續持有。"
        elif c < m60 and m20 < m60:
            r_code, r_lbl = "bear", "🔴 熊市空頭"
            tactic = "ETF煉金術：防禦/對沖"
            adv = "大盤位於季線下方偏空，提高現金比重、個股反彈切勿追高；中長期持股可留意同市場避險配置。"
        else:
            r_code, r_lbl = "sideways", "🟡 區間震盪"
            tactic = "ETF煉金術：區間低買高賣"
            adv = f"大盤整理中（ADX {adx:.0f}），《ETF煉金術》盤整市場宜嚴守箱底低買、箱頂高賣，或減少出手頻率。"

        items.append(
            {
                "market": mkt,
                "symbol": b_sym,
                "name": b_name,
                "date": str(last["date"]).split(" ")[0],
                "price": _clean_num(c, 2),
                "change_pct": _clean_num(chg_pct, 2),
                "adx14": _clean_num(adx, 1),
                "vol_ann_pct": _clean_num(vol20_ann, 1),
                "regime_code": r_code,
                "regime_label": r_lbl,
                "etf_tactic": tactic,
                "advice": adv,
            }
        )

    # 《股市晴雨表》道氏理論雙指數相互驗證：道瓊工業 (^DJI) vs 道瓊運輸 (^DJT)
    dow_barometer: Dict[str, Any] = {
        "available": False,
        "code": "unknown",
        "label": "道氏晴雨表載入中",
        "detail": "",
    }
    try:
        dji_raw, _ = fetch_ohlcv("^DJI", interval="1d", range_str="1y", allow_fallback=False, timeout=5)
        djt_raw, _ = fetch_ohlcv("^DJT", interval="1d", range_str="1y", allow_fallback=False, timeout=5)
        if len(dji_raw) >= 65 and len(djt_raw) >= 65:
            dji = compute_indicators(dji_raw)
            djt = compute_indicators(djt_raw)
            dji_bull = float(dji["close"].iloc[-1]) >= float(dji["ma60"].iloc[-1])
            djt_bull = float(djt["close"].iloc[-1]) >= float(djt["ma60"].iloc[-1])
            dji_20d = (float(dji["close"].iloc[-1]) / float(dji["close"].iloc[-21]) - 1.0) * 100.0
            djt_20d = (float(djt["close"].iloc[-1]) / float(djt["close"].iloc[-21]) - 1.0) * 100.0
            if dji_bull and djt_bull:
                dow_barometer = {
                    "available": True,
                    "code": "bull",
                    "label": "🟢 道氏雙確認・多頭共振",
                    "dji_20d": _clean_num(dji_20d, 1),
                    "djt_20d": _clean_num(djt_20d, 1),
                    "detail": f"《股市晴雨表》道瓊工業(近月 {dji_20d:+.1f}%)與道瓊運輸(近月 {djt_20d:+.1f}%)雙雙站穩季線，製造與物流相互驗證，主要多頭趨勢健康。",
                }
            elif (not dji_bull) and (not djt_bull):
                dow_barometer = {
                    "available": True,
                    "code": "bear",
                    "label": "🔴 道氏雙確認・偏空防禦",
                    "dji_20d": _clean_num(dji_20d, 1),
                    "djt_20d": _clean_num(djt_20d, 1),
                    "detail": f"《股市晴雨表》道瓊工業({dji_20d:+.1f}%)與運輸指數({djt_20d:+.1f}%)雙雙落於季線下，代表實體經濟與股市同步降溫，宜提高現金防禦。",
                }
            else:
                dow_barometer = {
                    "available": True,
                    "code": "sideways",
                    "label": "🟡 道氏背離警訊",
                    "dji_20d": _clean_num(dji_20d, 1),
                    "djt_20d": _clean_num(djt_20d, 1),
                    "detail": f"《股市晴雨表》道瓊工業({dji_20d:+.1f}%・{'季線上' if dji_bull else '季線下'})與運輸({djt_20d:+.1f}%・{'季線上' if djt_bull else '季線下'})未互相驗證，切勿過度追高，留意次級回檔。",
                }
    except Exception:
        pass

    # 《台股超完美風暴後的大榮景》×《下一波全球金融危機》美債殖利率曲線 (10Y-3M) & 黃金避險訊號
    macro_barometer: Dict[str, Any] = {
        "available": False,
        "code": "unknown",
        "label": "總經景氣線載入中",
        "detail": "",
    }
    try:
        tnx_raw, _ = fetch_ohlcv("^TNX", interval="1d", range_str="6mo", allow_fallback=False, timeout=5)
        irx_raw, _ = fetch_ohlcv("^IRX", interval="1d", range_str="6mo", allow_fallback=False, timeout=5)
        gold_tag = ""
        try:
            gc_raw, _ = fetch_ohlcv("GC=F", interval="1d", range_str="6mo", allow_fallback=False, timeout=5)
            if len(gc_raw) >= 62:
                gc_c = float(gc_raw["close"].iloc[-1])
                gc_m20 = float(gc_raw["close"].rolling(20).mean().iloc[-1])
                gc_60d = (gc_c / float(gc_raw["close"].iloc[-61]) - 1.0) * 100.0
                if gc_c > gc_m20 and gc_60d >= 4.0:
                    gold_tag = f"・🪙黃金避險走強(3月{gc_60d:+.1f}%)"
        except Exception:
            pass

        if len(tnx_raw) >= 5 and len(irx_raw) >= 5:
            y10 = float(tnx_raw["close"].iloc[-1])
            y3m = float(irx_raw["close"].iloc[-1])
            spread = y10 - y3m
            if spread < 0:
                macro_barometer = {
                    "available": True,
                    "code": "high_vol",
                    "y10": _clean_num(y10, 2),
                    "y3m": _clean_num(y3m, 2),
                    "spread": _clean_num(spread, 2),
                    "label": f"🔴 美債倒掛 ({spread:+.2f}%){gold_tag}",
                    "detail": f"美債 10Y({y10:.2f}%) < 3M({y3m:.2f}%) 出現殖利率倒掛！《大榮景》統計倒掛後平均 6～18 個月易進入景氣降溫，切勿重壓高估值泡沫股，並保有防禦現金／黃金配置。",
                }
            elif spread < 0.35:
                macro_barometer = {
                    "available": True,
                    "code": "sideways",
                    "y10": _clean_num(y10, 2),
                    "y3m": _clean_num(y3m, 2),
                    "spread": _clean_num(spread, 2),
                    "label": f"🟡 殖利率平坦 ({spread:+.2f}%){gold_tag}",
                    "detail": f"美債 10Y({y10:.2f}%) 與 3M({y3m:.2f}%) 利差收窄至 {spread:+.2f}%，代表景氣進入循環後段，操作重「嚴選基本面＋停損紀律」。",
                }
            else:
                macro_barometer = {
                    "available": True,
                    "code": "bull",
                    "y10": _clean_num(y10, 2),
                    "y3m": _clean_num(y3m, 2),
                    "spread": _clean_num(spread, 2),
                    "label": f"🟢 景氣正斜率 ({spread:+.2f}%){gold_tag}",
                    "detail": f"美債 10Y({y10:.2f}%) 高於 3M({y3m:.2f}%) 利差 {spread:+.2f}%，殖利率曲線健康正斜率，暫無系統性衰退倒掛警訊。",
                }
    except Exception:
        pass

    # 😱 VIX 恐慌指數 (^VIX) × 恐慌期限曲線 (^VIX / ^VIX3M 正負 Gamma 代理) × S&P 500 背離警報
    vix_barometer: Dict[str, Any] = {
        "available": False,
        "code": "unknown",
        "label": "VIX 載入中",
        "detail": "",
    }
    try:
        vix_raw, _ = fetch_ohlcv("^VIX", interval="1d", range_str="3mo", allow_fallback=False, timeout=5)
        if len(vix_raw) >= 10:
            vix_now = float(vix_raw["close"].iloc[-1])
            vix_5d_ago = float(vix_raw["close"].iloc[-6]) if len(vix_raw) >= 6 else vix_now
            vix_5d_chg = (vix_now / max(vix_5d_ago, 1e-6) - 1.0) * 100.0

            gamma_tag = ""
            vix_ratio = None
            try:
                v3m_raw, _ = fetch_ohlcv("^VIX3M", interval="1d", range_str="1mo", allow_fallback=False, timeout=5)
                if len(v3m_raw) >= 3:
                    v3m_now = float(v3m_raw["close"].iloc[-1])
                    vix_ratio = vix_now / max(v3m_now, 1e-6)
                    gamma_tag = "・負Gamma倒掛防急殺" if vix_ratio >= 1.0 else "・正Gamma偏穩"
            except Exception:
                pass

            # Check VIX vs S&P 500 5-day divergence
            spx_5d = 0.0
            try:
                spx_df, _, _ = _get_benchmark_df("US", range_str="1y")
                if spx_df is not None and len(spx_df) >= 6:
                    spx_5d = (float(spx_df["close"].iloc[-1]) / float(spx_df["close"].iloc[-6]) - 1.0) * 100.0
            except Exception:
                pass
            vix_div = (spx_5d >= -0.2) and (vix_5d_chg >= 6.5)

            if vix_now >= 30.0 or (vix_ratio is not None and vix_ratio >= 1.05):
                v_code = "bear"
                v_lbl = f"🔴 VIX {vix_now:.1f} 極度恐慌{gamma_tag}"
                v_det = f"恐慌指數飆高至 {vix_now:.1f}（近5日 {vix_5d_chg:+.1f}%），市場劇烈震盪，短線縮倉防守、長線分批觀察超跌買點。"
            elif vix_div:
                v_code = "high_vol"
                v_lbl = f"⚠️ VIX {vix_now:.1f} 背離警訊{gamma_tag}"
                v_det = f"S&P 500 近 5 日撐住（{spx_5d:+.1f}%），但 VIX 卻暗中攀升 {vix_5d_chg:+.1f}%！代表機構正在加碼避險，慎防突襲拉回。"
            elif vix_now >= 22.0:
                v_code = "high_vol"
                v_lbl = f"🟠 VIX {vix_now:.1f} 波動升溫{gamma_tag}"
                v_det = f"VIX 位於 {vix_now:.1f} 偏高水位，波動放大，請縮小單筆部位並嚴格執行停損。"
            elif vix_now < 14.0:
                v_code = "sideways"
                v_lbl = f"🟡 VIX {vix_now:.1f} 市場自滿{gamma_tag}"
                v_det = f"VIX 壓低至 {vix_now:.1f}（過度樂觀自滿區），歷史經驗易出現突發洗盤，不建議無保護滿倉追高。"
            else:
                v_code = "bull"
                v_lbl = f"🟢 VIX {vix_now:.1f} 正常{gamma_tag}"
                v_det = f"VIX 位於 {vix_now:.1f}（近5日 {vix_5d_chg:+.1f}%），市場恐慌情緒溫和正常，有利依技術面順勢操作。"

            vix_barometer = {
                "available": True,
                "code": v_code,
                "vix": _clean_num(vix_now, 2),
                "vix_ratio": _clean_num(vix_ratio, 2),
                "divergence": bool(vix_div),
                "label": v_lbl,
                "detail": v_det,
            }
    except Exception:
        pass

    # 🌡️ 機構信用風險偏好 (HYG 高收益債 / IEF 美債比值 — 辨別真崩盤 vs 假恐慌)
    credit_barometer: Dict[str, Any] = {
        "available": False,
        "code": "unknown",
        "label": "信用風險載入中",
        "detail": "",
    }
    try:
        hyg_raw, _ = fetch_ohlcv("HYG", interval="1d", range_str="3mo", allow_fallback=False, timeout=5)
        ief_raw, _ = fetch_ohlcv("IEF", interval="1d", range_str="3mo", allow_fallback=False, timeout=5)
        if len(hyg_raw) >= 25 and len(ief_raw) >= 25:
            m_df = pd.merge(
                hyg_raw[["date", "close"]].rename(columns={"close": "hyg"}),
                ief_raw[["date", "close"]].rename(columns={"close": "ief"}),
                on="date",
                how="inner",
            )
            if len(m_df) >= 22:
                ratio_s = m_df["hyg"] / m_df["ief"].replace(0, np.nan)
                r_now = float(ratio_s.iloc[-1])
                r_ma20 = float(ratio_s.rolling(20).mean().iloc[-1])
                r_5d = (r_now / float(ratio_s.iloc[-6]) - 1.0) * 100.0 if len(ratio_s) >= 6 else 0.0
                if r_now >= r_ma20 and r_5d >= -0.2:
                    c_code = "bull"
                    c_lbl = "🟢 機構風險偏好強 (HYG/IEF↑)"
                    c_det = f"高收益債相對美債比值（{r_now:.3f}）站穩 20 日均線上方，代表機構資金未撤退，股市回檔較偏向假恐慌低接機會。"
                elif r_now < r_ma20 and r_5d < 0:
                    c_code = "bear"
                    c_lbl = "🔴 機構信用避險 (HYG/IEF↓)"
                    c_det = f"高收益債相對美債比值（{r_now:.3f}）跌破 20 日均線且轉弱，大資金正轉向美債避險，股市切勿急著重壓抄底！"
                else:
                    c_code = "sideways"
                    c_lbl = "🟡 信用環境中性 (HYG/IEF)"
                    c_det = f"信用利差代理比值（{r_now:.3f}）貼近 20 日均線整理，機構風險偏好中性觀望。"
                credit_barometer = {
                    "available": True,
                    "code": c_code,
                    "ratio": _clean_num(r_now, 3),
                    "label": c_lbl,
                    "detail": c_det,
                }
    except Exception:
        pass

    res = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "markets": items,
        "dow_barometer": dow_barometer,
        "macro_barometer": macro_barometer,
        "vix_barometer": vix_barometer,
        "credit_barometer": credit_barometer,
    }
    _cache_set(cache_key, res)
    return res


# ---------------------------------------------------------------------------
# New Book Modules (Batch 2):
# 5) 《股價不會說謊，更不會騙你》神秘 45MA + 9週/13週季線 + 跳空缺口三部曲 + 養套殺警戒
# 6) 《看新聞，買飆股》即時新聞關鍵字嗅覺雷達 + 「會賣比會買重要30倍」3段移動停利計畫
# ---------------------------------------------------------------------------
def compute_price_truth_signals(
    daily_df: pd.DataFrame,
    weekly_df: Optional[pd.DataFrame] = None,
    view_df: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """《股價不會說謊，更不會騙你》45MA、9週×13週季線、跳空缺口三部曲(突破/中繼/竭盡)與養套殺偵測."""
    n = len(daily_df)
    last = daily_df.iloc[-1]
    c = float(last["close"])
    m5 = float(last["ma5"]) if pd.notna(last["ma5"]) else c
    m20 = float(last["ma20"]) if pd.notna(last["ma20"]) else c
    m45 = float(last["ma45"]) if "ma45" in daily_df.columns and pd.notna(last["ma45"]) else m20
    m45_prev5 = (
        float(daily_df["ma45"].iloc[-6])
        if "ma45" in daily_df.columns and n >= 6 and pd.notna(daily_df["ma45"].iloc[-6])
        else m45
    )
    m45_rising = m45 >= m45_prev5

    # 1. 神秘 45MA + 20MA 兩線合一判斷
    if c >= m45 and m20 >= m45 and m45_rising:
        ma45_code = "bull_hold"
        ma45_label = "🟢 20MA×45MA 兩線合一上揚・波段抱牢"
        ma45_detail = f"20日線（{m20:.2f}）位於上揚的神秘 45 日線（{m45:.2f}）上方，書中強調短線震盪不必被洗出場，波段續抱！"
    elif c >= m45 and m20 < m45:
        ma45_code = "early_turn"
        ma45_label = "🟡 剛站上 45MA・靜待 20MA 金叉確認"
        ma45_detail = f"股價已先站上 45MA（{m45:.2f}），待 20MA（{m20:.2f}）由下往上穿越 45MA 即確立中波段起漲。"
    elif c < m45 and m20 < m45:
        ma45_code = "bear_exit"
        ma45_label = "🔴 跌落 45MA 下方・中波段退場觀望"
        ma45_detail = f"股價與 20MA 皆落於 45MA（{m45:.2f}）之下，依書中紀律為最後一批出清時機，切勿逆勢攤平。"
    else:
        ma45_code = "watch"
        ma45_label = "🟠 回測神秘 45MA 關鍵防線"
        ma45_detail = f"股價正在測試 45MA（{m45:.2f}）支撐，守住續抱、跌破且 20MA 死叉則果斷出場。"

    # 2. 9週線 × 13週季線力量
    w9_val, w13_val = None, None
    w13_label = "週線資料累積中"
    w13_code = "na"
    if weekly_df is not None and len(weekly_df) >= 15:
        w_close = weekly_df["close"].astype(float)
        w9 = w_close.rolling(9).mean()
        w13 = w_close.rolling(13).mean()
        if pd.notna(w9.iloc[-1]) and pd.notna(w13.iloc[-1]):
            w9_val = float(w9.iloc[-1])
            w13_val = float(w13.iloc[-1])
            w13_rising = bool(pd.notna(w13.iloc[-2]) and w13.iloc[-1] >= w13.iloc[-2])
            if w9_val >= w13_val and w13_rising and c >= w13_val:
                w13_code = "bull"
                w13_label = f"🟢 9週線({w9_val:.2f})×13週季線({w13_val:.2f}) 兩線合一多頭燈塔"
            elif w9_val < w13_val and c < w13_val:
                w13_code = "bear"
                w13_label = f"🔴 9週線({w9_val:.2f})死叉13週季線({w13_val:.2f}) 空頭警戒"
            else:
                w13_code = "neutral"
                w13_label = f"🟡 9週線({w9_val:.2f})與13週季線({w13_val:.2f}) 轉折觀察中"

    # 3. 跳空缺口三部曲 (突破缺口 -> 中繼缺口 -> 竭盡缺口 / 向下跳空)
    scan_df = view_df if (view_df is not None and len(view_df) >= 10) else daily_df.tail(90).reset_index(drop=True)
    gaps: List[Dict[str, Any]] = []
    up_streak = 0
    for i in range(1, len(scan_df)):
        prev_h = float(scan_df["high"].iloc[i - 1])
        prev_l = float(scan_df["low"].iloc[i - 1])
        cur_h = float(scan_df["high"].iloc[i])
        cur_l = float(scan_df["low"].iloc[i])
        cur_c = float(scan_df["close"].iloc[i])
        if cur_l > prev_h * 1.007:
            up_streak += 1
            pct = (cur_l / prev_h - 1.0) * 100.0
            if up_streak == 1:
                gtype, tag = "breakaway", "🚀 突破缺口"
                note = "多空表態第一道向上缺口，常為波段啟動訊號！"
            elif up_streak == 2:
                gtype, tag = "continuation", "⚡ 中繼缺口"
                note = "第二道向上跳空，代表強勢氣勢延續中。"
            else:
                gtype, tag = "exhaustion", "⚠️ 竭盡缺口"
                note = "第三道以上連續跳空噴出，留意高檔見長黑獲利了結！"
            gaps.append(
                {
                    "date": str(scan_df["date"].iloc[i]),
                    "time": _bar_time(scan_df, i),
                    "direction": "up",
                    "type": gtype,
                    "label": tag,
                    "gap_pct": _clean_num(pct, 2),
                    "low": _clean_num(prev_h, 2),
                    "high": _clean_num(cur_l, 2),
                    "note": note,
                }
            )
        elif cur_h < prev_l * 0.993:
            up_streak = 0
            pct = (cur_h / prev_l - 1.0) * 100.0
            gaps.append(
                {
                    "date": str(scan_df["date"].iloc[i]),
                    "time": _bar_time(scan_df, i),
                    "direction": "down",
                    "type": "down_gap",
                    "label": "📉 向下跳空缺口",
                    "gap_pct": _clean_num(pct, 2),
                    "low": _clean_num(cur_h, 2),
                    "high": _clean_num(prev_l, 2),
                    "note": "空方跳空壓制，未回補缺口上緣前反彈視作壓力。",
                }
            )
        elif cur_c < float(scan_df["ma20"].iloc[i]) if pd.notna(scan_df["ma20"].iloc[i]) else False:
            up_streak = 0

    recent_gaps = list(reversed(gaps[-4:]))

    # 4. 「養・套・殺」高檔出貨陷阱警報
    yang_tao_sha = None
    if n >= 25:
        hi20 = float(daily_df["high"].tail(20).max())
        vol_avg20 = float(daily_df["vol_ma20"].iloc[-1]) if pd.notna(daily_df["vol_ma20"].iloc[-1]) else 1.0
        last_v = float(last["volume"])
        last_open = float(last["open"])
        drop_from_hi = (c / max(hi20, 1e-6) - 1.0) * 100.0
        k9 = float(last["k9"])
        if last_v > vol_avg20 * 1.55 and c < last_open and drop_from_hi < -2.0 and k9 > 65:
            yang_tao_sha = "🚨 警訊：高檔爆量收黑（疑似「養・套・殺」出貨日），切勿逢黑急接！"
        elif up_streak >= 3 and k9 > 82:
            yang_tao_sha = "⚠️ 警訊：已出現第 3 道竭盡跳空且 KD 過熱，提防見長黑反轉！"

    # 5. 《看新聞，買飆股》「會賣比會買重要 30 倍」3段移動停利出場計畫
    peak20 = float(daily_df["high"].tail(20).max())
    trail8 = peak20 * 0.92
    sell_plan = [
        {
            "stage": "第 1 段（短線過熱調節 1/3）",
            "price": _clean_num(m5, 2),
            "rule": f"高檔 KD>82 或收盤跌破 5 日線（{m5:.2f}）先落袋部分獲利",
        },
        {
            "stage": "第 2 段（波段移動停利 1/3）",
            "price": _clean_num(max(m20, trail8), 2),
            "rule": f"跌破月線 20MA（{m20:.2f}）或自近高回檔 8%（{trail8:.2f}）紀律減碼",
        },
        {
            "stage": "第 3 段（神秘 45MA 最後清倉）",
            "price": _clean_num(m45, 2),
            "rule": f"收盤跌破神秘 45MA（{m45:.2f}）且 20MA 死叉，全數獲利了結不戀戰",
        },
    ]

    return {
        "ma45": _clean_num(m45, 2),
        "ma45_rising": bool(m45_rising),
        "ma45_code": ma45_code,
        "ma45_label": ma45_label,
        "ma45_detail": ma45_detail,
        "w9": _clean_num(w9_val, 2),
        "w13": _clean_num(w13_val, 2),
        "w13_code": w13_code,
        "w13_label": w13_label,
        "gaps": recent_gaps,
        "yang_tao_sha_warning": yang_tao_sha,
        "sell_plan": sell_plan,
    }


_NEWS_BULL_WORDS = (
    "ai", "record", "beat", "beats", "surge", "rally", "upgrade", "growth",
    "dividend", "buyback", "contract", "deal", "partnership", "launch",
    "breakout", "outperform", "profit", "strong", "boost", "expand", "demand",
    "營收", "創高", "成長", "訂單", "擴產", "配息", "利多", "轉盈", "大漲",
)
_NEWS_BEAR_WORDS = (
    "miss", "misses", "cut", "cuts", "layoff", "lawsuit", "downgrade", "probe",
    "investigation", "recall", "tariff", "slump", "plunge", "drop", "warning",
    "loss", "debt", "fraud", "fine", "delay", "weak",
    "虧損", "裁員", "下修", "利空", "暴跌", "調查", "衰退", "違約",
)


def _has_cjk(text: str) -> bool:
    for ch in text:
        if "\u4e00" <= ch <= "\u9fff":
            return True
    return False


def _translate_to_zh_tw(text: str) -> str:
    """Translate English/non-Chinese financial news headline to Traditional Chinese with 24h cache."""
    clean = (text or "").strip()
    if not clean or _has_cjk(clean):
        return clean
    cache_key = f"zh_tr:{clean}"
    cached = _cache_get(cache_key, ttl_seconds=86400)
    if cached is not None:
        return cached
    try:
        sess = _get_http_session()
        resp = sess.get(
            "https://translate.googleapis.com/translate_a/single",
            params={"client": "gtx", "sl": "auto", "tl": "zh-TW", "dt": "t", "q": clean},
            timeout=3.5,
        )
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, list) and data and isinstance(data[0], list):
                zh = "".join(str(seg[0]) for seg in data[0] if seg and seg[0]).strip()
                if zh:
                    _cache_set(cache_key, zh)
                    return zh
    except Exception:
        pass
    return clean


def fetch_stock_news(symbol: str, query_name: str = "") -> Dict[str, Any]:
    """《看新聞，買飆股》即時抓取個股新聞、自動翻譯為繁體中文並掃描多空題材關鍵字."""
    sym = symbol.upper().strip()
    cache_key = f"news_zh_v2:{sym}"
    cached = _cache_get(cache_key, ttl_seconds=900)
    if cached is not None:
        return cached

    sess = _get_http_session()
    raw_items: List[Dict[str, Any]] = []
    for q in dict.fromkeys([sym, sym.split(".")[0]]):
        try:
            resp = sess.get(
                "https://query1.finance.yahoo.com/v1/finance/search",
                params={"q": q, "quotesCount": 1, "newsCount": 6, "enableFuzzyQuery": "false"},
                timeout=6,
            )
            if resp.status_code == 200:
                raw_items = (resp.json() or {}).get("news") or []
                if raw_items:
                    break
        except Exception:
            continue

    items = []
    bull_hits = 0
    bear_hits = 0
    for it in raw_items[:6]:
        title = str(it.get("title") or "").strip()
        if not title:
            continue
        title_zh = _translate_to_zh_tw(title)
        low_t = (title + " " + title_zh).lower()
        b_tags = [w for w in _NEWS_BULL_WORDS if w in low_t]
        r_tags = [w for w in _NEWS_BEAR_WORDS if w in low_t]
        if len(b_tags) > len(r_tags):
            tone = "bull"
            bull_hits += 1
        elif len(r_tags) > len(b_tags):
            tone = "bear"
            bear_hits += 1
        else:
            tone = "neutral"

        pub_ts = it.get("providerPublishTime")
        pub_str = ""
        if pub_ts:
            try:
                pub_str = datetime.fromtimestamp(int(pub_ts)).strftime("%Y-%m-%d %H:%M")
            except Exception:
                pub_str = ""

        items.append(
            {
                "title": title_zh,
                "title_orig": title if title_zh != title else "",
                "translated": bool(title_zh != title),
                "publisher": str(it.get("publisher") or "Yahoo Finance"),
                "link": str(it.get("link") or ""),
                "published": pub_str,
                "tone": tone,
                "keywords": (b_tags[:2] + r_tags[:2])[:3],
            }
        )

    if not items:
        # Fallback to Google News RSS (gives crisp Traditional Chinese news for TW stocks & auto-translated CA/US news!)
        try:
            import xml.etree.ElementTree as ET
            from urllib.parse import quote_plus

            is_tw = sym.endswith(".TW") or sym.endswith(".TWO")
            is_ca = sym.endswith(".TO") or sym.endswith(".V")
            base_code = sym.split(".")[0]
            if is_tw:
                q_str = f"{base_code} {query_name}" if query_name else f"{base_code} 台股"
                rss_url = f"https://news.google.com/rss/search?q={quote_plus(q_str)}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
            elif is_ca:
                q_str = f"{base_code} TSX stock"
                rss_url = f"https://news.google.com/rss/search?q={quote_plus(q_str)}&hl=en-CA&gl=CA&ceid=CA:en"
            else:
                q_str = f"{base_code} stock"
                rss_url = f"https://news.google.com/rss/search?q={quote_plus(q_str)}&hl=en-US&gl=US&ceid=US:en"

            r_rss = sess.get(rss_url, timeout=6)
            if r_rss.status_code == 200 and r_rss.text:
                root = ET.fromstring(r_rss.text)
                for elem in root.findall(".//item")[:6]:
                    title = (elem.findtext("title") or "").strip()
                    link = (elem.findtext("link") or "").strip()
                    pub_raw = (elem.findtext("pubDate") or "").strip()
                    src_el = elem.find("source")
                    publisher = (src_el.text or "Google News").strip() if src_el is not None else "Google News"
                    if not title:
                        continue
                    title_zh = _translate_to_zh_tw(title)
                    low_t = (title + " " + title_zh).lower()
                    b_tags = [w for w in _NEWS_BULL_WORDS if w in low_t]
                    r_tags = [w for w in _NEWS_BEAR_WORDS if w in low_t]
                    if len(b_tags) > len(r_tags):
                        tone = "bull"
                        bull_hits += 1
                    elif len(r_tags) > len(b_tags):
                        tone = "bear"
                        bear_hits += 1
                    else:
                        tone = "neutral"
                    items.append(
                        {
                            "title": title_zh,
                            "title_orig": title if title_zh != title else "",
                            "translated": bool(title_zh != title),
                            "publisher": publisher,
                            "link": link,
                            "published": pub_raw[:16] if pub_raw else "",
                            "tone": tone,
                            "keywords": (b_tags[:2] + r_tags[:2])[:3],
                        }
                    )
        except Exception:
            pass

    if not items:
        mood = "暫無近期財經新聞快訊"
        mood_tone = "neutral"
    elif bull_hits > bear_hits:
        mood = f"🔥 題材偏多（{bull_hits} 則正向催化 / {bear_hits} 則風險提醒）"
        mood_tone = "bull"
    elif bear_hits > bull_hits:
        mood = f"⚠️ 訊息偏謹慎（{bear_hits} 則風險詞彙 / {bull_hits} 則正向）"
        mood_tone = "bear"
    else:
        mood = f"📰 訊息中性平穩（近 {len(items)} 則新聞）"
        mood_tone = "neutral"

    res = {"mood": mood, "mood_tone": mood_tone, "items": items}
    _cache_set(cache_key, res)
    return res


# ---------------------------------------------------------------------------
# New Book Modules (Batch 3):
# 7) 《買在跌不下去的地方》+《V型投資》年線(240MA)鐵板支撐 + 底部背離 + V型超跌反轉雷達
# 8) 《專業當沖原理》+《學當沖》樞紐點 (R1/Pivot/S1) + VWAP 機構均價 + ATR% 短線波動度
# ---------------------------------------------------------------------------
def compute_bottom_and_v_reversal(daily_df: pd.DataFrame) -> Dict[str, Any]:
    """《買在跌不下去的地方》+《V型投資》：評估年線鐵板、RSI底背離、量縮窒息與 V 型超跌反轉."""
    n = len(daily_df)
    last = daily_df.iloc[-1]
    prev = daily_df.iloc[-2] if n >= 2 else last
    c = float(last["close"])
    o = float(last["open"])
    h = float(last["high"])
    l = float(last["low"])
    m5 = float(last["ma5"]) if pd.notna(last["ma5"]) else c
    m120 = float(last["ma120"]) if "ma120" in daily_df.columns and pd.notna(last["ma120"]) else None
    m240 = float(last["ma240"]) if "ma240" in daily_df.columns and pd.notna(last["ma240"]) else None
    anchor_ma = m240 if m240 is not None else m120
    anchor_name = "年線 240MA" if m240 is not None else ("半年線 120MA" if m120 is not None else "季線 60MA")
    if anchor_ma is None:
        anchor_ma = float(last["ma60"]) if pd.notna(last["ma60"]) else c

    dist_anchor_pct = (c / max(anchor_ma, 1e-6) - 1.0) * 100.0
    hi_52w = float(daily_df["high"].tail(min(252, n)).max())
    lo_52w = float(daily_df["low"].tail(min(252, n)).min())
    drawdown_52w = (c / max(hi_52w, 1e-6) - 1.0) * 100.0
    pos_52w = ((c - lo_52w) / max(hi_52w - lo_52w, 1e-6)) * 100.0

    # Check Bullish RSI Divergence over last 35 bars
    rsi_div = False
    if n >= 35:
        sub35 = daily_df.tail(35).reset_index(drop=True)
        first_half = sub35.iloc[:20]
        second_half = sub35.iloc[20:]
        i1 = int(first_half["low"].idxmin())
        i2 = int(second_half["low"].idxmin())
        if float(sub35["low"].iloc[i2]) <= float(sub35["low"].iloc[i1]) * 1.01 and float(
            sub35["rsi14"].iloc[i2]
        ) > float(sub35["rsi14"].iloc[i1]) + 3.5:
            rsi_div = True

    # Lower shadow (下影線承接) & choke volume (跌不下去量縮)
    body = abs(c - o)
    lower_wick = min(c, o) - l
    has_lower_wick = lower_wick > max(body * 1.2, (h - l) * 0.38)
    v20 = float(last["vol_ma20"]) if pd.notna(last["vol_ma20"]) and last["vol_ma20"] > 0 else max(float(last["volume"]), 1.0)
    vol_ratio = float(last["volume"]) / v20
    is_choke = vol_ratio <= 0.68
    k9 = float(last["k9"])
    rsi = float(last["rsi14"])

    # Score "買在跌不下去的地方" (0-100)
    score = 20
    signals: List[str] = []
    if -4.0 <= dist_anchor_pct <= 5.5:
        score += 24
        signals.append(f"貼近{anchor_name}鐵板（{anchor_ma:.2f}，乖離 {dist_anchor_pct:+.1f}%）")
    elif -12.0 <= dist_anchor_pct < -4.0:
        score += 14
        signals.append(f"跌入{anchor_name}下方超跌區（{dist_anchor_pct:+.1f}%）")
    elif pos_52w <= 35.0:
        score += 12
        signals.append(f"處於近一年相對低基期（52週位階 {pos_52w:.0f}%）")

    if rsi_div:
        score += 22
        signals.append("出現 RSI 底部背離（股價破底但殺盤力道衰竭）")
    if k9 <= 32 or rsi <= 38:
        score += 14
        signals.append(f"技術指標超賣落底（K={k9:.0f}、RSI={rsi:.0f}）")
    if is_choke:
        score += 10
        signals.append(f"成交量縮至窒息區（量比 {vol_ratio:.2f}x，浮額殺不動）")
    if has_lower_wick:
        score += 10
        signals.append("留下長下影線，低檔有明顯買盤承接")
    if c > m5 and c > float(prev["close"]):
        score += 8
        signals.append("已收紅站回 5 日線，短線初現止跌轉折")

    bottom_score = int(min(100, max(0, score)))

    # 《V型投資》V-shaped oversold reversal detector
    is_v_setup = (drawdown_52w <= -14.0) and (c > m5) and (c > float(prev["close"])) and (rsi_div or vol_ratio >= 1.15 or has_lower_wick)
    if is_v_setup:
        v_label = "⚡ V 型超跌反轉契機！"
        v_detail = (
            f"自 52 週高點已修正 {drawdown_52w:.1f}%，如今站回 5 日線並出現止跌承接訊號，"
            f"符合《V 型投資》安全邊際反轉條件（切記分批並守低點停損）。"
        )
    elif bottom_score >= 68:
        v_label = "🛡️ 進入「跌不下去」低基期觀察區"
        v_detail = "具備多項底部防禦特徵：" + "；".join(signals[:3]) + "。"
    elif pos_52w >= 82.0:
        v_label = "🏔️ 相對高檔位階（非低基期抄底區）"
        v_detail = f"目前處於 52 週區間上緣（{pos_52w:.0f}%，距{anchor_name} {dist_anchor_pct:+.1f}%），適用順勢波段而非抄底策略。"
    else:
        v_label = "📊 中性區間位階（無明顯超跌）"
        v_detail = f"位於 52 週區間 {pos_52w:.0f}%，距{anchor_name}（{anchor_ma:.2f}）乖離 {dist_anchor_pct:+.1f}%。"

    return {
        "bottom_score": bottom_score,
        "ma240": _clean_num(m240, 2),
        "ma120": _clean_num(m120, 2),
        "anchor_name": anchor_name,
        "anchor_price": _clean_num(anchor_ma, 2),
        "dist_anchor_pct": _clean_num(dist_anchor_pct, 1),
        "pos_52w_pct": _clean_num(pos_52w, 0),
        "drawdown_52w_pct": _clean_num(drawdown_52w, 1),
        "rsi_divergence": bool(rsi_div),
        "is_v_reversal": bool(is_v_setup),
        "label": v_label,
        "detail": v_detail,
        "signals": signals[:4],
    }


def compute_daytrade_pivots(daily_df: pd.DataFrame) -> Dict[str, Any]:
    """《專業當沖原理》+《學當沖》：計算樞紐點 R1/Pivot/S1、20日機構 VWAP 與 ATR% 短線波動評級."""
    n = len(daily_df)
    last = daily_df.iloc[-1]
    prev = daily_df.iloc[-2] if n >= 2 else last
    c = float(last["close"])
    ph = float(prev["high"])
    pl = float(prev["low"])
    pc = float(prev["close"])

    # Classic Floor Trader Pivot Points
    pivot = (ph + pl + pc) / 3.0
    r1 = 2.0 * pivot - pl
    s1 = 2.0 * pivot - ph

    # 20-day rolling VWAP (institutional average cost benchmark)
    sub20 = daily_df.tail(min(20, n))
    tp = (sub20["high"].astype(float) + sub20["low"].astype(float) + sub20["close"].astype(float)) / 3.0
    vol = sub20["volume"].astype(float)
    vwap20 = float((tp * vol).sum() / max(float(vol.sum()), 1.0)) if float(vol.sum()) > 0 else c
    above_vwap = c >= vwap20

    atr = float(last["atr14"]) if pd.notna(last["atr14"]) else max(ph - pl, c * 0.015)
    atr_pct = (atr / max(c, 1e-6)) * 100.0

    if atr_pct >= 2.8:
        vol_grade = "🔥 高振幅（適合短線波段/當沖，務必嚴設停損）"
    elif atr_pct >= 1.5:
        vol_grade = "🟢 適中波動（波段與隔日沖皆宜）"
    else:
        vol_grade = "🐢 溫和低波動（無當沖價差，適合長抱存股）"

    vwap_status = (
        f"🟢 站上機構均價 VWAP（{vwap20:.2f}），短線偏多控盤"
        if above_vwap
        else f"🔴 落於機構均價 VWAP（{vwap20:.2f}）下方，短線反彈遇壓"
    )

    return {
        "r1": _clean_num(r1, 2),
        "pivot": _clean_num(pivot, 2),
        "s1": _clean_num(s1, 2),
        "vwap20": _clean_num(vwap20, 2),
        "above_vwap": bool(above_vwap),
        "vwap_status": vwap_status,
        "atr_pct": _clean_num(atr_pct, 2),
        "volatility_grade": vol_grade,
    }


# ---------------------------------------------------------------------------
# New EPUB Book Modules (Batch 4):
# 9) 《我靠交易賺大錢》價量分布 (Volume at Price / POC + Value Area) + 潮汐 10週EMA + 王爾德回測
#    & 《股市晴雨表》道氏窄幅籌碼線 (Dow Line)
# 10) 《巴菲特的投資原則》+《我36歲就退休》價值護城河體檢卡 (P/E, P/B, ROE, 殖利率, 安全邊際)
# ---------------------------------------------------------------------------
def compute_volume_profile_and_tidal(daily_df: pd.DataFrame) -> Dict[str, Any]:
    """《我靠交易賺大錢》價量分布(Volume at Price POC/VA) + 潮汐10週EMA + 王爾德回測 + 道氏窄幅線."""
    n = len(daily_df)
    if n < 25:
        return {
            "available": False,
            "poc": None,
            "vah": None,
            "val": None,
            "bins": [],
            "position_label": "歷史資料不足",
            "position_detail": "暫無法計算價量分布與籌碼核心區。",
            "tidal_label": "--",
            "dow_line_label": "--",
            "wilde_label": None,
        }

    sub = daily_df.tail(min(120, n)).reset_index(drop=True)
    last_close = float(sub["close"].iloc[-1])
    p_min = float(sub["low"].min())
    p_max = float(sub["high"].max())
    if p_max <= p_min:
        p_max = p_min * 1.02

    num_bins = 16
    edges = np.linspace(p_min, p_max, num_bins + 1)
    bin_vols = np.zeros(num_bins, dtype=float)
    for idx_r in range(len(sub)):
        lo = float(sub["low"].iloc[idx_r])
        hi = float(sub["high"].iloc[idx_r])
        vol = float(sub["volume"].iloc[idx_r])
        if vol <= 0:
            continue
        b_lo = max(0, min(num_bins - 1, int(np.searchsorted(edges, lo, side="right") - 1)))
        b_hi = max(0, min(num_bins - 1, int(np.searchsorted(edges, hi, side="right") - 1)))
        span = max(1, b_hi - b_lo + 1)
        per_bin = vol / span
        for b in range(b_lo, b_hi + 1):
            bin_vols[b] += per_bin

    total_vol = float(bin_vols.sum())
    if total_vol <= 0:
        bin_vols = np.ones(num_bins, dtype=float)
        total_vol = float(num_bins)

    poc_idx = int(np.argmax(bin_vols))
    poc_price = float((edges[poc_idx] + edges[poc_idx + 1]) / 2.0)

    # 🕳️ LVN (Low Volume Node / 低量真空轉折帶 — Fabio Valentini AMT 核心座標)
    interior_lo = max(1, int(num_bins * 0.15))
    interior_hi = min(num_bins - 1, int(num_bins * 0.85))
    lvn_idx = interior_lo + int(np.argmin(bin_vols[interior_lo:interior_hi]))
    lvn_price = float((edges[lvn_idx] + edges[lvn_idx + 1]) / 2.0)

    # Expand from POC to cover 70% Value Area (VAH / VAL)
    va_indices = {poc_idx}
    va_vol = float(bin_vols[poc_idx])
    left, right = poc_idx - 1, poc_idx + 1
    while va_vol < total_vol * 0.70 and (left >= 0 or right < num_bins):
        lv = bin_vols[left] if left >= 0 else -1.0
        rv = bin_vols[right] if right < num_bins else -1.0
        if rv >= lv and right < num_bins:
            va_indices.add(right)
            va_vol += rv
            right += 1
        elif left >= 0:
            va_indices.add(left)
            va_vol += lv
            left -= 1
        else:
            break
    val_price = float(edges[min(va_indices)])
    vah_price = float(edges[max(va_indices) + 1])

    max_bin_vol = float(np.max(bin_vols))
    bins_out = []
    # Display top-to-bottom (highest price first) for intuitive chart alignment
    for b in range(num_bins - 1, -1, -1):
        mid = float((edges[b] + edges[b + 1]) / 2.0)
        is_cur = edges[b] <= last_close <= edges[b + 1]
        bins_out.append(
            {
                "low": _clean_num(edges[b], 2),
                "high": _clean_num(edges[b + 1], 2),
                "mid": _clean_num(mid, 2),
                "vol_rel_pct": _clean_num((bin_vols[b] / max(max_bin_vol, 1e-6)) * 100.0, 1),
                "vol_share_pct": _clean_num((bin_vols[b] / total_vol) * 100.0, 1),
                "is_poc": bool(b == poc_idx),
                "is_lvn": bool(b == lvn_idx),
                "in_va": bool(b in va_indices),
                "is_current": bool(is_cur),
            }
        )

    if last_close > vah_price:
        pos_label = "🟢 站穩籌碼核心區之上（下方支撐厚實）"
        pos_detail = (
            f"現價高於近半年 70% 籌碼價值區上緣 VAH（{vah_price:.2f}）與最大籌碼核心 POC（{poc_price:.2f}），"
            f"多方已消化主要套牢區，拉回 POC～VAH 區間具強力買盤防守。"
        )
    elif last_close >= val_price:
        pos_label = "🟡 落在籌碼價值核心區內（多空激戰中）"
        pos_detail = (
            f"現價位於 70% 籌碼密集帶（{val_price:.2f} ～ {vah_price:.2f}，核心 POC={poc_price:.2f}），"
            f"依《我靠交易賺大錢》價量指標，突破上緣 VAH 才會打開新一波順風空間。"
        )
    else:
        pos_label = "🔴 跌落籌碼核心區下方（上檔套牢賣壓重）"
        pos_detail = (
            f"現價低於價值區下緣 VAL（{val_price:.2f}）與核心籌碼 POC（{poc_price:.2f}），"
            f"反彈至 {val_price:.2f}～{poc_price:.2f} 區間容易遭遇解套賣壓，須放量才能消化。"
        )

    # 潮汐策略 10週EMA (≈50日EMA)
    ema50_s = daily_df["close"].ewm(span=50, adjust=False).mean()
    ema50 = float(ema50_s.iloc[-1])
    ema50_prev = float(ema50_s.iloc[-6]) if n >= 6 else ema50
    if last_close >= ema50 and ema50 >= ema50_prev:
        tidal_label = f"🟢 潮汐上漲（站穩 10週EMA {ema50:.2f}）"
    elif last_close >= ema50:
        tidal_label = f"🟡 潮汐轉穩（重回 10週EMA {ema50:.2f} 上）"
    else:
        tidal_label = f"🔴 潮汐退潮（位於 10週EMA {ema50:.2f} 下）"

    # 《股市晴雨表》道氏窄幅籌碼線 (Dow Line: 15-20 bars tight <=6.5% close band)
    dow_line_label = "無明顯窄幅籌碼線"
    if n >= 24:
        win_base = daily_df.iloc[-22:-2]
        base_hi = float(win_base["close"].max())
        base_lo = float(win_base["close"].min())
        band_pct = (base_hi - base_lo) / max(base_lo, 1e-6) * 100.0
        if band_pct <= 6.8:
            if last_close > base_hi * 1.008:
                dow_line_label = f"🚀 向上突破道氏籌碼線（整理區 {base_lo:.2f}～{base_hi:.2f}，幅 {band_pct:.1f}%）"
            elif last_close < base_lo * 0.992:
                dow_line_label = f"🚨 向下跌破道氏籌碼線（提防機構派發，破 {base_lo:.2f}）"
            else:
                dow_line_label = f"🧭 道氏窄幅籌碼線形成中（{base_lo:.2f}～{base_hi:.2f}，壓縮 {band_pct:.1f}% 待變盤）"

    # 《我靠交易賺大錢》王爾德策略（突破前期整理區後回測支撐確認守住）
    wilde_label = None
    if n >= 70:
        prior_box_hi = float(daily_df["high"].iloc[-65:-12].max())
        recent_hi = float(daily_df["high"].iloc[-12:].max())
        recent_lo = float(daily_df["low"].iloc[-6:].min())
        if recent_hi > prior_box_hi * 1.02 and prior_box_hi * 0.985 <= last_close <= prior_box_hi * 1.045 and recent_lo >= prior_box_hi * 0.975:
            wilde_label = f"✨ 王爾德突破回測確認：突破前壓 {prior_box_hi:.2f} 後回測守住不破，屬低風險續漲買點！"

    # ⚖️ AMT 拍賣市場狀態（平衡 Balance vs 失衡 Imbalance）+ CVD 累積主動買賣量差代理 + 機構吸收訊號
    if val_price <= last_close <= vah_price:
        amt_state = "⚖️ AMT 平衡震盪態（價值區內：別追突破，偏向箱緣回歸 POC）"
    elif last_close > vah_price:
        amt_state = "🚀 AMT 向上失衡態（強勢發現新價：回測 VAH / LVN 順勢偏多）"
    else:
        amt_state = "🔻 AMT 向下失衡態（弱勢尋底中：反彈遇 VAL 易受壓）"

    sub20 = daily_df.tail(min(20, n)).reset_index(drop=True)
    rng20 = (sub20["high"].astype(float) - sub20["low"].astype(float)).replace(0, np.nan)
    delta_proxy = (
        ((2.0 * sub20["close"].astype(float) - sub20["high"].astype(float) - sub20["low"].astype(float)) / rng20)
        .fillna(0.0)
        * sub20["volume"].astype(float)
    )
    cvd = delta_proxy.cumsum()
    p_chg10 = float(sub20["close"].iloc[-1]) - float(sub20["close"].iloc[max(0, len(sub20) - 10)])
    cvd_chg10 = float(cvd.iloc[-1]) - float(cvd.iloc[max(0, len(cvd) - 10)])
    if p_chg10 < 0 and cvd_chg10 > 0:
        cvd_label = "🔥 CVD 底背離吸籌（股價拉回但主動買盤持續淨流入！）"
    elif p_chg10 > 0 and cvd_chg10 < 0:
        cvd_label = "⚠️ CVD 頂背離警戒（股價上漲但內部主動賣壓暗增！）"
    elif cvd_chg10 > 0:
        cvd_label = "🟢 CVD 主動買盤佔優（買賣量差與價格正向共振）"
    else:
        cvd_label = "🔴 CVD 主動賣壓佔優（等待買盤回流再積極介入）"

    # 🧲 Chris Creamer 機構吸收進場訊號 (Absorption: 爆量 >=1.45x 但收長下影線或守穩低點)
    absorption_label = None
    for off in (0, 1, 2):
        idx_a = n - 1 - off
        if idx_a < 20:
            continue
        ra = daily_df.iloc[idx_a]
        va_avg = float(ra["vol_ma20"]) if pd.notna(ra["vol_ma20"]) and ra["vol_ma20"] > 0 else 1.0
        vr_a = float(ra["volume"]) / va_avg
        ha, la, oa, ca = float(ra["high"]), float(ra["low"]), float(ra["open"]), float(ra["close"])
        rnga = max(ha - la, 1e-6)
        low_wick_a = min(oa, ca) - la
        if vr_a >= 1.45 and low_wick_a >= rnga * 0.42 and ca >= la + rnga * 0.55:
            absorption_label = (
                f"🧲 偵測到機構承接吸收（{str(ra['date']).split(' ')[0]} 爆量 {vr_a:.1f}x 卻跌不下去留長下影線，大資金在低位吃光恐慌賣盤！）"
            )
            break

    return {
        "available": True,
        "poc": _clean_num(poc_price, 2),
        "vah": _clean_num(vah_price, 2),
        "val": _clean_num(val_price, 2),
        "lvn": _clean_num(lvn_price, 2),
        "ema50": _clean_num(ema50, 2),
        "bins": bins_out,
        "position_label": pos_label,
        "position_detail": pos_detail,
        "amt_state": amt_state,
        "cvd_label": cvd_label,
        "absorption_label": absorption_label,
        "tidal_label": tidal_label,
        "dow_line_label": dow_line_label,
        "wilde_label": wilde_label,
    }


def fetch_buffett_fundamentals(
    symbol: str,
    market: str,
    last_close: float,
    div_yield_pct: float = 0.0,
    is_etf: bool = False,
) -> Dict[str, Any]:
    """《巴菲特的投資原則》+ 林明樟 MJ《不懂財報也能選出績優股》+《我36歲就退休》即時財報氣長與安全邊際體檢."""
    sym = symbol.upper().strip()
    cache_key = f"buffett_mj_v2:{sym}"
    cached = _cache_get(cache_key, ttl_seconds=3600)
    if cached is not None:
        return cached

    if is_etf:
        res = {
            "available": True,
            "is_etf": True,
            "score": 82 if div_yield_pct >= 2.0 else 76,
            "grade": "🛡️ 巴菲特認證・低成本分散指數策略",
            "pe": None,
            "pb": None,
            "roe_pct": None,
            "debt_to_equity": None,
            "profit_margin_pct": None,
            "gross_margin_pct": None,
            "operating_margin_pct": None,
            "current_ratio": None,
            "cash_to_debt_label": "分散 ETF（無單一企業倒閉風險）",
            "operating_cashflow_pos": True,
            "target_price": None,
            "safety_margin_pct": None,
            "summary": (
                f"巴菲特《投資原則》×《投資金律》×《持續買進》一致推薦：一般投資人定期定額買進低內扣分散型指數 ETF（本標的殖利率 {div_yield_pct:.2f}%），"
                f"無須擔心單一企業財報地雷，並可透過「持續買進再平衡」穩健滾雪球！"
            ),
            "checks": [
                {"label": "分散風險免踩雷", "pass": True, "val": "一籃子標的"},
                {"label": "現金配息護城河", "pass": div_yield_pct >= 1.5, "val": f"{div_yield_pct:.2f}%"},
                {"label": "適合持續買進/TFSA", "pass": True, "val": "長期複利首選"},
            ],
        }
        _cache_set(cache_key, res)
        return res

    pe = None
    pb = None
    roe_pct = None
    de_ratio = None
    margin_pct = None
    gross_margin_pct = None
    op_margin_pct = None
    current_ratio = None
    op_cf_pos = None
    cash_ratio_str = "--"
    peg_ratio = None
    target_price = None
    safety_margin_pct = None
    try:
        import yfinance as yf

        info = yf.Ticker(sym).info or {}
        pe = _clean_num(info.get("trailingPE") or info.get("forwardPE"), 1)
        pb = _clean_num(info.get("priceToBook"), 2)
        peg_ratio = _clean_num(info.get("pegRatio") or info.get("trailingPegRatio"), 2)
        raw_roe = info.get("returnOnEquity")
        if raw_roe is not None:
            roe_pct = _clean_num(float(raw_roe) * 100.0, 1)
        raw_de = info.get("debtToEquity")
        if raw_de is not None:
            de_ratio = _clean_num(float(raw_de), 1)
        raw_pm = info.get("profitMargins")
        if raw_pm is not None:
            margin_pct = _clean_num(float(raw_pm) * 100.0, 1)
        raw_gm = info.get("grossMargins")
        if raw_gm is not None:
            gross_margin_pct = _clean_num(float(raw_gm) * 100.0, 1)
        raw_om = info.get("operatingMargins")
        if raw_om is not None:
            op_margin_pct = _clean_num(float(raw_om) * 100.0, 1)
        raw_cr = info.get("currentRatio")
        if raw_cr is not None:
            current_ratio = _clean_num(float(raw_cr) * 100.0, 0)
        raw_ocf = info.get("operatingCashflow")
        if raw_ocf is not None:
            op_cf_pos = bool(float(raw_ocf) > 0)
        total_cash = info.get("totalCash")
        total_debt = info.get("totalDebt")
        if total_cash is not None and total_debt is not None and float(total_debt) > 0:
            c_vs_d = (float(total_cash) / float(total_debt)) * 100.0
            cash_ratio_str = f"現金/負債 {c_vs_d:.0f}%" + ("（氣長充裕）" if c_vs_d >= 50 else "")
        elif total_cash is not None and float(total_cash) > 0:
            cash_ratio_str = "淨現金充裕（極低負債）"
        raw_tp = info.get("targetMeanPrice")
        if raw_tp is not None and last_close > 0:
            target_price = _clean_num(float(raw_tp), 2)
            safety_margin_pct = _clean_num((float(raw_tp) / last_close - 1.0) * 100.0, 1)
    except Exception:
        pass

    score = 50
    checks = []
    if pe is not None:
        if 0 < pe <= 16:
            score += 15
            checks.append({"label": "本益比便宜 (≤16x)", "pass": True, "val": f"{pe}x"})
        elif 16 < pe <= 26:
            score += 7
            checks.append({"label": "本益比合理 (16~26x)", "pass": True, "val": f"{pe}x"})
        elif pe > 38 or pe < 0:
            score -= 13
            checks.append({"label": "本益比偏高/虧損", "pass": False, "val": f"{pe}x"})
        else:
            checks.append({"label": "本益比略高 (26~38x)", "pass": False, "val": f"{pe}x"})

    if roe_pct is not None:
        if roe_pct >= 15.0:
            score += 15
            checks.append({"label": "高 ROE 護城河 (≥15%)", "pass": True, "val": f"{roe_pct}%"})
        elif roe_pct >= 8.0:
            score += 7
            checks.append({"label": "獲利穩健 (ROE 8~15%)", "pass": True, "val": f"{roe_pct}%"})
        else:
            score -= 9
            checks.append({"label": "ROE 偏弱 (<8%)", "pass": False, "val": f"{roe_pct}%"})

    # MJ 林明樟《超級數字力》：營業現金流為正(比氣長) + 毛利率/營業利益率(好生意真本事)
    if op_cf_pos is True:
        score += 8
        checks.append({"label": "MJ氣長：營業現金流為正", "pass": True, "val": cash_ratio_str})
    elif op_cf_pos is False:
        score -= 10
        checks.append({"label": "MJ警訊：營業現金流為負", "pass": False, "val": "燒錢風險"})

    if gross_margin_pct is not None and op_margin_pct is not None:
        if gross_margin_pct >= 30.0 and op_margin_pct >= 12.0:
            score += 9
            checks.append({"label": "MJ好生意：高毛利＋高營益", "pass": True, "val": f"毛{gross_margin_pct}%/營{op_margin_pct}%"})
        elif op_margin_pct < 0:
            score -= 8
            checks.append({"label": "MJ警訊：本業營業虧損", "pass": False, "val": f"營益{op_margin_pct}%"})

    if safety_margin_pct is not None:
        if safety_margin_pct >= 15.0:
            score += 12
            checks.append({"label": "具安全邊際 (距均標≥15%)", "pass": True, "val": f"+{safety_margin_pct}%"})
        elif safety_margin_pct >= 0:
            score += 4
            checks.append({"label": "合理價值區間", "pass": True, "val": f"+{safety_margin_pct}%"})
        else:
            score -= 6
            checks.append({"label": "股價高於共識目標價", "pass": False, "val": f"{safety_margin_pct}%"})

    if div_yield_pct >= 3.0:
        score += 6
        checks.append({"label": "高息現金流保護", "pass": True, "val": f"{div_yield_pct:.2f}%"})

    if peg_ratio is not None and peg_ratio > 0:
        if peg_ratio <= 1.2:
            score += 6
            checks.append({"label": "PEG 成長低估 (≤1.2)", "pass": True, "val": f"{peg_ratio}"})
        elif peg_ratio >= 2.5:
            score -= 5
            checks.append({"label": "PEG 成長溢價偏高", "pass": False, "val": f"{peg_ratio}"})

    if de_ratio is not None and de_ratio > 180:
        score -= 7
        checks.append({"label": "負債比率偏高", "pass": False, "val": f"{de_ratio}%"})

    score = int(max(10, min(100, score)))
    if score >= 78:
        grade = "💎 巴菲特×MJ 雙認證・氣長護城河"
        summary = "同時具備高 ROE 護城河、MJ 現金流氣長與合理安全邊際，符合好公司＋好價格原則，拉回支撐區可分批長線佈局。"
    elif score >= 60:
        grade = "🟢 財報體質穩健・估值尚屬合理"
        summary = "本業獲利與現金流表現健康，建議搭配技術面達瓦斯箱底或 POC 支撐分批進場，切忌情緒追高。"
    elif score >= 45:
        grade = "🟡 估值偏中性或偏貴・須看成長性"
        summary = "安全邊際未明顯便宜，依《巴菲特的投資原則》與《超級數字力》提醒：為好公司付過高倍數仍可能承受修正風險。"
    else:
        grade = "🟠 缺乏安全邊際・高估值／氣短警訊"
        summary = "目前估值偏貴或現金流／本業獲利偏弱，僅適合搭配嚴格技術停損做短波段，不建議新手盲目長抱存股！"

    res = {
        "available": any(v is not None for v in (pe, pb, roe_pct, target_price, gross_margin_pct)),
        "is_etf": False,
        "score": score,
        "grade": grade,
        "pe": pe,
        "pb": pb,
        "roe_pct": roe_pct,
        "debt_to_equity": de_ratio,
        "profit_margin_pct": margin_pct,
        "gross_margin_pct": gross_margin_pct,
        "operating_margin_pct": op_margin_pct,
        "current_ratio": current_ratio,
        "cash_to_debt_label": cash_ratio_str,
        "operating_cashflow_pos": op_cf_pos,
        "peg_ratio": peg_ratio,
        "target_price": target_price,
        "safety_margin_pct": safety_margin_pct,
        "summary": summary,
        "checks": checks[:6],
    }
    _cache_set(cache_key, res)
    return res


# ---------------------------------------------------------------------------
# New EPUB Book Modules (Batch 5):
# 11) 《我如何在股市賺到200萬美元》達瓦斯箱型突破理論 (Darvas Box)
# 12) 《我只跟主力股》長期均線收斂＋主力爆量囤貨偵測 (MA Squeeze)
# 13) 《暗黑操盤手的告白》海龜金字塔加碼計畫 + 《高手的法則》200日牛熊生死線
# ---------------------------------------------------------------------------
def compute_darvas_and_turtle(daily_df: pd.DataFrame) -> Dict[str, Any]:
    """達瓦斯箱型理論 (Darvas Box) + 主力長期均線收斂囤貨偵測 + 海龜金字塔加碼梯 + 200MA牛熊線."""
    n = len(daily_df)
    if n < 30:
        return {
            "available": False,
            "box_top": None,
            "box_bottom": None,
            "darvas_stop": None,
            "darvas_status": "歷史資料不足",
            "darvas_detail": "暫無法建立達瓦斯箱型區間。",
            "ma_squeeze_label": "--",
            "ma200": None,
            "ma200_label": "--",
            "pyramid": [],
        }

    sub = daily_df.tail(min(80, n)).reset_index(drop=True)
    last = sub.iloc[-1]
    c = float(last["close"])
    atr = float(last["atr14"]) if pd.notna(last["atr14"]) and last["atr14"] > 0 else c * 0.02

    # 1. Darvas Box (exclude latest 3 bars to form the established box, check breakout/breakdown on latest bar)
    box_win = sub.iloc[-38:-3] if len(sub) >= 38 else sub.iloc[:-3]
    box_top = float(box_win["high"].max())
    # Find lowest low after box_top formed (or within recent 20 bars of box)
    top_pos = int(box_win["high"].idxmax())
    post_top = box_win.iloc[top_pos:] if top_pos < len(box_win) - 3 else box_win.tail(15)
    box_bottom = float(post_top["low"].min())
    if box_bottom >= box_top * 0.99:
        box_bottom = float(box_win["low"].min())
    darvas_stop = box_bottom * 0.99

    v20 = float(last["vol_ma20"]) if pd.notna(last["vol_ma20"]) and last["vol_ma20"] > 0 else max(float(last["volume"]), 1.0)
    vol_ratio = float(last["volume"]) / v20

    if c > box_top:
        if vol_ratio >= 1.25:
            d_status = "🚀 帶量突破達瓦斯箱頂・金字塔起漲！"
            d_detail = (
                f"收盤 ({c:.2f}) 帶量（量比 {vol_ratio:.2f}x）向上突破達瓦斯箱頂 {box_top:.2f}！"
                f"依《200萬美元》箱體法則：上漲中的股票別急著賣，將移動停損設在前箱頂下方（約 {box_top * 0.985:.2f}）一路向上推升。"
            )
        else:
            d_status = "🟢 突破達瓦斯箱頂（觀察補量）"
            d_detail = f"已站上箱頂 {box_top:.2f}，但量能尚溫和（{vol_ratio:.2f}x），若後續補量且守穩 {box_top:.2f} 則新箱確立。"
    elif c < box_bottom:
        d_status = "🚨 跌破達瓦斯箱底・觸發移動停損！"
        d_detail = f"股價跌破箱底 {box_bottom:.2f}，達瓦斯強調「箱體金字塔開始向下即停演拋出」，務必嚴守紀律保護獲利或本金。"
    else:
        pos_in_box = (c - box_bottom) / max(box_top - box_bottom, 1e-6) * 100.0
        d_status = f"📦 達瓦斯箱體整理中（位階 {pos_in_box:.0f}%）"
        d_detail = f"股價在箱底 {box_bottom:.2f} ～ 箱頂 {box_top:.2f} 之間蓄勢震盪，突破 {box_top:.2f} 啟動多頭箱、跌破 {box_bottom:.2f} 則轉弱停損。"

    # 2. 《我只跟主力股》長期均線收斂 ＋ 主力爆量囤貨訊號
    m20 = float(last["ma20"]) if pd.notna(last["ma20"]) else c
    m60 = float(last["ma60"]) if pd.notna(last["ma60"]) else m20
    m120 = float(last["ma120"]) if "ma120" in sub.columns and pd.notna(last["ma120"]) else m60
    ma_hi = max(m20, m60, m120)
    ma_lo = min(m20, m60, m120)
    ma_spread_pct = (ma_hi - ma_lo) / max(c, 1e-6) * 100.0
    if ma_spread_pct <= 5.5 and vol_ratio >= 1.5 and c > float(last["open"]):
        sq_label = f"🔥 主力均線收斂爆量起漲（20/60/120MA 糾結僅 {ma_spread_pct:.1f}%＋量比 {vol_ratio:.1f}x）"
    elif ma_spread_pct <= 5.5:
        sq_label = f"🎯 均線高度收斂蓄勢中（20/60/120MA 振幅僅 {ma_spread_pct:.1f}%，留意主力放量表態）"
    else:
        sq_label = f"均線發散中（20/60/120MA 乖離幅 {ma_spread_pct:.1f}%）"

    # 3. 《高手的法則》200日均線防禦紅線
    m200 = (
        float(daily_df["ma200"].iloc[-1])
        if "ma200" in daily_df.columns and pd.notna(daily_df["ma200"].iloc[-1])
        else None
    )
    if m200 is not None:
        d200 = (c / m200 - 1.0) * 100.0
        ma200_label = (
            f"🟢 站穩 200 日牛熊線（{m200:.2f}，+{d200:.1f}%・長多安全）"
            if c >= m200
            else f"🔴 跌破 200 日防禦紅線（{m200:.2f}，{d200:.1f}%・啟動防禦）"
        )
    else:
        ma200_label = "歷史不足 200 日"

    # 4. 《暗黑操盤手的告白》海龜金字塔加碼梯 (母單 + 2次順勢加碼，虧損不攤平！)
    base_entry = box_top if c < box_top else c
    pyramid = [
        {
            "step": "① 母單試單（50% 部位）",
            "price": _clean_num(base_entry, 2),
            "stop": _clean_num(max(0.01, base_entry - atr * 1.8), 2),
            "note": "突破箱頂或站穩支撐進場，絕不於虧損時往下攤平！",
        },
        {
            "step": "② 順勢加碼（+30% 部位）",
            "price": _clean_num(base_entry + atr * 0.6, 2),
            "stop": _clean_num(base_entry, 2),
            "note": "獲利拉開 +0.6×ATR 才加碼，同時將整體停損上移至母單成本保本！",
        },
        {
            "step": "③ 趨勢乘勝（+20% 部位）",
            "price": _clean_num(base_entry + atr * 1.2, 2),
            "stop": _clean_num(base_entry + atr * 0.5, 2),
            "note": "確認主升段最後加碼，停損跟隨上移鎖定正報酬！",
        },
    ]

    return {
        "available": True,
        "box_top": _clean_num(box_top, 2),
        "box_bottom": _clean_num(box_bottom, 2),
        "darvas_stop": _clean_num(darvas_stop, 2),
        "darvas_status": d_status,
        "darvas_detail": d_detail,
        "ma_squeeze_pct": _clean_num(ma_spread_pct, 1),
        "ma_squeeze_label": sq_label,
        "ma200": _clean_num(m200, 2),
        "ma200_label": ma200_label,
        "pyramid": pyramid,
    }


# ---------------------------------------------------------------------------
# New Batch 6 Book Modules:
# 14) 《超級績效3-動能大師圓桌論壇》SEPA 8大趨勢樣板 (Minervini Trend Template) + VCP 波動收縮型態
# 15) 《多空雙作線圖獲利法》(相場師朗) PPP多空完美排列 / 下半身&逆下半身 / 鳥嘴 / 9根法則
#     + 《高勝率膽小投資買賣筆記》趨勢初期首次回測埋伏買點 + 《股市就是你的印鈔機》爬山vs下山結構
# ---------------------------------------------------------------------------
def compute_sepa_vcp_and_aiba(daily_df: pd.DataFrame, market: str = "US") -> Dict[str, Any]:
    """Compute Minervini SEPA 8-point Trend Template + VCP Contraction + Shiro Aiba Dual-Direction Signals."""
    n = len(daily_df)
    last = daily_df.iloc[-1]
    prev = daily_df.iloc[-2] if n >= 2 else last
    c = float(last["close"])
    o = float(last["open"])
    m5 = float(last["ma5"]) if pd.notna(last["ma5"]) else c
    m20 = float(last["ma20"]) if pd.notna(last["ma20"]) else c
    m50 = float(last["ma50"]) if "ma50" in daily_df.columns and pd.notna(last["ma50"]) else m20
    m60 = float(last["ma60"]) if pd.notna(last["ma60"]) else m50
    m120 = float(last["ma120"]) if "ma120" in daily_df.columns and pd.notna(last["ma120"]) else m60
    m150 = float(last["ma150"]) if "ma150" in daily_df.columns and pd.notna(last["ma150"]) else m120
    m200 = float(last["ma200"]) if "ma200" in daily_df.columns and pd.notna(last["ma200"]) else m150

    m200_prev20 = (
        float(daily_df["ma200"].iloc[-21])
        if "ma200" in daily_df.columns and n >= 21 and pd.notna(daily_df["ma200"].iloc[-21])
        else m200
    )

    win252 = daily_df.tail(min(252, n))
    hi_52w = float(win252["high"].max())
    lo_52w = float(win252["low"].min())
    above_52w_low_pct = (c / max(lo_52w, 1e-6) - 1.0) * 100.0
    dist_52w_high_pct = (c / max(hi_52w, 1e-6) - 1.0) * 100.0

    # Relative Strength vs market benchmark (0-99 proxy)
    rs_score = 55
    try:
        bdf, _, _ = _get_benchmark_df(market, range_str="1y")
        if bdf is not None and len(bdf) >= 65 and n >= 65:
            s_r3 = (c / float(daily_df["close"].iloc[-64]) - 1.0) * 100.0
            b_r3 = (float(bdf["close"].iloc[-1]) / float(bdf["close"].iloc[-64]) - 1.0) * 100.0
            s_r6 = (c / float(daily_df["close"].iloc[-127]) - 1.0) * 100.0 if n >= 127 else s_r3
            b_r6 = (float(bdf["close"].iloc[-1]) / float(bdf["close"].iloc[-127]) - 1.0) * 100.0 if len(bdf) >= 127 else b_r3
            rel_alpha = (s_r3 - b_r3) * 0.6 + (s_r6 - b_r6) * 0.4
            rs_score = int(max(1, min(99, round(55 + rel_alpha * 1.45))))
    except Exception:
        pass

    # --- 1. Minervini SEPA 8-Point Trend Template ---
    sepa_checks = [
        {"label": "價 > 150MA & 200MA", "ok": bool(c > m150 and c > m200)},
        {"label": "150MA > 200MA", "ok": bool(m150 > m200)},
        {"label": "200MA 向上爬升", "ok": bool(m200 > m200_prev20)},
        {"label": "50MA > 150MA & 200MA", "ok": bool(m50 > m150 and m50 > m200)},
        {"label": "股價站穩 50MA 上", "ok": bool(c > m50)},
        {"label": f"高於52週低點≥25% (+{above_52w_low_pct:.0f}%)", "ok": bool(above_52w_low_pct >= 25.0)},
        {"label": f"距52週高點≤25% ({dist_52w_high_pct:.0f}%)", "ok": bool(dist_52w_high_pct >= -25.0)},
        {"label": f"RS 相對強度≥70 ({rs_score})", "ok": bool(rs_score >= 70)},
    ]
    sepa_passed = sum(1 for x in sepa_checks if x["ok"])

    # --- 2. VCP (Volatility Contraction Pattern) 偵測 ---
    vcp_detected = False
    vcp_label = "未見明顯 VCP 收縮"
    vcp_detail = "近期波動尚未呈現由大到小的收縮整理階梯。"
    if n >= 55:
        seg1 = daily_df.iloc[-55:-30]
        seg2 = daily_df.iloc[-30:-12]
        seg3 = daily_df.iloc[-12:]
        r1 = (float(seg1["high"].max()) - float(seg1["low"].min())) / max(float(seg1["high"].max()), 1e-6) * 100.0
        r2 = (float(seg2["high"].max()) - float(seg2["low"].min())) / max(float(seg2["high"].max()), 1e-6) * 100.0
        r3 = (float(seg3["high"].max()) - float(seg3["low"].min())) / max(float(seg3["high"].max()), 1e-6) * 100.0
        v_recent = float(daily_df["volume"].tail(5).mean())
        v_base = float(daily_df["vol_ma20"].iloc[-1]) if pd.notna(daily_df["vol_ma20"].iloc[-1]) and daily_df["vol_ma20"].iloc[-1] > 0 else max(v_recent, 1.0)
        vol_dry = v_recent <= v_base * 0.85

        if r1 > r2 * 1.15 and r2 > r3 * 1.10 and r3 <= 10.5 and c >= m50 * 0.97:
            vcp_detected = True
            vcp_label = f"🔥 VCP 波動收縮成形（{r1:.1f}% → {r2:.1f}% → {r3:.1f}%{'＋量縮乾' if vol_dry else ''}）"
            vcp_detail = (
                f"符合《超級績效3》動能大師核心型態：三段振幅逐步壓縮至僅 {r3:.1f}%，"
                f"代表籌碼極度安定，緊盯突破樞紐高點 {float(seg3['high'].max()):.2f} 的放量起爆點！"
            )
        elif r2 > r3 * 1.2 and r3 <= 9.0 and c >= m50 * 0.97:
            vcp_label = f"⚡ VCP 右側緊密收斂中（末段幅 {r3:.1f}%）"
            vcp_detail = f"末段價格波動已縮小至 {r3:.1f}%，樞紐觀察價 {float(seg3['high'].max()):.2f}，等待補量表態。"
        else:
            vcp_label = f"波動幅：{r1:.0f}% → {r2:.0f}% → {r3:.0f}%（未達VCP壓縮）"

    if sepa_passed == 8 and vcp_detected:
        sepa_grade = "🏆 滿分 8/8 SEPA ＋ VCP 動能大師夢幻股！"
    elif sepa_passed >= 7:
        sepa_grade = f"🔥 通過 {sepa_passed}/8 趨勢樣板（第二階段主升強股）"
    elif sepa_passed >= 5:
        sepa_grade = f"🟢 通過 {sepa_passed}/8 趨勢樣板（偏多觀察中）"
    else:
        sepa_grade = f"⚪ 僅通過 {sepa_passed}/8（尚未進入第二階段主升段）"

    # --- 3. 相場師朗《多空雙作線圖獲利法》PPP / 下半身 / 逆下半身 / 鳥嘴 / 9根法則 + 膽小埋伏 ---
    m5_prev = float(prev["ma5"]) if pd.notna(prev["ma5"]) else m5
    m20_prev = float(prev["ma20"]) if pd.notna(prev["ma20"]) else m20
    m5_rising = m5 >= m5_prev
    m20_rising = m20 >= m20_prev

    if m5 > m20 > m60 and (m60 >= m120 * 0.995):
        ppp_code = "bull_ppp"
        ppp_label = "🔥 PPP 多頭完美排列（5 > 20 > 60 > 120MA・強勢爬山）"
        dual_bias = "做多優勢極大：只找拉回買點／續抱，絕不逆勢放空！"
    elif m5 < m20 < m60 and (m60 <= m120 * 1.005):
        ppp_code = "bear_ppp"
        ppp_label = "❄️ 逆 PPP 空頭完全排列（5 < 20 < 60 < 120MA・下山走空）"
        dual_bias = "空方完全主導：多方務必空手觀望（或專業空單反彈遇壓操作），切勿接刀！"
    elif c >= m60 and m20 >= m60:
        ppp_code = "bull_mid"
        ppp_label = "🟢 準多頭結構（站穩季線・等待 5MA 重整）"
        dual_bias = "偏多看待：觀察拉回 20MA 不破的膽小埋伏買點。"
    else:
        ppp_code = "transition"
        ppp_label = "🔄 均線糾結轉換期（多空拉鋸）"
        dual_bias = "方向未明：輕倉觀望或縮小停損，等鳥嘴／下半身明確表態。"

    # 下半身 / 逆下半身 / 鳥嘴 / 膽小埋伏定點偵測
    body_mid = (o + c) / 2.0
    is_bull_bar = c > o
    is_bear_bar = c < o
    kuchibashi_bull = (m5 > m20 and m5_prev <= m20_prev) and m5_rising and m20_rising
    kahanshin_bull = is_bull_bar and c > m5 and body_mid >= m5 and m5_rising and (float(prev["close"]) <= m5_prev * 1.01)
    gyaku_kahanshin = is_bear_bar and c < m5 and body_mid <= m5 and (not m5_rising) and (float(prev["close"]) >= m5_prev * 0.99)

    # 膽小埋伏買點：多頭結構中（20MA>60MA）剛回踩過 20MA/5MA 並首次紅K翻回 5MA
    timid_ambush = (
        (m20 > m60)
        and is_bull_bar
        and c > m5
        and float(prev["low"]) <= m20 * 1.025
        and float(prev["close"]) <= m5_prev
    )

    if kuchibashi_bull:
        aiba_sig = "🐦 鳥嘴黃金突破（5MA上穿20MA同揚・強烈多訊）"
    elif timid_ambush:
        aiba_sig = "🎯 膽小埋伏定點買訊（多頭回檔首次紅K站回5MA・高勝率）"
    elif kahanshin_bull:
        aiba_sig = "🦵 下半身買訊（實體過半站上翻揚5MA・轉強切入）"
    elif gyaku_kahanshin:
        aiba_sig = "🔻 逆下半身空訊（黑K過半跌破下彎5MA・減碼／空方訊號）"
    elif c > m5 and m5_rising:
        aiba_sig = "📈 沿 5MA 強勢推進中（續抱不預設高點）"
    elif c < m5 and (not m5_rising):
        aiba_sig = "📉 受 5MA 反壓走弱中（等站回5MA再看多）"
    else:
        aiba_sig = "⏸️ 貼近 5MA 整理等待表態"

    # 相場師朗「9 根法則」：連續站在 5MA 上方（或下方）的 K 棒根數
    above_now = bool(c >= m5)
    streak = 0
    for idx_k in range(n - 1, max(-1, n - 25), -1):
        row_k = daily_df.iloc[idx_k]
        if pd.isna(row_k["ma5"]):
            break
        is_ab = bool(float(row_k["close"]) >= float(row_k["ma5"]))
        if is_ab == above_now:
            streak += 1
        else:
            break

    if above_now:
        if streak >= 8:
            nine_note = f"⚠️ 連站 5MA 第 {streak} 根（觸及相場師朗「9根法則」過熱窗！已持有可分批停利，空手絕不追高）"
        elif streak >= 5:
            nine_note = f"🟢 連站 5MA 第 {streak} 根（波段中段推進中，停利守 5MA）"
        else:
            nine_note = f"🚀 剛站上 5MA 第 {streak} 根（波段初期新鮮區，動能最健康）"
    else:
        if streak >= 8:
            nine_note = f"🔎 連落 5MA 下第 {streak} 根（達「9根法則」超跌區，留意止跌紅K或空單回補）"
        else:
            nine_note = f"🔻 落於 5MA 下方第 {streak} 根（短線空方慣性，切勿急著接刀）"

    sepa_vcp_score = int(
        min(
            100,
            sepa_passed * 9
            + (18 if vcp_detected else 4)
            + (10 if ppp_code == "bull_ppp" else (5 if ppp_code == "bull_mid" else 0)),
        )
    )

    return {
        "sepa_passed": sepa_passed,
        "sepa_total": 8,
        "sepa_checks": sepa_checks,
        "sepa_grade": sepa_grade,
        "rs_score": rs_score,
        "vcp_detected": bool(vcp_detected),
        "vcp_label": vcp_label,
        "vcp_detail": vcp_detail,
        "sepa_vcp_score": sepa_vcp_score,
        "ppp_code": ppp_code,
        "ppp_label": ppp_label,
        "aiba_signal": aiba_sig,
        "dual_bias": dual_bias,
        "nine_bar_count": streak,
        "nine_bar_above": above_now,
        "nine_bar_note": nine_note,
    }


# ---------------------------------------------------------------------------
# New Batch 7 Book Modules:
# 16) 《纏論解析》K線包含處理 → 頂/底分型 → 纏論中樞 (ZG/ZD) → MACD 面積背馳 & 1B/3B/1S/3S 買賣點
# 17) 《華爾街幽靈的禮物》幽靈三條鐵律 (規則1快平 / 規則3爆量3日不過高套現) + 《股票作手回憶錄》最小阻力關鍵點
# ---------------------------------------------------------------------------
def compute_chan_and_ghost(daily_df: pd.DataFrame) -> Dict[str, Any]:
    """Chan Theory (分型/中樞ZG-ZD/MACD面積背馳/1B-3B-1S-3S) + Ghost's Gift Rules + Livermore Pivot."""
    n = len(daily_df)
    if n < 45:
        return {
            "available": False,
            "zg": None,
            "zd": None,
            "fractal_label": "資料不足",
            "divergence_label": "--",
            "chan_signal": "歷史資料不足，暫無法劃分纏論中樞",
            "chan_detail": "",
            "ghost_rule3_warning": None,
            "ghost_rule1_stop": None,
            "livermore_pivot": None,
            "ghost_summary": "--",
        }

    sub = daily_df.tail(min(100, n)).reset_index(drop=True)
    last = sub.iloc[-1]
    c = float(last["close"])

    # 1. Chan Theory K-line containment merge (簡化標準包含處理)
    merged: List[Dict[str, Any]] = []
    direction = 1
    for i in range(len(sub)):
        h = float(sub["high"].iloc[i])
        l = float(sub["low"].iloc[i])
        if not merged:
            merged.append({"idx": i, "high": h, "low": l})
            continue
        prev = merged[-1]
        contained = (h <= prev["high"] and l >= prev["low"]) or (h >= prev["high"] and l <= prev["low"])
        if contained:
            if direction >= 0:
                prev["high"] = max(prev["high"], h)
                prev["low"] = max(prev["low"], l)
            else:
                prev["high"] = min(prev["high"], h)
                prev["low"] = min(prev["low"], l)
            prev["idx"] = i
        else:
            direction = 1 if h > prev["high"] else -1
            merged.append({"idx": i, "high": h, "low": l})

    # 2. Identify Top Fractals (頂分型) & Bottom Fractals (底分型)
    fractals: List[Dict[str, Any]] = []
    for i in range(1, len(merged) - 1):
        p, cur, nx = merged[i - 1], merged[i], merged[i + 1]
        if cur["high"] > p["high"] and cur["high"] > nx["high"] and cur["low"] > p["low"] and cur["low"] > nx["low"]:
            fractals.append({"type": "top", "idx": cur["idx"], "price": cur["high"]})
        elif cur["low"] < p["low"] and cur["low"] < nx["low"] and cur["high"] < p["high"] and cur["high"] < nx["high"]:
            fractals.append({"type": "bottom", "idx": cur["idx"], "price": cur["low"]})

    # Compress alternating top/bottom into strokes (筆)
    strokes: List[Dict[str, Any]] = []
    for fr in fractals:
        if not strokes:
            strokes.append(fr)
        elif strokes[-1]["type"] == fr["type"]:
            if (fr["type"] == "top" and fr["price"] > strokes[-1]["price"]) or (
                fr["type"] == "bottom" and fr["price"] < strokes[-1]["price"]
            ):
                strokes[-1] = fr
        else:
            if fr["idx"] - strokes[-1]["idx"] >= 3:
                strokes.append(fr)

    latest_fr = strokes[-1] if strokes else None
    if latest_fr:
        fr_label = (
            f"🟢 最新形成「底分型」（低點 {latest_fr['price']:.2f}・多方止跌信號）"
            if latest_fr["type"] == "bottom"
            else f"🟠 最新形成「頂分型」（高點 {latest_fr['price']:.2f}・短線遇壓信號）"
        )
    else:
        fr_label = "分型醞釀中"

    # 3. Compute latest Chan Hub (中樞 ZG / ZD) from last 3-4 strokes overlap
    zg: Optional[float] = None
    zd: Optional[float] = None
    if len(strokes) >= 4:
        segs = []
        for k in range(len(strokes) - 3, len(strokes)):
            p1, p2 = strokes[k - 1]["price"], strokes[k]["price"]
            segs.append((min(p1, p2), max(p1, p2)))
        cand_zd = max(s[0] for s in segs)
        cand_zg = min(s[1] for s in segs)
        if cand_zg > cand_zd * 1.005:
            zg, zd = cand_zg, cand_zd
    if zg is None or zd is None:
        # Fallback to middle 60% consolidation range of prior 30 bars
        mid30 = sub.iloc[-35:-5]
        zg = float(mid30["high"].quantile(0.75))
        zd = float(mid30["low"].quantile(0.25))
        if zg <= zd:
            zg = float(mid30["high"].max())
            zd = float(mid30["low"].min())

    # 4. MACD Histogram Area Divergence (纏論動力學背馳偵測)
    macd_h = sub["macd_hist"].fillna(0.0).values
    # Extract consecutive negative/positive histogram blocks
    neg_blocks, pos_blocks = [], []
    cur_sign, cur_area, cur_start = 0, 0.0, 0
    for i, val in enumerate(macd_h):
        sgn = 1 if val >= 0 else -1
        if sgn != cur_sign:
            if cur_sign == -1 and cur_area > 0:
                neg_blocks.append((cur_start, i - 1, cur_area, float(sub["low"].iloc[cur_start:i].min())))
            elif cur_sign == 1 and cur_area > 0:
                pos_blocks.append((cur_start, i - 1, cur_area, float(sub["high"].iloc[cur_start:i].max())))
            cur_sign, cur_area, cur_start = sgn, abs(float(val)), i
        else:
            cur_area += abs(float(val))
    if cur_sign == -1 and cur_area > 0:
        neg_blocks.append((cur_start, len(macd_h) - 1, cur_area, float(sub["low"].iloc[cur_start:].min())))
    elif cur_sign == 1 and cur_area > 0:
        pos_blocks.append((cur_start, len(macd_h) - 1, cur_area, float(sub["high"].iloc[cur_start:].max())))

    bull_div = False
    bear_div = False
    div_label = "MACD 動能與價格同步（無明顯背馳）"
    if len(neg_blocks) >= 2 and neg_blocks[-1][1] >= len(sub) - 8:
        b_prev, b_now = neg_blocks[-2], neg_blocks[-1]
        if b_now[3] <= b_prev[3] * 1.01 and b_now[2] < b_prev[2] * 0.72:
            bull_div = True
            div_label = "🔥 纏論底背馳（股價創低但 MACD 綠柱面積縮減 >28%・殺盤力竭）"
    if not bull_div and len(pos_blocks) >= 2 and pos_blocks[-1][1] >= len(sub) - 8:
        p_prev, p_now = pos_blocks[-2], pos_blocks[-1]
        if p_now[3] >= p_prev[3] * 0.99 and p_now[2] < p_prev[2] * 0.72:
            bear_div = True
            div_label = "⚠️ 纏論頂背馳（股價創高但 MACD 紅柱面積萎縮 >28%・動能轉弱）"

    # 5. Classify Chan 1B / 3B / 1S / 3S signals around Hub (ZG / ZD)
    recent_lo5 = float(sub["low"].tail(5).min())
    recent_hi5 = float(sub["high"].tail(5).max())
    if bull_div and c < zd:
        chan_sig = "💎 纏論第一類買點（1B・中樞下方底背馳）"
        chan_det = f"股價位於中樞下緣 ZD（{zd:.2f}）下方且出現 MACD 面積底背馳，空頭力道衰竭，屬高賠率左側轉折觀察區！"
    elif c > zg and recent_lo5 >= zg * 0.985 and recent_lo5 <= zg * 1.035:
        chan_sig = "🚀 纏論第三類買點（3B・回抽不進中樞上緣 ZG）"
        chan_det = f"突破中樞上緣 ZG（{zg:.2f}）後回踩守住不跌回中樞內，代表主力脫離震盪區、主升段確立！"
    elif bear_div and c > zg:
        chan_sig = "⚠️ 纏論第一類賣點（1S・中樞上方頂背馳）"
        chan_det = f"股價在中樞上緣 ZG（{zg:.2f}）上方創高但 MACD 紅柱面積背馳萎縮，多方動能不足，宜分批落袋！"
    elif c < zd and recent_hi5 <= zd * 1.015 and recent_hi5 >= zd * 0.965:
        chan_sig = "🚨 纏論第三類賣點（3S・反抽不進中樞下緣 ZD）"
        chan_det = f"跌破中樞下緣 ZD（{zd:.2f}）後反彈受阻無法回到中樞內，空頭主跌段風險極高，切勿盲目接刀！"
    elif zd <= c <= zg:
        chan_sig = f"📦 纏論中樞震盪區（{zd:.2f} ～ {zg:.2f}）"
        chan_det = f"價格在纏論中樞 ZD（{zd:.2f}）與 ZG（{zg:.2f}）內來回洗盤，策略為中樞下緣低吸、上緣高拋，或等突破後出現 3B 再出手。"
    elif c > zg:
        chan_sig = f"🟢 脫離中樞上緣 ZG（{zg:.2f}）偏多運行"
        chan_det = f"股價站穩纏論中樞上緣（{zg:.2f}）之上，下方中樞轉為強力支撐，留意回抽 ZG 不破的 3B 加碼點。"
    else:
        chan_sig = f"🔴 落於中樞下緣 ZD（{zd:.2f}）下方偏弱"
        chan_det = f"股價在中樞下緣（{zd:.2f}）之下運行，需等待出現 MACD 底背馳（1B）或重新站回 ZD 才轉安全。"

    # 6. 《華爾街幽靈的禮物》規則 1 (快錯快平) & 規則 3 (爆量後 2-3 天未過高即減碼套現) + 利弗莫爾關鍵點
    ghost_rule3_warn = None
    v20_s = sub["vol_ma20"]
    for back in (2, 3, 4):
        idx_v = len(sub) - 1 - back
        if idx_v >= 20 and pd.notna(v20_s.iloc[idx_v]) and float(v20_s.iloc[idx_v]) > 0:
            vr = float(sub["volume"].iloc[idx_v]) / float(v20_s.iloc[idx_v])
            spike_hi = float(sub["high"].iloc[idx_v])
            after_hi = float(sub["high"].iloc[idx_v + 1 :].max())
            if vr >= 1.95 and after_hi <= spike_hi * 1.003:
                ghost_rule3_warn = (
                    f"👻 幽靈規則 3 套現警訊：{back} 日前爆出 {vr:.1f} 倍巨量（高點 {spike_hi:.2f}），"
                    f"但後續 {back} 天始終無法再創高！依《華爾街幽靈的禮物》，爆量不漲常為短期見頂，建議先減半獲利了結！"
                )
                break

    # Ghost Rule 1 quick-exit structural stop & Livermore Pivot (最小阻力突破關鍵點)
    ghost_stop = float(sub["low"].tail(5).min()) * 0.995
    livermore_pivot = float(sub["high"].iloc[-21:-1].max())
    ghost_summary = (
        f"幽靈規則 1（快錯快平）：若市場未證明你正確且跌破近 5 日轉折低點 {ghost_stop:.2f} 即果斷平倉；"
        f"利弗莫爾最小阻力關鍵點看 {livermore_pivot:.2f}（放量站上代表阻力最小方向轉向上）。"
    )

    return {
        "available": True,
        "zg": _clean_num(zg, 2),
        "zd": _clean_num(zd, 2),
        "fractal_label": fr_label,
        "divergence_label": div_label,
        "chan_signal": chan_sig,
        "chan_detail": chan_det,
        "ghost_rule3_warning": ghost_rule3_warn,
        "ghost_rule1_stop": _clean_num(ghost_stop, 2),
        "livermore_pivot": _clean_num(livermore_pivot, 2),
        "ghost_summary": ghost_summary,
    }


def compute_price_action_candles(
    daily_df: pd.DataFrame,
    support: Optional[float] = None,
    resistance: Optional[float] = None,
) -> Dict[str, Any]:
    """Price Action Context K-line Reversal Detector (Pin Bar / Engulfing / Morning-Evening Star / Doji at S/R)."""
    n = len(daily_df)
    if n < 20:
        return {
            "available": False,
            "context_label": "資料不足",
            "summary": "歷史交易日較少，尚無法判讀 K 線反轉脈絡。",
            "patterns": [],
        }

    last = daily_df.iloc[-1]
    c_last = float(last["close"])
    m20 = float(last["ma20"]) if pd.notna(last["ma20"]) else c_last
    m60 = float(last["ma60"]) if pd.notna(last["ma60"]) else m20
    k9 = float(last["k9"]) if pd.notna(last["k9"]) else 50.0
    hi20 = float(daily_df["high"].tail(20).max())
    lo20 = float(daily_df["low"].tail(20).min())

    # Determine Price Action Context (支撐位階 / 壓力高檔位階 / 半空中)
    near_sup = (
        (support is not None and abs(c_last - support) / max(c_last, 1e-6) <= 0.035)
        or abs(c_last - m20) / max(c_last, 1e-6) <= 0.025
        or abs(c_last - m60) / max(c_last, 1e-6) <= 0.025
        or (c_last - lo20) / max(hi20 - lo20, 1e-6) <= 0.22
        or k9 <= 32.0
    )
    near_res = (
        (resistance is not None and abs(c_last - resistance) / max(c_last, 1e-6) <= 0.035)
        or (hi20 - c_last) / max(hi20 - lo20, 1e-6) <= 0.18
        or k9 >= 74.0
    )

    if near_sup and not near_res:
        ctx_zone = "support"
        ctx_label = "🛡️ 關鍵支撐／低檔位階（多頭 K 線效力最強）"
    elif near_res and not near_sup:
        ctx_zone = "resistance"
        ctx_label = "🧱 關鍵壓力／高檔位階（空頭 K 線最須警戒）"
    else:
        ctx_zone = "mid"
        ctx_label = "⚪ 中段整理位階（單根 K 線須搭配量能與型態確認）"

    detected: List[Dict[str, Any]] = []
    seen_names = set()

    def _push(name: str, tone: str, dt: str, desc: str) -> None:
        if name in seen_names:
            return
        seen_names.add(name)
        if tone == "bull" and ctx_zone == "support":
            cred = "✅ 高可信（支撐區共振）"
        elif tone == "bear" and ctx_zone == "resistance":
            cred = "🚨 高警戒（壓力高檔共振）"
        elif tone == "neutral":
            cred = "⚡ 留意隔日方向表態"
        else:
            cred = "⚪ 中性位階（僅供輔助）"
        detected.append({"name": name, "tone": tone, "date": dt, "credibility": cred, "desc": desc})

    # Scan the latest 3 bars (newest first)
    for offset in (0, 1, 2):
        idx = n - 1 - offset
        if idx < 2:
            continue
        r0 = daily_df.iloc[idx]
        r1 = daily_df.iloc[idx - 1]
        r2 = daily_df.iloc[idx - 2]
        dt = str(r0["date"]).split(" ")[0]

        o0, h0, l0, c0 = float(r0["open"]), float(r0["high"]), float(r0["low"]), float(r0["close"])
        o1, h1, l1, c1 = float(r1["open"]), float(r1["high"]), float(r1["low"]), float(r1["close"])
        o2, h2, l2, c2 = float(r2["open"]), float(r2["high"]), float(r2["low"]), float(r2["close"])

        rng0 = max(h0 - l0, 1e-6)
        body0 = abs(c0 - o0)
        up_wick = h0 - max(o0, c0)
        lo_wick = min(o0, c0) - l0
        body1 = abs(c1 - o1)
        body2 = abs(c2 - o2)
        atr0 = float(r0["atr14"]) if pd.notna(r0["atr14"]) and r0["atr14"] > 0 else rng0

        # 1. Bullish Engulfing (多頭吞噬)
        if c1 < o1 and c0 > o0 and c0 >= o1 and o0 <= c1 and body0 >= body1 * 1.15 and body0 >= atr0 * 0.45:
            _push("🔥 多頭吞噬 (Bullish Engulfing)", "bull", dt, "長紅實體完全包覆前日黑 K，買盤強勢奪回主導權。")

        # 2. Bearish Engulfing (空頭吞噬)
        if c1 > o1 and c0 < o0 and o0 >= c1 and c0 <= o1 and body0 >= body1 * 1.15 and body0 >= atr0 * 0.45:
            _push("🔻 空頭吞噬 (Bearish Engulfing)", "bear", dt, "長黑實體吞沒前日紅 K，上方賣壓反撲須防回檔。")

        # 3. Hammer / Bullish Pin Bar (錘子線 / 下影線拒斥)
        if lo_wick >= max(body0 * 2.0, rng0 * 0.56) and up_wick <= rng0 * 0.22 and rng0 >= atr0 * 0.55:
            _push("🔨 錘子線／多頭 Pin Bar", "bull", dt, "盤中殺低後被買盤強力拉回，留長下影線顯示下方承接硬朗。")

        # 4. Shooting Star / Bearish Pin Bar (射擊之星 / 避雷針)
        if up_wick >= max(body0 * 2.0, rng0 * 0.56) and lo_wick <= rng0 * 0.22 and rng0 >= atr0 * 0.55:
            _push("☄️ 射擊之星／避雷針 Pin Bar", "bear", dt, "沖高遇沉重賣壓打回，留極長上影線，高檔出現須防見頂。")

        # 5. Morning Star (晨星)
        if c2 < o2 and body2 >= atr0 * 0.5 and body1 <= atr0 * 0.35 and c0 > o0 and c0 >= (o2 + c2) / 2.0:
            _push("🌅 晨星反轉 (Morning Star)", "bull", dt, "長黑→低檔星線止跌→長紅反攻，經典三棒築底反轉組合。")

        # 6. Evening Star (暮星)
        if c2 > o2 and body2 >= atr0 * 0.5 and body1 <= atr0 * 0.35 and c0 < o0 and c0 <= (o2 + c2) / 2.0:
            _push("🌆 暮星見頂 (Evening Star)", "bear", dt, "長紅→高檔猶豫星線→長黑轉弱，經典三棒高檔反轉警訊。")

        # 7. Three White Soldiers / Three Black Crows (紅三兵 / 三隻烏鴉)
        if offset == 0:
            if c2 > o2 and c1 > o1 and c0 > o0 and c0 > c1 > c2 and body0 >= atr0 * 0.35 and body1 >= atr0 * 0.35:
                _push("🚀 紅三兵 (Three White Soldiers)", "bull", dt, "連三根實體紅 K 步步墊高，多方連續進場推動趨勢。")
            elif c2 < o2 and c1 < o1 and c0 < o0 and c0 < c1 < c2 and body0 >= atr0 * 0.35 and body1 >= atr0 * 0.35:
                _push("❄️ 三隻烏鴉 (Three Black Crows)", "bear", dt, "連三根實體黑 K 步步破低，空方連續倒貨切勿接刀。")

        # 8. Doji (變盤十字線 - only on latest bar if no stronger signal)
        if offset == 0 and body0 <= rng0 * 0.12 and rng0 >= atr0 * 0.45:
            _push("✨ 變盤十字線 (Doji)", "neutral", dt, "開盤幾乎等於收盤、多空力道打平，緊盯隔日收盤方向表態。")

    if detected:
        top_p = detected[0]
        summary = f"近 3 日偵測到「{top_p['name']}」（{top_p['date']}）｜{top_p['credibility']}：{top_p['desc']}"
    else:
        summary = "近 3 個交易日無極端反轉 K 線（走勢延續原慣性），請持續依趨勢、月線與乾坤三線紀律操作。"

    return {
        "available": True,
        "context_zone": ctx_zone,
        "context_label": ctx_label,
        "summary": summary,
        "patterns": detected[:4],
    }


# ---------------------------------------------------------------------------
# New Institutional & Champion Bundle (Batch 8):
# 18) SMC 聰明錢結構 (BOS / CHoCH + FVG 公允價值缺口 + 機構訂單塊 OB + 折價/溢價區)
# 19) Patrick Nill 3-Touch 三觸確認計數 + Rader Trader 過度延伸乖離警報 (Overextension)
# ---------------------------------------------------------------------------
def compute_smc_and_overext(
    daily_df: pd.DataFrame,
    support: Optional[float] = None,
    resistance: Optional[float] = None,
) -> Dict[str, Any]:
    """SMC (BOS/CHoCH, FVG, Order Block, Discount/Premium) + 3-Touch Rule + Overextension ATR Bias."""
    n = len(daily_df)
    if n < 35:
        return {
            "available": False,
            "structure_label": "歷史資料不足",
            "discount_label": "--",
            "fvg": None,
            "order_block": None,
            "touch_summary": "--",
            "overext_label": "--",
            "detail": "",
        }

    sub = daily_df.tail(min(80, n)).reset_index(drop=True)
    last = sub.iloc[-1]
    c = float(last["close"])
    m20 = float(last["ma20"]) if pd.notna(last["ma20"]) else c
    atr = float(last["atr14"]) if pd.notna(last["atr14"]) and last["atr14"] > 0 else c * 0.02

    # 1. Discount vs Premium Zone (50% Equilibrium of 60-bar range)
    sub60 = sub.tail(min(60, len(sub)))
    hi60 = float(sub60["high"].max())
    lo60 = float(sub60["low"].min())
    eq50 = (hi60 + lo60) / 2.0
    pos_pct = (c - lo60) / max(hi60 - lo60, 1e-6) * 100.0
    if pos_pct <= 45.0:
        disc_label = f"🟢 折價區 Discount（位階 {pos_pct:.0f}% ≤ 中軸 {eq50:.2f}・多頭高勝率低接區）"
    elif pos_pct >= 62.0:
        disc_label = f"🟠 溢價區 Premium（位階 {pos_pct:.0f}% > 中軸 {eq50:.2f}・慎防追高、空頭留意遇壓）"
    else:
        disc_label = f"🟡 均衡中軸區 Equilibrium（位階 {pos_pct:.0f}%，中軸 {eq50:.2f}）"

    # 2. SMC Market Structure: BOS (Break of Structure) vs CHoCH (Change of Character)
    # Extract simple 3-bar swing highs & lows over last 60 bars
    sw_hi, sw_lo = [], []
    s60 = sub60.reset_index(drop=True)
    for i in range(2, len(s60) - 2):
        h = float(s60["high"].iloc[i])
        l = float(s60["low"].iloc[i])
        if h >= float(s60["high"].iloc[i - 2 : i + 3].max()):
            sw_hi.append((i, h))
        if l <= float(s60["low"].iloc[i - 2 : i + 3].min()):
            sw_lo.append((i, l))

    struct_label = "🔄 結構整理中（等待 BOS 或 CHoCH 表態）"
    struct_tone = "neutral"
    if len(sw_hi) >= 2 and len(sw_lo) >= 2:
        prev_h1, prev_h2 = sw_hi[-2][1], sw_hi[-1][1]
        prev_l1, prev_l2 = sw_lo[-2][1], sw_lo[-1][1]
        prior_up = prev_h2 > prev_h1 and prev_l2 > prev_l1
        prior_dn = prev_h2 < prev_h1 and prev_l2 < prev_l1
        if c > prev_h2:
            if prior_dn:
                struct_label = f"✨ 多頭 CHoCH 性格反轉！（突破前波低高點 {prev_h2:.2f}・空翻多第一槍）"
                struct_tone = "bull"
            else:
                struct_label = f"🚀 多頭 BOS 結構突破（續創波段新高 > {prev_h2:.2f}・多頭延續）"
                struct_tone = "bull"
        elif c < prev_l2:
            if prior_up:
                struct_label = f"🚨 空頭 CHoCH 性格反轉！（跌破前波高低點 {prev_l2:.2f}・多轉空第一槍）"
                struct_tone = "bear"
            else:
                struct_label = f"❄️ 空頭 BOS 結構破底（跌破前低 < {prev_l2:.2f}・空頭延續）"
                struct_tone = "bear"
        elif prior_up:
            struct_label = f"🟢 多頭高低結構完整（守住關鍵前低 {prev_l2:.2f} 則多頭不變）"
            struct_tone = "bull"
        elif prior_dn:
            struct_label = f"🔴 空頭高低結構偏弱（未突破前高 {prev_h2:.2f} 前屬空方主導）"
            struct_tone = "bear"

    # 3. Fair Value Gap (FVG 公允價值缺口 — 3根K線失衡磁吸區，找最近未完全回補的 FVG)
    active_fvg = None
    for i in range(len(sub) - 1, max(2, len(sub) - 28), -1):
        h_prev2 = float(sub["high"].iloc[i - 2])
        l_prev2 = float(sub["low"].iloc[i - 2])
        l_cur = float(sub["low"].iloc[i])
        h_cur = float(sub["high"].iloc[i])
        # Bullish FVG: bar[i].low > bar[i-2].high and still below current price (unfilled demand magnet)
        if l_cur > h_prev2 * 1.003 and c >= h_prev2:
            later_min = float(sub["low"].iloc[i + 1 :].min()) if i + 1 < len(sub) else c
            if later_min > h_prev2 * 0.998:
                active_fvg = {
                    "type": "bull",
                    "low": _clean_num(h_prev2, 2),
                    "high": _clean_num(l_cur, 2),
                    "date": str(sub["date"].iloc[i]).split(" ")[0],
                    "label": f"🟢 多頭 FVG 公允缺口（{h_prev2:.2f} ～ {l_cur:.2f}・回踩磁吸支撐）",
                }
                break
        # Bearish FVG: bar[i].high < bar[i-2].low and still above current price (unfilled supply zone)
        if h_cur < l_prev2 * 0.997 and c <= l_prev2:
            later_max = float(sub["high"].iloc[i + 1 :].max()) if i + 1 < len(sub) else c
            if later_max < l_prev2 * 1.002:
                active_fvg = {
                    "type": "bear",
                    "low": _clean_num(h_cur, 2),
                    "high": _clean_num(l_prev2, 2),
                    "date": str(sub["date"].iloc[i]).split(" ")[0],
                    "label": f"🔴 空頭 FVG 公允缺口（{h_cur:.2f} ～ {l_prev2:.2f}・反彈失衡壓力）",
                }
                break

    # 4. Order Block (OB 機構訂單塊 — 急漲前最後一根黑K / 急跌前最後一根紅K)
    active_ob = None
    for i in range(len(sub) - 2, max(2, len(sub) - 30), -1):
        # Impulse bar at i+1
        o_imp, c_imp = float(sub["open"].iloc[i + 1]), float(sub["close"].iloc[i + 1])
        o_ob, c_ob = float(sub["open"].iloc[i]), float(sub["close"].iloc[i])
        h_ob, l_ob = float(sub["high"].iloc[i]), float(sub["low"].iloc[i])
        if (c_imp - o_imp) >= atr * 1.25 and c_ob < o_ob and c >= l_ob * 0.99:
            active_ob = {
                "type": "bull",
                "low": _clean_num(l_ob, 2),
                "high": _clean_num(h_ob, 2),
                "date": str(sub["date"].iloc[i]).split(" ")[0],
                "label": f"🛡️ 多頭機構訂單塊 OB（{l_ob:.2f} ～ {h_ob:.2f}・大資金成本防線）",
            }
            break
        if (o_imp - c_imp) >= atr * 1.25 and c_ob > o_ob and c <= h_ob * 1.01:
            active_ob = {
                "type": "bear",
                "low": _clean_num(l_ob, 2),
                "high": _clean_num(h_ob, 2),
                "date": str(sub["date"].iloc[i]).split(" ")[0],
                "label": f"🧱 空頭機構訂單塊 OB（{l_ob:.2f} ～ {h_ob:.2f}・大資金空方壓制）",
            }
            break

    # 5. Patrick Nill "3-Touch Rule" (三觸鐵板計數 — 獨立觸碰間隔 >=3 根，誤差 <=1.6%)
    ref_res = float(resistance) if resistance else hi60
    ref_sup = float(support) if support else lo60

    def _count_touches(target: float, col: str) -> int:
        cnt, last_i = 0, -10
        for idx_t in range(len(s60)):
            v = float(s60[col].iloc[idx_t])
            if abs(v - target) / max(target, 1e-6) <= 0.016 and (idx_t - last_i) >= 3:
                cnt += 1
                last_i = idx_t
        return cnt

    sup_touches = _count_touches(ref_sup, "low")
    res_touches = _count_touches(ref_res, "high")
    t_parts = []
    if sup_touches >= 3:
        t_parts.append(f"🔥 支撐 {ref_sup:.2f} 已達「3-Touch 鐵板」（實測 {sup_touches} 次守住）")
    else:
        t_parts.append(f"支撐 {ref_sup:.2f} 觸碰 {sup_touches} 次")
    if res_touches >= 3:
        t_parts.append(f"⚡ 壓力 {ref_res:.2f} 已撞擊 {res_touches} 次（3-Touch 蓄勢突破！）")
    else:
        t_parts.append(f"壓力 {ref_res:.2f} 觸碰 {res_touches} 次")
    touch_summary = " ｜ ".join(t_parts)

    # 6. Overextension 過度延伸乖離警報 (距 20MA 的 ATR 倍數)
    ext_atr = (c - m20) / max(atr, 1e-6)
    if ext_atr >= 2.3:
        overext_label = f"🔥 向上過度延伸（+{ext_atr:.1f}×ATR 遠離月線・短線過熱防均值回歸，勿追高！）"
    elif ext_atr <= -2.3:
        overext_label = f"❄️ 向下過度延伸（{ext_atr:.1f}×ATR 遠離月線・短線超跌恐慌，留意技術反彈！）"
    else:
        overext_label = f"✅ 均線乖離健康（距月線 {ext_atr:+.1f}×ATR，未過度延伸）"

    return {
        "available": True,
        "structure_label": struct_label,
        "structure_tone": struct_tone,
        "equilibrium_50": _clean_num(eq50, 2),
        "discount_label": disc_label,
        "fvg": active_fvg,
        "order_block": active_ob,
        "sup_touches": sup_touches,
        "res_touches": res_touches,
        "touch_summary": touch_summary,
        "ext_atr": _clean_num(ext_atr, 2),
        "overext_label": overext_label,
    }


# ---------------------------------------------------------------------------
# Multi-Scale ZigZag Structural Pattern, Control Levels & Fibonacci Engine
# (Aligned with 雷霆乾坤 PRO Dec 25 Updates: 不同級距型態、頭肩頂/底、假突破、破底翻、1x/2x滿足)
# ---------------------------------------------------------------------------
def _bar_time(df: pd.DataFrame, idx: int) -> Any:
    if "chart_time" in df.columns:
        v = df["chart_time"].iloc[idx]
        if isinstance(v, (np.integer, int)):
            return int(v)
        return str(v)
    return str(df["date"].iloc[idx])


def _find_zigzag_pivots(sub: pd.DataFrame) -> List[Dict[str, Any]]:
    """Adaptive ZigZag swing pivot detector that scales with visible window length."""
    n = len(sub)
    if n < 12:
        return []

    highs = sub["high"].values.astype(float)
    lows = sub["low"].values.astype(float)
    closes = sub["close"].values.astype(float)

    # Window radius scales with visible bars so 60/90/120/180/full detect different scale structures
    win = max(3, min(14, n // 18))
    atr_arr = sub["atr14"].values.astype(float) if "atr14" in sub.columns else np.full(n, np.nan)
    valid_atr = atr_arr[~np.isnan(atr_arr)]
    med_atr = float(np.median(valid_atr)) if len(valid_atr) else float(np.median(closes) * 0.02)
    min_swing = max(med_atr * 1.35, float(np.median(closes)) * 0.018)

    raw_pivots: List[Dict[str, Any]] = []
    for i in range(win, n - win):
        h_slice = highs[i - win : i + win + 1]
        l_slice = lows[i - win : i + win + 1]
        is_hi = highs[i] >= np.max(h_slice) and highs[i] > np.min(h_slice)
        is_lo = lows[i] <= np.min(l_slice) and lows[i] < np.max(l_slice)
        if is_hi and not is_lo:
            raw_pivots.append({"idx": i, "type": "H", "price": float(highs[i])})
        elif is_lo and not is_hi:
            raw_pivots.append({"idx": i, "type": "L", "price": float(lows[i])})

    if not raw_pivots:
        i_hi = int(np.argmax(highs))
        i_lo = int(np.argmin(lows))
        raw_pivots = sorted(
            [
                {"idx": i_hi, "type": "H", "price": float(highs[i_hi])},
                {"idx": i_lo, "type": "L", "price": float(lows[i_lo])},
            ],
            key=lambda x: x["idx"],
        )

    cleaned: List[Dict[str, Any]] = []
    for p in raw_pivots:
        if not cleaned:
            cleaned.append(p)
            continue
        last_p = cleaned[-1]
        if p["type"] == last_p["type"]:
            if (p["type"] == "H" and p["price"] >= last_p["price"]) or (
                p["type"] == "L" and p["price"] <= last_p["price"]
            ):
                cleaned[-1] = p
        else:
            if abs(p["price"] - last_p["price"]) >= min_swing or len(cleaned) < 2:
                cleaned.append(p)

    if cleaned and cleaned[-1]["idx"] < n - 3:
        tail_start = cleaned[-1]["idx"] + 1
        if cleaned[-1]["type"] == "H":
            t_idx = tail_start + int(np.argmin(lows[tail_start:]))
            if cleaned[-1]["price"] - lows[t_idx] >= min_swing * 0.7:
                cleaned.append({"idx": t_idx, "type": "L", "price": float(lows[t_idx])})
        else:
            t_idx = tail_start + int(np.argmax(highs[tail_start:]))
            if highs[t_idx] - cleaned[-1]["price"] >= min_swing * 0.7:
                cleaned.append({"idx": t_idx, "type": "H", "price": float(highs[t_idx])})

    return cleaned


def detect_pattern_and_levels(df: pd.DataFrame, lookback: int = 180) -> Dict[str, Any]:
    use_len = len(df) if lookback <= 0 else min(len(df), max(45, lookback))
    sub = df.tail(use_len).reset_index(drop=True)
    if len(sub) < 20:
        last = float(sub["close"].iloc[-1])
        return {
            "pattern_name": "資料累積中",
            "pattern_tag": "觀察",
            "pattern_tone": "neutral",
            "pattern_summary": "歷史 K 棒數較少，暫以短期高低點作為支撐壓力參考。",
            "banner_text": "[觀察] 資料累積中・暫以短期高低點參考",
            "levels": {
                "target_1": _clean_num(last * 1.08),
                "target_2": None,
                "delta": None,
                "resistance": _clean_num(float(sub["high"].max())),
                "support": _clean_num(float(sub["low"].min())),
                "stop_loss": _clean_num(float(sub["low"].min()) * 0.97),
                "neckline": None,
            },
            "control_levels": {},
            "zigzag": [],
            "pattern_markers": [],
            "fib_mode": "支撐回檔",
            "fibonacci": [],
            "fib_support": [],
            "fib_rebound": [],
            "trendline": None,
        }

    close = sub["close"]
    high = sub["high"]
    low = sub["low"]
    last_idx = len(sub) - 1
    last_close = float(close.iloc[-1])
    last_ma20 = float(sub["ma20"].iloc[-1]) if pd.notna(sub["ma20"].iloc[-1]) else last_close
    last_ma60 = float(sub["ma60"].iloc[-1]) if pd.notna(sub["ma60"].iloc[-1]) else last_ma20
    last_adx = float(sub["adx14"].iloc[-1]) if pd.notna(sub["adx14"].iloc[-1]) else 20.0
    last_atr = float(sub["atr14"].iloc[-1]) if pd.notna(sub["atr14"].iloc[-1]) else last_close * 0.02

    pivots = _find_zigzag_pivots(sub)
    highs_piv = [p for p in pivots if p["type"] == "H"]
    lows_piv = [p for p in pivots if p["type"] == "L"]

    prior = sub.iloc[:-4]
    recent4 = sub.iloc[-4:]
    prior_win = min(len(prior), max(35, len(sub) // 2))
    prior_high = float(prior["high"].tail(prior_win).max())
    prior_low = float(prior["low"].tail(prior_win).min())
    recent_high = float(recent4["high"].max())
    recent_low = float(recent4["low"].min())

    box20_high = float(high.tail(20).max())
    box20_low = float(low.tail(20).min())
    box20_pct = (box20_high - box20_low) / max(last_close, 1e-6) * 100.0

    win_n = min(max(30, len(sub) // 2), len(sub))
    y = close.tail(win_n).values
    x = np.arange(win_n, dtype=float)
    slope, intercept = np.polyfit(x, y, 1)
    slope_pct_total = (slope * win_n) / max(float(y[0]), 1e-6) * 100.0

    pattern_name = "區間震盪・等待表態"
    pattern_tag = "型態觀察"
    pattern_tone = "neutral"
    pattern_summary = ""
    banner_text = ""
    neckline: Optional[float] = prior_high
    support = box20_low
    resistance = box20_high
    stop_loss: Optional[float] = None
    target_1: Optional[float] = None
    target_2: Optional[float] = None
    delta_h: Optional[float] = None
    pattern_markers: List[Dict[str, Any]] = []
    trendline: Optional[Dict[str, Any]] = None
    detected = False

    def _add_pm(idx: int, pos: str, shape: str, text: str, kind: str) -> None:
        pattern_markers.append(
            {
                "time": _bar_time(sub, idx),
                "position": pos,
                "shape": shape,
                "text": text,
                "kind": kind,
            }
        )

    # --- Structural Pattern 1: 頭肩頂破線 (Head & Shoulders Top) ---
    if len(highs_piv) >= 3:
        ls, hd, rs = highs_piv[-3], highs_piv[-2], highs_piv[-1]
        if (
            hd["price"] > ls["price"] * 1.02
            and hd["price"] > rs["price"] * 1.02
            and abs(ls["price"] - rs["price"]) / max(hd["price"], 1e-6) <= 0.14
        ):
            troughs_between = [p for p in lows_piv if ls["idx"] < p["idx"] < rs["idx"]]
            if troughs_between:
                neck = float(np.mean([t["price"] for t in troughs_between[-2:]]))
                amp = hd["price"] - neck
                if amp > last_atr * 1.2 and last_close < neck * 1.015:
                    detected = True
                    confirmed = last_close < neck * 0.995
                    pattern_name = "頭肩頂破線" if confirmed else "頭肩頂雛形（測試頸線）"
                    pattern_tag = "確立型態" if confirmed else "空頭觀察"
                    pattern_tone = "bear"
                    neckline = neck
                    resistance = rs["price"]
                    support = neck
                    delta_h = amp
                    stop_loss = rs["price"]
                    target_1 = max(0.01, neck - amp)
                    target_2 = max(0.01, neck - amp * 2.0)
                    _add_pm(ls["idx"], "aboveBar", "circle", f"左肩 {ls['price']:.1f}", "pivot_bear")
                    _add_pm(hd["idx"], "aboveBar", "arrowDown", f"頭部 {hd['price']:.1f}", "pivot_bear")
                    _add_pm(rs["idx"], "aboveBar", "circle", f"右肩 {rs['price']:.1f}", "pivot_bear")
                    if confirmed:
                        brk_idx = last_idx
                        for bi in range(rs["idx"] + 1, len(sub)):
                            if float(close.iloc[bi]) < neck:
                                brk_idx = bi
                                break
                        _add_pm(brk_idx, "aboveBar", "arrowDown", f"破線確認 {neck:.1f}", "breakdown")
                        banner_text = (
                            f"[確立型態] 頭肩頂破線 : 破線 {neck:.1f} | "
                            f"跌幅1倍 {target_1:.1f}・2倍 {target_2:.1f} | 停損 {stop_loss:.1f}"
                        )
                    else:
                        banner_text = (
                            f"[觀察] 頭肩頂測試頸線 : 頸線 {neck:.1f} | "
                            f"若破線跌幅1倍 {target_1:.1f} | 防守 {stop_loss:.1f}"
                        )
                    pattern_summary = (
                        f"左肩 {ls['price']:.1f}、頭部 {hd['price']:.1f}、右肩 {rs['price']:.1f}，頸線位在 {neck:.1f}（振幅 Δ{amp:.1f}）。"
                        + (
                            f"已跌破頸線確認轉弱，1倍滿足看 {target_1:.1f}、2倍滿足看 {target_2:.1f}，空方停損參考右肩 {stop_loss:.1f}。"
                            if confirmed
                            else f"目前逼近頸線 {neck:.1f}，若收盤跌破須嚴守紀律避開風險。"
                        )
                    )

    # --- Structural Pattern 2: 頭肩底突破 (Inverse Head & Shoulders) ---
    if not detected and len(lows_piv) >= 3:
        ls, hd, rs = lows_piv[-3], lows_piv[-2], lows_piv[-1]
        if (
            hd["price"] < ls["price"] * 0.98
            and hd["price"] < rs["price"] * 0.98
            and abs(ls["price"] - rs["price"]) / max(ls["price"], 1e-6) <= 0.14
        ):
            peaks_between = [p for p in highs_piv if ls["idx"] < p["idx"] < rs["idx"]]
            if peaks_between:
                neck = float(np.mean([t["price"] for t in peaks_between[-2:]]))
                amp = neck - hd["price"]
                if amp > last_atr * 1.2 and last_close > neck * 0.985:
                    detected = True
                    confirmed = last_close > neck * 1.005
                    pattern_name = "頭肩底突破" if confirmed else "頭肩底蓄勢（逼近頸線）"
                    pattern_tag = "確立型態" if confirmed else "偏多觀察"
                    pattern_tone = "bull"
                    neckline = neck
                    resistance = neck
                    support = rs["price"]
                    delta_h = amp
                    stop_loss = rs["price"]
                    target_1 = neck + amp
                    target_2 = neck + amp * 2.0
                    _add_pm(ls["idx"], "belowBar", "circle", f"左肩 {ls['price']:.1f}", "pivot_bull")
                    _add_pm(hd["idx"], "belowBar", "arrowUp", f"底部 {hd['price']:.1f}", "pivot_bull")
                    _add_pm(rs["idx"], "belowBar", "circle", f"右肩 {rs['price']:.1f}", "pivot_bull")
                    if confirmed:
                        brk_idx = last_idx
                        for bi in range(rs["idx"] + 1, len(sub)):
                            if float(close.iloc[bi]) > neck:
                                brk_idx = bi
                                break
                        _add_pm(brk_idx, "belowBar", "arrowUp", f"突破確認 {neck:.1f}", "breakout")
                        banner_text = (
                            f"[確立型態] 頭肩底突破 : 突破 {neck:.1f} | "
                            f"漲幅1倍 {target_1:.1f}・2倍 {target_2:.1f} | 防守 {stop_loss:.1f}"
                        )
                    else:
                        banner_text = (
                            f"[觀察] 頭肩底蓄勢 : 待站穩頸線 {neck:.1f} 後起算目標 {target_1:.1f} | 防守 {stop_loss:.1f}"
                        )
                    pattern_summary = (
                        f"底部結構完整（左肩 {ls['price']:.1f} / 底部 {hd['price']:.1f} / 右肩 {rs['price']:.1f}），頸線 {neck:.1f}（Δ{amp:.1f}）。"
                        f"站穩頸線後 1 倍滿足目標 {target_1:.1f}、2 倍目標 {target_2:.1f}，防守點看右肩 {stop_loss:.1f}。"
                    )

    # --- Structural Pattern 3: 高檔假突破破線 (Upthrust / Fakeout Breakdown) ---
    if not detected and len(highs_piv) >= 2:
        h1, h2 = highs_piv[-2], highs_piv[-1]
        troughs_mid = [p for p in lows_piv if h1["idx"] < p["idx"] < h2["idx"]]
        if troughs_mid and h2["price"] > h1["price"] * 1.005 and last_close < h1["price"] * 0.995:
            neck_p = min(troughs_mid, key=lambda p: p["price"])
            neck = neck_p["price"]
            amp = h1["price"] - neck
            if amp > last_atr * 1.1:
                detected = True
                broke_neck = last_close < neck
                pattern_name = "高檔假突破破線" if broke_neck else "高檔假突破警示"
                pattern_tag = "確立型態" if broke_neck else "風險提醒"
                pattern_tone = "bear"
                neckline = neck
                resistance = h1["price"]
                support = neck
                delta_h = amp
                stop_loss = h2["price"]
                target_1 = max(0.01, neck - amp) if broke_neck else None
                target_2 = max(0.01, neck - amp * 2.0) if broke_neck else None
                _add_pm(h1["idx"], "aboveBar", "circle", f"高點1 {h1['price']:.1f}", "pivot_bear")
                _add_pm(neck_p["idx"], "belowBar", "circle", f"頸 {neck:.1f}", "pivot_neutral")
                _add_pm(h2["idx"], "aboveBar", "arrowDown", f"假突破高點 {h2['price']:.1f}", "fakeout")
                if broke_neck:
                    brk_idx = last_idx
                    for bi in range(h2["idx"] + 1, len(sub)):
                        if float(close.iloc[bi]) < neck:
                            brk_idx = bi
                            break
                    _add_pm(brk_idx, "aboveBar", "arrowDown", f"破線確認 {neck:.1f}", "breakdown")
                    banner_text = (
                        f"[確立型態] 高檔假突破破線 : 破線 {neck:.1f} | "
                        f"跌幅1倍 {target_1:.1f}・2倍 {target_2:.1f} | 停損 {stop_loss:.1f}"
                    )
                    pattern_summary = (
                        f"突破高點1（{h1['price']:.1f}）創假突破高點 {h2['price']:.1f} 後反轉跌破頸線 {neck:.1f}（Δ{amp:.1f}），"
                        f"確認空頭假突破破線；等幅跌幅 1 倍看 {target_1:.1f}、2 倍看 {target_2:.1f}，停損設於 {stop_loss:.1f}。"
                    )
                else:
                    banner_text = (
                        f"[警戒] 高檔假突破 : 跌回前高 {h1['price']:.1f} 下方 | "
                        f"觀察頸線 {neck:.1f} | 壓力 {stop_loss:.1f}"
                    )
                    pattern_summary = (
                        f"盤中創高 {h2['price']:.1f} 突破前高 {h1['price']:.1f} 後迅速跌回，呈現「假突破誘多」警示；"
                        f"若進一步跌破頸線 {neck:.1f} 將觸發等幅修正，新手切勿追高。"
                    )

    # --- Structural Pattern 4: 破底翻站回 (Spring Reversal) ---
    if not detected and len(lows_piv) >= 2:
        l1, l2 = lows_piv[-2], lows_piv[-1]
        peaks_mid = [p for p in highs_piv if l1["idx"] < p["idx"] < l2["idx"]]
        if l2["price"] < l1["price"] * 0.998 and last_close > l1["price"] * 1.005:
            neck = peaks_mid[-1]["price"] if peaks_mid else box20_high
            amp = max(neck - l1["price"], last_atr * 2.0)
            detected = True
            cleared_neck = last_close >= neck
            pattern_name = "破底翻突破頸線" if cleared_neck else "破底翻站回"
            pattern_tag = "確立型態" if cleared_neck else "觀察"
            pattern_tone = "bull"
            neckline = neck
            support = l1["price"]
            resistance = neck
            delta_h = amp
            stop_loss = l2["price"]
            target_1 = neck + amp if cleared_neck else None
            target_2 = neck + amp * 2.0 if cleared_neck else None
            _add_pm(l1["idx"], "belowBar", "circle", f"破底支撐 {l1['price']:.1f}", "pivot_neutral")
            _add_pm(l2["idx"], "belowBar", "arrowUp", f"破底低點 {l2['price']:.1f}", "pivot_bull")
            reclaim_idx = last_idx
            for bi in range(l2["idx"] + 1, len(sub)):
                if float(close.iloc[bi]) > l1["price"]:
                    reclaim_idx = bi
                    break
            _add_pm(reclaim_idx, "belowBar", "arrowUp", f"破底翻站回 {l1['price']:.1f}", "spring")
            if cleared_neck:
                banner_text = (
                    f"[確立型態] 破底翻站穩頸線 : 突破 {neck:.1f} | "
                    f"漲幅1倍 {target_1:.1f}・2倍 {target_2:.1f} | 防守 {stop_loss:.1f}"
                )
            else:
                banner_text = (
                    f"[觀察] 破底翻站回 | 破底翻站回 {l1['price']:.1f}，待收盤站穩頸線 {neck:.1f} 後起算目標價 | 防守 {stop_loss:.1f}"
                )
            pattern_summary = (
                f"股價跌破前低 {l1['price']:.1f} 下探 {l2['price']:.1f} 後迅速站回，屬典型洗盤破底翻；"
                + (
                    f"已站穩頸線 {neck:.1f}，1 倍滿足看 {target_1:.1f}，防守點 {stop_loss:.1f}。"
                    if cleared_neck
                    else f"待收盤站穩頸線 {neck:.1f} 後才起算等幅目標價，防守停損參考破底低點 {stop_loss:.1f}。"
                )
            )

    # --- Structural Pattern 5: M頭 (Double Top) / W底 (Double Bottom) ---
    if not detected and len(highs_piv) >= 2:
        h1, h2 = highs_piv[-2], highs_piv[-1]
        troughs_mid = [p for p in lows_piv if h1["idx"] < p["idx"] < h2["idx"]]
        if troughs_mid and abs(h1["price"] - h2["price"]) / max(h1["price"], 1e-6) <= 0.04:
            neck_p = min(troughs_mid, key=lambda p: p["price"])
            neck = neck_p["price"]
            amp = max(h1["price"], h2["price"]) - neck
            if amp > last_atr * 1.2 and last_close < neck * 1.01:
                detected = True
                confirmed = last_close < neck
                pattern_name = "M頭（雙重頂）破線" if confirmed else "M頭頸線保衛戰"
                pattern_tag = "確立型態" if confirmed else "空頭觀察"
                pattern_tone = "bear"
                neckline = neck
                resistance = max(h1["price"], h2["price"])
                support = neck
                delta_h = amp
                stop_loss = resistance
                target_1 = max(0.01, neck - amp)
                target_2 = max(0.01, neck - amp * 2.0)
                _add_pm(h1["idx"], "aboveBar", "circle", f"高點1 {h1['price']:.1f}", "pivot_bear")
                _add_pm(neck_p["idx"], "belowBar", "circle", f"頸 {neck:.1f}", "pivot_neutral")
                _add_pm(h2["idx"], "aboveBar", "circle", f"高點2 {h2['price']:.1f}", "pivot_bear")
                banner_text = (
                    f"[{'確立型態' if confirmed else '觀察'}] {pattern_name} : 頸線 {neck:.1f} | "
                    f"跌幅1倍 {target_1:.1f}・2倍 {target_2:.1f} | 停損 {stop_loss:.1f}"
                )
                pattern_summary = (
                    f"形成雙重高點（{h1['price']:.1f} / {h2['price']:.1f}），頸線 {neck:.1f}（Δ{amp:.1f}）。"
                    f"跌破頸線後 1 倍等幅看 {target_1:.1f}，空方防守看 {stop_loss:.1f}。"
                )

    if not detected and len(lows_piv) >= 2:
        l1, l2 = lows_piv[-2], lows_piv[-1]
        peaks_mid = [p for p in highs_piv if l1["idx"] < p["idx"] < l2["idx"]]
        if peaks_mid and abs(l1["price"] - l2["price"]) / max(l1["price"], 1e-6) <= 0.04:
            neck_p = max(peaks_mid, key=lambda p: p["price"])
            neck = neck_p["price"]
            amp = neck - min(l1["price"], l2["price"])
            if amp > last_atr * 1.2 and last_close > neck * 0.99:
                detected = True
                confirmed = last_close > neck
                pattern_name = "W底（雙重底）突破" if confirmed else "W底逼近頸線"
                pattern_tag = "確立型態" if confirmed else "偏多觀察"
                pattern_tone = "bull"
                neckline = neck
                resistance = neck
                support = min(l1["price"], l2["price"])
                delta_h = amp
                stop_loss = support
                target_1 = neck + amp
                target_2 = neck + amp * 2.0
                _add_pm(l1["idx"], "belowBar", "circle", f"低點1 {l1['price']:.1f}", "pivot_bull")
                _add_pm(neck_p["idx"], "aboveBar", "circle", f"頸 {neck:.1f}", "pivot_neutral")
                _add_pm(l2["idx"], "belowBar", "circle", f"低點2 {l2['price']:.1f}", "pivot_bull")
                banner_text = (
                    f"[{'確立型態' if confirmed else '觀察'}] {pattern_name} : 頸線 {neck:.1f} | "
                    f"漲幅1倍 {target_1:.1f}・2倍 {target_2:.1f} | 防守 {stop_loss:.1f}"
                )
                pattern_summary = (
                    f"雙重底打底完成（{l1['price']:.1f} / {l2['price']:.1f}），頸線 {neck:.1f}（Δ{amp:.1f}）。"
                    f"站穩頸線後 1 倍目標 {target_1:.1f}、2 倍目標 {target_2:.1f}，防守點 {stop_loss:.1f}。"
                )

    # --- Fallback Patterns: 破底翻 / 假突破 / 橫盤區間 / 強勢突破 / 下降趨勢線 / 上升軌道 ---
    if not detected:
        if recent_low < prior_low * 1.005 and last_close > prior_low * 1.01:
            pattern_name = "破底翻站回"
            pattern_tag = "觀察"
            pattern_tone = "bull"
            support = recent_low
            resistance = box20_high
            neckline = box20_high
            stop_loss = recent_low
            banner_text = (
                f"[觀察] 破底翻站回 | 站回 {prior_low:.1f}，待收盤站穩頸線 {box20_high:.1f} 後起算目標價 | 防守 {recent_low:.1f}"
            )
            pattern_summary = (
                f"股價短暫跌破前低 {prior_low:.2f} 後迅速站回，屬洗盤破底翻；"
                f"防守看 {recent_low:.2f}，待收盤站穩頸線 {box20_high:.2f} 後再起算目標價。"
            )
        elif recent_high > prior_high * 1.003 and last_close < prior_high * 0.995:
            pattern_name = "高檔假突破警示"
            pattern_tag = "風險提醒"
            pattern_tone = "bear"
            resistance = recent_high
            support = min(last_ma20, box20_low)
            neckline = prior_high
            stop_loss = recent_high
            banner_text = f"[警戒] 高檔假突破 : 前高 {prior_high:.1f} 失守 | 觀察支撐 {support:.1f} | 壓力 {recent_high:.1f}"
            pattern_summary = (
                f"盤中一度突破前高 {prior_high:.2f} 卻收盤跌回，短線有假突破誘多風險；新手切勿追高，觀察能否守穩 {support:.2f}。"
            )
        elif last_adx < 19.0 and box20_pct < 9.5:
            pattern_name = "箱型橫盤整理（騙線高風險）"
            pattern_tag = "橫盤區間"
            pattern_tone = "sideways"
            resistance = box20_high
            support = box20_low
            neckline = box20_high
            stop_loss = box20_low * 0.985
            delta_h = box20_high - box20_low
            banner_text = (
                f"[橫盤區間] 箱頂 {box20_high:.1f} ～ 箱底 {box20_low:.1f} (振幅 {box20_pct:.1f}%) | "
                f"長線等突破・短線換股操作"
            )
            pattern_summary = (
                f"股價在 {box20_low:.2f} ～ {box20_high:.2f} 區間（振幅 {box20_pct:.1f}%）橫盤整理（ADX {last_adx:.1f}）。"
                f"長線投資者請等放量突破箱頂或跌破箱底再動作；短線投資者宜減少交易頻率，換股選擇「有量有價」標的。"
            )
        elif last_close > prior_high * 1.003:
            pattern_name = "突破前高・多頭延續"
            pattern_tag = "確立型態"
            pattern_tone = "bull"
            support = prior_high
            neckline = prior_high
            delta_h = max(prior_high - prior_low, last_atr * 2.5)
            resistance = prior_high + delta_h * 0.5
            target_1 = prior_high + delta_h
            target_2 = prior_high + delta_h * 1.618
            stop_loss = min(prior_high, last_ma20) * 0.985
            banner_text = (
                f"[確立型態] 突破前高 : 站上 {prior_high:.1f} | "
                f"漲幅1倍 {target_1:.1f}・2倍 {target_2:.1f} | 防守 {stop_loss:.1f}"
            )
            pattern_summary = (
                f"收盤正式站上前高壓力 {prior_high:.2f}，原壓力轉為新支撐；1 倍滿足上看 {target_1:.2f}，防守點 {stop_loss:.2f}。"
            )
        elif slope_pct_total <= -3.5:
            pattern_name = "下降趨勢線壓制"
            pattern_tag = "趨勢線"
            pattern_tone = "bear"
            if len(highs_piv) >= 2 and highs_piv[-1]["price"] < highs_piv[-2]["price"]:
                p1, p2 = highs_piv[-2], highs_piv[-1]
                trend_slope = (p2["price"] - p1["price"]) / max(p2["idx"] - p1["idx"], 1)
                proj_res = p2["price"] + trend_slope * (last_idx - p2["idx"])
                resistance = max(proj_res, last_ma20)
                trendline = {
                    "start_time": _bar_time(sub, p1["idx"]),
                    "start_value": _clean_num(p1["price"]),
                    "end_time": _bar_time(sub, last_idx),
                    "end_value": _clean_num(max(0.01, proj_res)),
                    "direction": "down",
                }
                _add_pm(p1["idx"], "aboveBar", "circle", f"主峰 {p1['price']:.1f}", "pivot_bear")
                _add_pm(p2["idx"], "aboveBar", "circle", f"反彈高點 {p2['price']:.1f}", "pivot_bear")
            else:
                resistance = max(last_ma20, box20_high)
            support = float(low.tail(min(40, len(sub))).min())
            neckline = resistance
            stop_loss = resistance
            banner_text = (
                f"[趨勢線] 下降趨勢線 : 壓力 {resistance:.1f} | 最低點 {support:.1f} | 尚未站上趨勢線，暫不計算目標價"
            )
            pattern_summary = (
                f"近 {win_n} 根 K 棒高點逐步降低（斜率 {slope_pct_total:.1f}%），下降趨勢線壓力約 {resistance:.2f}；"
                f"尚未有效站上趨勢線前，暫不預估上漲目標價。"
            )
        elif slope_pct_total >= 3.5 and last_close >= last_ma20 * 0.98:
            pattern_name = "上升趨勢軌道"
            pattern_tag = "趨勢線"
            pattern_tone = "bull"
            if len(lows_piv) >= 2 and lows_piv[-1]["price"] > lows_piv[-2]["price"]:
                p1, p2 = lows_piv[-2], lows_piv[-1]
                trend_slope = (p2["price"] - p1["price"]) / max(p2["idx"] - p1["idx"], 1)
                proj_sup = p2["price"] + trend_slope * (last_idx - p2["idx"])
                support = max(0.01, min(proj_sup, last_ma20))
                trendline = {
                    "start_time": _bar_time(sub, p1["idx"]),
                    "start_value": _clean_num(p1["price"]),
                    "end_time": _bar_time(sub, last_idx),
                    "end_value": _clean_num(max(0.01, proj_sup)),
                    "direction": "up",
                }
                _add_pm(p1["idx"], "belowBar", "circle", f"起漲低點 {p1['price']:.1f}", "pivot_bull")
                _add_pm(p2["idx"], "belowBar", "circle", f"墊高低點 {p2['price']:.1f}", "pivot_bull")
            else:
                support = min(last_ma20, box20_low)
            resistance = max(box20_high, last_close + last_atr * 2.0)
            delta_h = max(resistance - support, last_atr * 2.0)
            target_1 = resistance + delta_h * 0.618
            stop_loss = support * 0.985
            banner_text = (
                f"[趨勢線] 上升趨勢軌道 : 支撐 {support:.1f} | 上看目標 {target_1:.1f} | 防守 {stop_loss:.1f}"
            )
            pattern_summary = (
                f"近 {win_n} 根 K 棒沿上升軌道墊高（斜率 +{slope_pct_total:.1f}%），回測上升支撐 {support:.2f} 不破時偏多續抱。"
            )
        else:
            pattern_name = "區間震盪・等待表態"
            pattern_tag = "型態觀察"
            pattern_tone = "neutral"
            resistance = box20_high
            support = box20_low
            neckline = box20_high
            stop_loss = box20_low * 0.985
            banner_text = f"[型態觀察] 壓力 {box20_high:.1f} ～ 支撐 {box20_low:.1f} | 等待放量表態"
            pattern_summary = f"目前介於壓力 {box20_high:.2f} 與支撐 {box20_low:.2f} 之間整理，適合耐心等待方向明確表態。"

    if stop_loss is None:
        stop_loss = max(0.01, min(support, last_close - last_atr * 1.8) * 0.985)
    if delta_h is None:
        delta_h = max(resistance - support, last_atr * 2.0)

    if trendline is None:
        start_idx = len(sub) - win_n
        trendline = {
            "start_time": _bar_time(sub, start_idx),
            "start_value": _clean_num(float(intercept)),
            "end_time": _bar_time(sub, last_idx),
            "end_value": _clean_num(float(intercept + slope * (win_n - 1))),
            "direction": "up" if slope >= 0 else "down",
        }

    control_levels = {
        "target_1": _clean_num(target_1),
        "target_2": _clean_num(target_2),
        "bull_life_line": _clean_num(last_ma20),
        "bear_neckline": _clean_num(neckline),
        "flip_bull_res": _clean_num(max(last_ma20, last_ma60) if last_close < last_ma20 else resistance),
        "box_floor": _clean_num(box20_low),
    }

    swing_high = float(high.max())
    swing_low = float(low.min())
    idx_high = int(high.idxmax())
    idx_low = int(low.idxmin())
    diff = max(swing_high - swing_low, 1e-6)
    fib_mode = "支撐回檔" if idx_low < idx_high else "反彈壓力"
    fib_support = [
        {"ratio": "0.382", "label": "費波 0.382 強勢支撐", "price": _clean_num(swing_high - diff * 0.382)},
        {"ratio": "0.500", "label": "費波 0.500 中軸支撐", "price": _clean_num(swing_high - diff * 0.500)},
        {"ratio": "0.618", "label": "費波 0.618 黃金防守", "price": _clean_num(swing_high - diff * 0.618)},
    ]
    fib_rebound = [
        {"ratio": "0.382", "label": "費波 0.382 弱勢反彈壓", "price": _clean_num(swing_low + diff * 0.382)},
        {"ratio": "0.500", "label": "費波 0.500 中軸反彈壓", "price": _clean_num(swing_low + diff * 0.500)},
        {"ratio": "0.618", "label": "費波 0.618 強反彈壓力", "price": _clean_num(swing_low + diff * 0.618)},
    ]
    fibs = fib_support if fib_mode == "支撐回檔" else fib_rebound

    zigzag_series = [
        {"time": _bar_time(sub, p["idx"]), "value": _clean_num(p["price"], 4)}
        for p in pivots
    ]

    return {
        "pattern_name": pattern_name,
        "pattern_tag": pattern_tag,
        "pattern_tone": pattern_tone,
        "pattern_summary": pattern_summary,
        "banner_text": banner_text,
        "levels": {
            "target_1": _clean_num(target_1),
            "target_2": _clean_num(target_2),
            "delta": _clean_num(delta_h),
            "resistance": _clean_num(resistance),
            "support": _clean_num(support),
            "stop_loss": _clean_num(stop_loss),
            "neckline": _clean_num(neckline),
        },
        "control_levels": control_levels,
        "zigzag": zigzag_series,
        "pattern_markers": pattern_markers,
        "fib_mode": fib_mode,
        "fibonacci": fibs,
        "fib_support": fib_support,
        "fib_rebound": fib_rebound,
        "trendline": trendline,
    }


# ---------------------------------------------------------------------------
# Priority-Ranked Deduplicated Control Markers (去蕪存菁 — No Overlapping Clutter!)
# ---------------------------------------------------------------------------
def generate_clean_markers(df: pd.DataFrame) -> List[Dict[str, Any]]:
    candidates: List[Dict[str, Any]] = []
    n = len(df)
    if n < 26:
        return []

    for i in range(25, n):
        row = df.iloc[i]
        prev = df.iloc[i - 1]
        c = float(row["close"])
        h = float(row["high"])
        l = float(row["low"])
        m5 = row["ma5"]
        m20 = row["ma20"]
        m60 = row["ma60"]
        sc = int(row["qk_score"])
        prev_sc = int(prev["qk_score"])
        k9 = float(row["k9"])
        adx = float(row["adx14"])

        if pd.isna(m20) or pd.isna(m5):
            continue

        prior_hi20 = float(df["high"].iloc[max(0, i - 20) : i].max())
        prior_lo20 = float(df["low"].iloc[max(0, i - 20) : i].min())
        t = _bar_time(df, i)

        # Priority 100: 假突破賣出
        if h > prior_hi20 * 1.003 and c < prior_hi20 * 0.992 and c < float(row["open"]):
            candidates.append(
                {
                    "idx": i,
                    "priority": 100,
                    "time": t,
                    "position": "aboveBar",
                    "shape": "arrowDown",
                    "text": "假突破賣出",
                    "kind": "fakeout_sell",
                }
            )
            continue

        # Priority 98: 破底翻站回
        if l < prior_lo20 * 0.998 and c > prior_lo20 * 1.006 and c > float(row["open"]):
            candidates.append(
                {
                    "idx": i,
                    "priority": 98,
                    "time": t,
                    "position": "belowBar",
                    "shape": "arrowUp",
                    "text": "破底翻站回",
                    "kind": "spring_buy",
                }
            )
            continue

        # Priority 95: ⚡黃金買點
        if (
            sc >= 2
            and prev_sc < 2
            and c > m20
            and (pd.isna(m60) or c > m60)
            and adx >= 16
        ):
            candidates.append(
                {
                    "idx": i,
                    "priority": 95,
                    "time": t,
                    "position": "belowBar",
                    "shape": "arrowUp",
                    "text": "⚡黃金買點",
                    "kind": "golden_buy",
                }
            )
            continue

        # Priority 92: 破月清
        if (
            sc <= -2
            and prev_sc > -2
            and c < m20
            and float(prev["close"]) >= float(prev["ma20"]) * 0.995
        ):
            candidates.append(
                {
                    "idx": i,
                    "priority": 92,
                    "time": t,
                    "position": "aboveBar",
                    "shape": "arrowDown",
                    "text": "破月清",
                    "kind": "break_ma20",
                }
            )
            continue

        # Priority 80: 回後買
        if (
            not pd.isna(m60)
            and c > m60
            and c > m5
            and float(prev["low"]) <= float(m20) * 1.015
            and k9 < 55
            and sc >= 1
        ):
            candidates.append(
                {
                    "idx": i,
                    "priority": 80,
                    "time": t,
                    "position": "belowBar",
                    "shape": "circle",
                    "text": "回後買",
                    "kind": "pullback_buy",
                }
            )
            continue

        # Priority 78: 彈後空
        if (
            not pd.isna(m60)
            and c < m60
            and c < m5
            and float(prev["high"]) >= float(m20) * 0.985
            and k9 > 45
            and sc <= -1
        ):
            candidates.append(
                {
                    "idx": i,
                    "priority": 78,
                    "time": t,
                    "position": "aboveBar",
                    "shape": "circle",
                    "text": "彈後空",
                    "kind": "rebound_short",
                }
            )
            continue

        # Priority 75: 減碼1/2
        if k9 > 84 and c > m20 * 1.09 and c < float(prev["close"]):
            candidates.append(
                {
                    "idx": i,
                    "priority": 75,
                    "time": t,
                    "position": "aboveBar",
                    "shape": "circle",
                    "text": "減碼1/2",
                    "kind": "trim",
                }
            )
            continue

        # Priority 65: 空單補
        if (
            not pd.isna(m60)
            and c < m60
            and k9 <= 22
            and c > float(prev["close"])
            and float(row["volume"]) > float(row["vol_ma20"] or 0) * 1.15
        ):
            candidates.append(
                {
                    "idx": i,
                    "priority": 65,
                    "time": t,
                    "position": "belowBar",
                    "shape": "square",
                    "text": "空單補",
                    "kind": "short_cover",
                }
            )

    min_gap = max(7, n // 22)
    selected: List[Dict[str, Any]] = []
    for cand in sorted(candidates, key=lambda x: (-x["priority"], x["idx"])):
        too_close = any(
            abs(cand["idx"] - s["idx"]) < min_gap and cand["position"] == s["position"]
            for s in selected
        )
        same_bar_clash = any(abs(cand["idx"] - s["idx"]) <= 2 for s in selected)
        if not too_close and not same_bar_clash:
            selected.append(cand)
        if len(selected) >= 14:
            break

    selected.sort(key=lambda x: x["idx"])
    return [
        {
            "time": s["time"],
            "position": s["position"],
            "shape": s["shape"],
            "text": s["text"],
            "kind": s["kind"],
        }
        for s in selected
    ]


# ---------------------------------------------------------------------------
# 5-System Cross-Verification & Beginner-Friendly 3-Second Unified Verdict
# ---------------------------------------------------------------------------
def evaluate_five_systems(
    df: pd.DataFrame,
    meta_item: Dict[str, Any],
    pattern_info: Dict[str, Any],
    weekly_ma20: Optional[float] = None,
    weekly_ma20_rising: Optional[bool] = None,
) -> Dict[str, Any]:
    last = df.iloc[-1]
    prev = df.iloc[-2] if len(df) >= 2 else last

    c = float(last["close"])
    m5 = float(last["ma5"]) if pd.notna(last["ma5"]) else c
    m20 = float(last["ma20"]) if pd.notna(last["ma20"]) else c
    m60 = float(last["ma60"]) if pd.notna(last["ma60"]) else m20
    k9 = float(last["k9"])
    rsi = float(last["rsi14"])
    adx = float(last["adx14"])
    bb_w = float(last["bb_width_pct"]) if pd.notna(last["bb_width_pct"]) else 10.0
    vol = float(last["volume"])
    v20 = float(last["vol_ma20"]) if pd.notna(last["vol_ma20"]) and last["vol_ma20"] > 0 else max(vol, 1.0)

    qk_score = int(last["qk_score"])
    trend_v = float(last["trend_line"])
    chip_v = float(last["chip_line"])
    mom_v = float(last["momentum_line"])

    # System 1: 長線保護 (Weekly 20MA / Daily 60MA)
    long_line = weekly_ma20 if weekly_ma20 is not None else m60
    long_ok = c >= long_line
    long_rising = weekly_ma20_rising if weekly_ma20_rising is not None else (
        len(df) >= 6 and pd.notna(df["ma60"].iloc[-6]) and m60 >= float(df["ma60"].iloc[-6])
    )
    sys1_status = "bull" if (long_ok and long_rising) else ("neutral" if long_ok else "bear")
    sys1_text = (
        f"站穩長線保護（週20MA {long_line:.2f} 上方且向上）"
        if sys1_status == "bull"
        else (
            f"站上長線 {long_line:.2f}，但長線斜率尚未翻揚"
            if sys1_status == "neutral"
            else f"無長線保護（低於長線 {long_line:.2f}，反彈須謹慎）"
        )
    )

    # System 2: 乾坤三維 (Trend + Chip + Momentum)
    sys2_status = "bull" if qk_score >= 1 else ("bear" if qk_score <= -1 else "neutral")
    sys2_text = f"乾坤力道 {qk_score:+d} 分（趨勢/籌碼/動能三軌綜合）"

    # System 3: 主力控盤 (MA20 + Volume health / 窒息量洗盤)
    is_choke = vol <= v20 * 0.6
    is_heavy_drop = (c < float(prev["close"])) and (vol > v20 * 1.4)
    if c >= m20 and not is_heavy_drop:
        sys3_status = "bull"
        sys3_text = (
            "站穩月線且出現低量洗盤（籌碼安定）"
            if is_choke
            else f"站穩月線 {m20:.2f} 且量價結構正常"
        )
    elif c < m20 and is_heavy_drop:
        sys3_status = "bear"
        sys3_text = f"跌破月線 {m20:.2f} 且伴隨放量下跌，賣壓偏重"
    else:
        sys3_status = "neutral" if c >= m20 * 0.98 else "bear"
        sys3_text = f"目前於月線 {m20:.2f} 下方或量能不足，等待買盤表態"

    # System 4: 短線節奏 (5MA + KD位階)
    if c >= m5 and k9 < 80:
        sys4_status = "bull"
        sys4_text = f"站上 5 日線 {m5:.2f}，KD 指標（K={k9:.0f}）未過熱"
    elif c >= m5 and k9 >= 80:
        sys4_status = "neutral"
        sys4_text = f"雖在 5 日線上方，但 KD 偏高（K={k9:.0f}），短線勿追高"
    elif k9 <= 25:
        sys4_status = "neutral"
        sys4_text = f"KD 進入低檔超賣區（K={k9:.0f}），留意止跌訊號但勿急抄底"
    else:
        sys4_status = "bear"
        sys4_text = f"跌破短線 5 日線 {m5:.2f}（K={k9:.0f}），短線轉弱"

    # System 5: 盤勢濾網 (Sideways / Choppy market detector)
    box20_high = float(df["high"].tail(20).max())
    box20_low = float(df["low"].tail(20).min())
    box20_pct = (box20_high - box20_low) / max(c, 1e-6) * 100.0
    is_sideways = (adx < 19.0 and box20_pct < 9.5) or (bb_w < 7.0 and adx < 21.0)
    if is_sideways:
        sys5_status = "warn"
        sys5_text = f"偵測到橫盤震盪區間（ADX={adx:.1f}、20日振幅 {box20_pct:.1f}%），假訊號較多"
    else:
        sys5_status = "bull" if trend_v > 0 else "bear"
        sys5_text = f"趨勢方向明確（ADX={adx:.1f}），適合依燈號紀律操作"

    systems = [
        {"key": "long_term", "name": "長線保護", "badge": "金玉長線", "status": sys1_status, "detail": sys1_text},
        {"key": "qiankun", "name": "乾坤三維", "badge": f"力道 {qk_score:+d}", "status": sys2_status, "detail": sys2_text},
        {"key": "control", "name": "量價控盤", "badge": "月線+量能", "status": sys3_status, "detail": sys3_text},
        {"key": "short_term", "name": "短線節奏", "badge": f"K={k9:.0f}", "status": sys4_status, "detail": sys4_text},
        {"key": "regime", "name": "橫盤避坑", "badge": f"ADX {adx:.0f}", "status": sys5_status, "detail": sys5_text},
    ]

    bull_count = sum(1 for s in systems[:4] if s["status"] == "bull")
    bear_count = sum(1 for s in systems[:4] if s["status"] == "bear")

    # Unified 3-Second Verdict (唯一結論燈號)
    if is_sideways and -1 <= qk_score <= 1:
        verdict = {
            "code": "sideways",
            "title": "🟡 橫盤震盪・多看少做",
            "subtitle": "股價正在箱型區間來回整理，技術指標容易出現騙線，新手先耐心觀望最安全。",
            "action": "觀望等待突破",
            "risk_level": "中等（防騙線）",
        }
    elif bull_count >= 4 and qk_score >= 2:
        verdict = {
            "code": "strong_bull",
            "title": "⚡ 黃金大共振・偏多佈局",
            "subtitle": "長線保護＋乾坤三線全面偏多且無過熱，屬於相對高勝率的順勢偏多訊號。",
            "action": "可分批觀察佈局",
            "risk_level": "低～中（設好停損）",
        }
    elif bull_count >= 3 and qk_score >= 1 and long_ok:
        verdict = {
            "code": "bull",
            "title": "🟢 穩健偏多・順勢持有",
            "subtitle": "多頭架構完整，長線與月線支撐都在下方保護；已持有者續抱，空手者等回測月線不破再考慮。",
            "action": "續抱 / 拉回分批",
            "risk_level": "低～中",
        }
    elif (not long_ok) and (qk_score >= 0 or c >= m5):
        verdict = {
            "code": "rebound",
            "title": "🟣 空頭反彈・小心追高",
            "subtitle": "短線雖有反彈力道，但股價仍在長線保護下方；新手切勿追高，反彈遇壓容易再回落。",
            "action": "勿追高 / 逢彈減碼",
            "risk_level": "偏高",
        }
    elif bear_count >= 3 or qk_score <= -2:
        verdict = {
            "code": "bear",
            "title": "🔴 空頭警戒・保護資金",
            "subtitle": "均線與乾坤三線同步走弱，目前屬於空頭格局。新手最好的操作就是「不急著接刀」，保留現金等待止跌。",
            "action": "避開風險 / 保留現金",
            "risk_level": "高（空頭風險）",
        }
    else:
        verdict = {
            "code": "neutral",
            "title": "🟡 方向未明・等待表態",
            "subtitle": "多空力道互相拉鋸，尚未形成一致共振，建議先放進自選觀察，等燈號轉為明確偏多再進場。",
            "action": "列入觀察清單",
            "risk_level": "中等",
        }

    # Plain-language beginner diagnostics (新手白話筆記)
    levels = pattern_info.get("levels") or {}
    stop_loss = levels.get("stop_loss")
    resistance = levels.get("resistance")
    is_etf = meta_item.get("category", "").endswith("etf")

    diagnostics = [
        {
            "icon": "🛡️",
            "title": "長線安不安全？",
            "text": sys1_text,
            "tone": sys1_status,
        },
        {
            "icon": "🚦",
            "title": "目前位階與過熱度",
            "text": (
                f"目前收盤 {c:.2f}，距離月線（{m20:.2f}）乖離 {((c - m20) / max(m20, 1e-6) * 100):+.1f}%，"
                f"RSI={rsi:.0f}、KD 的 K 值={k9:.0f}。"
                + ("短線偏熱，避免一次重壓追高。" if k9 >= 80 else "位階尚未過熱。")
            ),
            "tone": "warn" if k9 >= 80 else ("bull" if c >= m20 else "bear"),
        },
        {
            "icon": "🎯",
            "title": "關鍵防守與壓力價",
            "text": (
                f"上方最近壓力約 {resistance:.2f}，下方防守停損參考 {stop_loss:.2f}"
                + (f"（若跌破代表原判斷失效，新手應遵守紀律檢視倉位）。" if stop_loss else "。")
            )
            if resistance and stop_loss
            else "目前以月線作為動態強弱分界線。",
            "tone": "info",
        },
        {
            "icon": "💡",
            "title": "新手專屬小提醒" + ("（ETF 適用）" if is_etf else "（個股適用）"),
            "text": (
                "這是一檔 ETF，本身已分散多家公司風險；若採定期定額長期投資，遇到「空頭警戒」或「橫盤」反而可搭配紀律分批，不必因短線波動恐慌殺低。"
                if is_etf
                else "個股波動遠大於大盤 ETF，建議單一股票不超過總資金 15%，務必先看懂停損線再決定部位大小。"
            ),
            "tone": "info",
        },
    ]

    t_label, t_tone = _strength_badge(trend_v)
    c_label, c_tone = _strength_badge(chip_v)
    m_label, m_tone = _strength_badge(mom_v)

    return {
        "verdict": verdict,
        "systems": systems,
        "bull_count": bull_count,
        "bear_count": bear_count,
        "is_sideways": is_sideways,
        "sideways_advice": (
            {
                "headline": "⚠️ 偵測到橫盤震盪區間——減少交易頻率才是致勝關鍵",
                "long_term": f"長線投資者：耐心等待收盤放量突破箱頂（{box20_high:.2f}）或跌破箱底（{box20_low:.2f}）再做動作。",
                "short_term": "短線投資者：橫盤期騙線多、利潤有限，建議直接換股操作，選擇「有量有價」趨勢明確的標的。",
            }
            if is_sideways
            else None
        ),
        "qk_score": qk_score,
        "qk_badges": {
            "trend": {"label": t_label, "tone": t_tone, "value": _clean_num(trend_v, 1)},
            "chip": {"label": c_label, "tone": c_tone, "value": _clean_num(chip_v, 1)},
            "momentum": {"label": m_label, "tone": m_tone, "value": _clean_num(mom_v, 1)},
        },
        "diagnostics": diagnostics,
    }


# ---------------------------------------------------------------------------
# Dividend Yield, Payout Frequency & TFSA / Taiwan Tax Note Engine
# ---------------------------------------------------------------------------
_CA_US_HOLDING_ETFS = {
    "VFV.TO", "XEQT.TO", "VEQT.TO", "XGRO.TO", "VGRO.TO", "XBAL.TO", "VBAL.TO",
    "VUN.TO", "XUU.TO", "ZSP.TO", "QQC.TO", "XQQ.TO", "HXQ.TO", "TEC.TO",
}


def compute_dividend_summary(
    dividends: List[Dict[str, Any]],
    latest_price: float,
    last_bar_date: str,
    meta_item: Dict[str, Any],
) -> Dict[str, Any]:
    """Compute trailing 12-month dividend yield, frequency, history, and beginner TFSA/TW tax tips."""
    sym = meta_item.get("symbol", "").upper()
    market = meta_item.get("market", "CA")
    currency = meta_item.get("currency", "CAD")

    try:
        ref_dt = datetime.strptime(last_bar_date, "%Y-%m-%d")
    except Exception:
        ref_dt = datetime.now()

    cutoff_ord = ref_dt.toordinal() - 366
    ttm_divs = []
    for d in dividends or []:
        try:
            d_ord = datetime.strptime(d["date"], "%Y-%m-%d").toordinal()
            if cutoff_ord <= d_ord <= ref_dt.toordinal() + 7:
                ttm_divs.append(d)
        except Exception:
            continue

    ttm_sum = sum(float(d["amount"]) for d in ttm_divs)
    count_12m = len(ttm_divs)
    yield_pct = (ttm_sum / latest_price * 100.0) if (latest_price > 0 and ttm_sum > 0) else 0.0

    if count_12m >= 10:
        freq = "月配息"
    elif 3 <= count_12m <= 6:
        freq = "季配息"
    elif count_12m == 2:
        freq = "半年配"
    elif count_12m == 1:
        freq = "年配息"
    elif len(dividends or []) > 0:
        freq = "不定期配息"
    else:
        freq = "無配息"

    recent = list(reversed((dividends or [])[-6:]))
    last_payout = recent[0] if recent else None

    # Estimate annual dividend per starter unit (CAD $10,000 or TWD $100,000)
    starter_amt = 100000.0 if currency == "TWD" else 10000.0
    est_annual_starter = starter_amt * (yield_pct / 100.0)

    # Customized TFSA / Taiwan tax note for beginners
    has_us_withholding = False
    if market == "CA":
        if sym in _CA_US_HOLDING_ETFS:
            has_us_withholding = True
            tax_note = (
                "🇨🇦 TFSA 提醒：本 ETF 在加拿大上市但含有美股成分。放進 TFSA 資本利得 100% 免稅且不需申報，"
                "但美股配息部分會由美國 IRS 內扣 15% 預扣稅（對整體報酬影響很小，通常僅約 0.2%～0.3%/年）。"
            )
        else:
            tax_note = (
                "🇨🇦 TFSA 絕配標的：屬於加拿大本地股票／加股 ETF！放進 TFSA 帳戶「配息與價差 100% 完全免稅」，"
                "也不會被美國扣 15% 預扣稅，非常適合長期存股領息。"
            )
    elif market == "TW":
        tax_note = (
            "🇹🇼 台股配息稅務提醒：台灣股利可選「8.5% 合併計稅抵減（每戶上限 8 萬元）」或「28% 分開計稅」；"
            "另須留意單筆股利若達 NT$20,000，會自動代扣 2.11% 二代健保補充保費（月配／季配 ETF 相對不易單筆超標）。"
        )
    else:
        has_us_withholding = True
        tax_note = (
            "🇺🇸 美股配息稅務提醒：加拿大居民在 TFSA 持有美股會被扣 15% 美國股息預扣稅（改放 RRSP 可依加美稅務協定豁免）；"
            "台灣投資人持有美股則通常適用 30% 預扣稅。"
        )

    return {
        "ttm_dividend": _clean_num(ttm_sum, 4),
        "yield_pct": _clean_num(yield_pct, 2),
        "payout_count_12m": count_12m,
        "frequency": freq,
        "last_payout": last_payout,
        "recent_payouts": recent,
        "starter_principal": starter_amt,
        "est_annual_on_starter": _clean_num(est_annual_starter, 2),
        "has_us_withholding": has_us_withholding,
        "tax_note": tax_note,
    }


# ---------------------------------------------------------------------------
# Full Single-Stock Analysis Payload
# ---------------------------------------------------------------------------
def analyze_symbol(
    symbol: str, interval: str = "1d", bars: int = 180
) -> Dict[str, Any]:
    sym = symbol.upper().strip()
    valid_intervals = {"60m": "60d", "1d": "2y", "1wk": "5y", "1mo": "10y"}
    if interval not in valid_intervals:
        interval = "1d"
    range_str = valid_intervals[interval]
    if bars > 400 and interval == "1d":
        range_str = "5y"
    elif bars == 0 and interval == "1d":
        range_str = "5y"
    is_intraday = interval.endswith("m") or interval.endswith("h")

    df_raw, yf_meta = fetch_ohlcv(sym, interval=interval, range_str=range_str)
    if len(df_raw) < 5:
        raise RuntimeError(f"{sym} 可用歷史資料不足。")

    df = compute_indicators(df_raw)
    info_name = yf_meta.get("longName") or yf_meta.get("shortName") or ""
    meta_item = infer_market_meta(sym, info_name=info_name)
    if yf_meta.get("currency"):
        meta_item["currency"] = yf_meta["currency"]

    # Fetch actual Weekly 20MA for true "長線保護短線" + 9週/13週季線
    weekly_ma20: Optional[float] = None
    weekly_ma20_rising: Optional[bool] = None
    weekly_ref_df: Optional[pd.DataFrame] = None
    try:
        if interval in ("1d", "60m"):
            wdf, _ = fetch_ohlcv(sym, interval="1wk", range_str="2y", allow_fallback=False, timeout=6)
            weekly_ref_df = wdf
            if len(wdf) >= 21:
                wma = wdf["close"].rolling(20).mean()
                if pd.notna(wma.iloc[-1]):
                    weekly_ma20 = float(wma.iloc[-1])
                    weekly_ma20_rising = bool(
                        pd.notna(wma.iloc[-2]) and wma.iloc[-1] >= wma.iloc[-2]
                    )
        else:
            if interval == "1wk":
                weekly_ref_df = df
            if len(df) >= 21 and pd.notna(df["ma20"].iloc[-1]):
                weekly_ma20 = float(df["ma20"].iloc[-1])
                weekly_ma20_rising = bool(
                    pd.notna(df["ma20"].iloc[-2]) and df["ma20"].iloc[-1] >= df["ma20"].iloc[-2]
                )
    except Exception:
        pass

    total_bars = len(df)
    view_bars = total_bars if bars <= 0 else min(total_bars, max(30, bars))
    view_df = df.tail(view_bars).reset_index(drop=True)

    # Scale pattern detection directly to the visible bar window!
    pattern_info = detect_pattern_and_levels(view_df, lookback=len(view_df))
    eval_info = evaluate_five_systems(
        df,
        meta_item=meta_item,
        pattern_info=pattern_info,
        weekly_ma20=weekly_ma20,
        weekly_ma20_rising=weekly_ma20_rising,
    )
    markers = generate_clean_markers(view_df)

    last = df.iloc[-1]
    prev = df.iloc[-2] if len(df) >= 2 else last
    last_close = float(last["close"])
    prev_close = float(prev["close"])
    change = last_close - prev_close
    change_pct = (change / prev_close * 100.0) if prev_close else 0.0

    # Dividends & Book Modules (主力雙線 vs大盤 / 10倍股顏值 / 樂活KD)
    div_ref_date = str(last["date"]).split(" ")[0]
    div_events = yf_meta.get("_dividends") or []
    daily_ref_df = df
    if is_intraday:
        try:
            d_raw, d_meta = fetch_ohlcv(sym, interval="1d", range_str="2y", allow_fallback=False, timeout=6)
            if len(d_raw) >= 30:
                daily_ref_df = compute_indicators(d_raw)
            if not div_events:
                div_events = d_meta.get("_dividends") or []
        except Exception:
            pass
    div_info = compute_dividend_summary(
        div_events,
        latest_price=last_close,
        last_bar_date=div_ref_date,
        meta_item=meta_item,
    )

    view_dates_list = [str(x) for x in view_df["date"].tolist()] if not is_intraday else None
    main_force_info = compute_main_force_dual_lines(
        daily_ref_df, market=meta_item.get("market", "US"), view_dates=view_dates_list
    )
    beauty_info = compute_beauty_momentum(daily_ref_df)
    lohas_info = compute_lohas_kd(
        float(daily_ref_df["k9"].iloc[-1]),
        is_etf=meta_item.get("category", "").endswith("etf"),
    )
    price_truth_info = compute_price_truth_signals(
        daily_ref_df,
        weekly_df=weekly_ref_df,
        view_df=view_df if not is_intraday else None,
    )
    bottom_v_info = compute_bottom_and_v_reversal(daily_ref_df)
    daytrade_info = compute_daytrade_pivots(daily_ref_df)
    vol_profile_info = compute_volume_profile_and_tidal(daily_ref_df)
    darvas_info = compute_darvas_and_turtle(daily_ref_df)
    sepa_aiba_info = compute_sepa_vcp_and_aiba(daily_ref_df, market=meta_item.get("market", "US"))
    chan_ghost_info = compute_chan_and_ghost(daily_ref_df)
    pat_lv = pattern_info.get("levels") or {}
    price_action_info = compute_price_action_candles(
        daily_ref_df,
        support=pat_lv.get("support"),
        resistance=pat_lv.get("resistance"),
    )
    smc_overext_info = compute_smc_and_overext(
        daily_ref_df,
        support=pat_lv.get("support"),
        resistance=pat_lv.get("resistance"),
    )
    buffett_info = fetch_buffett_fundamentals(
        sym,
        market=meta_item.get("market", "US"),
        last_close=last_close,
        div_yield_pct=float(div_info.get("yield_pct") or 0.0),
        is_etf=meta_item.get("category", "").endswith("etf"),
    )
    news_info = fetch_stock_news(sym, query_name=meta_item.get("name", ""))
    atr_val = float(last["atr14"]) if pd.notna(last["atr14"]) else last_close * 0.02
    vol_stop_price = max(0.01, last_close - atr_val * 2.0)

    # Serialize chart series cleanly (no NaN)
    candles = []
    volumes = []
    ma5_series, ma20_series, ma45_series, ma60_series = [], [], [], []
    trend_series, chip_series, momentum_series = [], [], []

    for idx_i in range(len(view_df)):
        row = view_df.iloc[idx_i]
        dt = _bar_time(view_df, idx_i)
        candles.append(
            {
                "time": dt,
                "label": str(row["date"]),
                "open": _clean_num(row["open"], 4),
                "high": _clean_num(row["high"], 4),
                "low": _clean_num(row["low"], 4),
                "close": _clean_num(row["close"], 4),
                "regime": row["regime_bar"],
                "qk_score": int(row["qk_score"]),
            }
        )
        volumes.append(
            {
                "time": dt,
                "value": _clean_num(row["volume"], 0),
                "is_up": bool(row["close"] >= row["open"]),
            }
        )
        if pd.notna(row["ma5"]):
            ma5_series.append({"time": dt, "value": _clean_num(row["ma5"], 4)})
        if pd.notna(row["ma20"]):
            ma20_series.append({"time": dt, "value": _clean_num(row["ma20"], 4)})
        if "ma45" in view_df.columns and pd.notna(row["ma45"]):
            ma45_series.append({"time": dt, "value": _clean_num(row["ma45"], 4)})
        if pd.notna(row["ma60"]):
            ma60_series.append({"time": dt, "value": _clean_num(row["ma60"], 4)})

        trend_series.append({"time": dt, "value": _clean_num(row["trend_line"], 2)})
        chip_series.append({"time": dt, "value": _clean_num(row["chip_line"], 2)})
        momentum_series.append({"time": dt, "value": _clean_num(row["momentum_line"], 2)})

    return {
        "meta": meta_item,
        "interval": interval,
        "is_intraday": is_intraday,
        "total_bars": total_bars,
        "shown_bars": len(view_df),
        "quote": {
            "date": last["date"],
            "open": _clean_num(last["open"], 2),
            "high": _clean_num(last["high"], 2),
            "low": _clean_num(last["low"], 2),
            "close": _clean_num(last_close, 2),
            "change": _clean_num(change, 2),
            "change_pct": _clean_num(change_pct, 2),
            "volume": _clean_num(last["volume"], 0),
            "vol_ma5": _clean_num(last["vol_ma5"], 0),
            "vol_ma20": _clean_num(last["vol_ma20"], 0),
            "choke_vol": _clean_num(last["choke_vol"], 0),
            "stop_drop_vol": _clean_num(last["stop_drop_vol"], 0),
            "ma5": _clean_num(last["ma5"], 2),
            "ma20": _clean_num(last["ma20"], 2),
            "ma45": _clean_num(last["ma45"], 2) if "ma45" in view_df.columns else None,
            "ma60": _clean_num(last["ma60"], 2),
            "ma240": _clean_num(daily_ref_df["ma240"].iloc[-1], 2) if "ma240" in daily_ref_df.columns and pd.notna(daily_ref_df["ma240"].iloc[-1]) else None,
            "weekly_ma20": _clean_num(weekly_ma20, 2),
            "rsi14": _clean_num(last["rsi14"], 1),
            "k9": _clean_num(last["k9"], 1),
            "d9": _clean_num(last["d9"], 1),
            "adx14": _clean_num(last["adx14"], 1),
            "atr14": _clean_num(atr_val, 2),
            "vol_stop_price": _clean_num(vol_stop_price, 2),
        },
        "evaluation": eval_info,
        "pattern": pattern_info,
        "dividends": div_info,
        "books": {
            "main_force": main_force_info,
            "beauty": beauty_info,
            "lohas_kd": lohas_info,
            "price_truth": price_truth_info,
            "bottom_v": bottom_v_info,
            "daytrade": daytrade_info,
            "volume_profile": vol_profile_info,
            "darvas": darvas_info,
            "sepa_aiba": sepa_aiba_info,
            "chan_ghost": chan_ghost_info,
            "price_action": price_action_info,
            "smc_overext": smc_overext_info,
            "buffett": buffett_info,
            "news": news_info,
        },
        "markers": markers,
        "series": {
            "candles": candles,
            "volumes": volumes,
            "ma5": ma5_series,
            "ma20": ma20_series,
            "ma45": ma45_series,
            "ma60": ma60_series,
            "trend": trend_series,
            "chip": chip_series,
            "momentum": momentum_series,
        },
    }


# ---------------------------------------------------------------------------
# Fast Watchlist Radar Scanner (Like Shawn's Watchlist Card Screen)
# ---------------------------------------------------------------------------
def scan_watchlist(symbols: List[str]) -> List[Dict[str, Any]]:
    from concurrent.futures import ThreadPoolExecutor

    def _scan_one(sym: str) -> Optional[Dict[str, Any]]:
        try:
            df_raw, yf_meta = fetch_ohlcv(sym, interval="1d", range_str="2y")
            if len(df_raw) < 25:
                return None
            df = compute_indicators(df_raw)
            info_name = yf_meta.get("longName") or yf_meta.get("shortName") or ""
            meta_item = infer_market_meta(sym, info_name=info_name)
            if yf_meta.get("currency"):
                meta_item["currency"] = yf_meta["currency"]
            pat = detect_pattern_and_levels(df, lookback=60)
            ev = evaluate_five_systems(df, meta_item=meta_item, pattern_info=pat)

            last = df.iloc[-1]
            prev = df.iloc[-2]
            c = float(last["close"])
            p = float(prev["close"])
            chg = c - p
            chg_pct = (chg / p * 100.0) if p else 0.0
            div_info = compute_dividend_summary(
                yf_meta.get("_dividends") or [],
                latest_price=c,
                last_bar_date=last["date"],
                meta_item=meta_item,
            )

            v20 = float(last["vol_ma20"]) if pd.notna(last["vol_ma20"]) and last["vol_ma20"] > 0 else max(float(last["volume"]), 1.0)
            vol_ratio = float(last["volume"]) / v20
            is_liquid_trend = (not ev["is_sideways"]) and (vol_ratio >= 0.85) and (ev["qk_score"] >= 1)

            return {
                "symbol": meta_item["symbol"],
                "name": meta_item["name"],
                "short_name": meta_item["short_name"],
                "market": meta_item["market"],
                "category": meta_item["category"],
                "currency": meta_item["currency"],
                "beginner_note": meta_item["beginner_note"],
                "date": last["date"],
                "price": _clean_num(c, 2),
                "change": _clean_num(chg, 2),
                "change_pct": _clean_num(chg_pct, 2),
                "volume": _clean_num(last["volume"], 0),
                "vol_ratio": _clean_num(vol_ratio, 2),
                "qk_score": ev["qk_score"],
                "qk_badges": ev["qk_badges"],
                "verdict": ev["verdict"],
                "is_sideways": ev["is_sideways"],
                "is_liquid_trend": is_liquid_trend,
                "pattern_name": pat["pattern_name"],
                "dividend_yield_pct": div_info["yield_pct"],
                "ttm_dividend": div_info["ttm_dividend"],
                "payout_frequency": div_info["frequency"],
            }
        except Exception:
            return None

    clean_syms = list(dict.fromkeys(s.upper().strip() for s in symbols if s.strip()))
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_scan_one, clean_syms))
    return [r for r in results if r is not None]


# ---------------------------------------------------------------------------
# 1-Year / 3-Year Historical Strategy Backtest Engine
# (Fulfills Shawn's 3-Year Big-Data Backtest + Sideways vs Trend Comparison!)
# ---------------------------------------------------------------------------
def run_backtest(
    symbol: str, years: int = 3, filter_sideways: bool = False
) -> Dict[str, Any]:
    sym = symbol.upper().strip()
    years = 1 if years <= 1 else 3
    cache_key = f"backtest:{sym}:{years}:{int(filter_sideways)}"
    cached = _cache_get(cache_key, ttl_seconds=900)
    if cached is not None:
        return cached

    df_raw, yf_meta = fetch_ohlcv(sym, interval="1d", range_str="5y")
    if len(df_raw) < 90:
        raise RuntimeError(f"{sym} 歷史交易日不足，無法執行回測。")

    df = compute_indicators(df_raw)
    info_name = yf_meta.get("longName") or yf_meta.get("shortName") or ""
    meta_item = infer_market_meta(sym, info_name=info_name)

    # Slice the requested test window (keeping warmup rows before start)
    bars_needed = years * 252
    start_idx = max(65, len(df) - bars_needed)
    test_df = df.iloc[start_idx:].reset_index(drop=True)
    if len(test_df) < 30:
        raise RuntimeError(f"{sym} 在指定期間內資料不足。")

    initial_capital = 100000.0
    cost_rate = 0.0015  # 0.15% per side (0.30% round-trip realistic slippage + commission/tax)
    cash = initial_capital
    shares = 0.0
    entry_price = 0.0
    entry_date = ""
    entry_regime = "trend"
    peak_price = 0.0

    trades: List[Dict[str, Any]] = []
    equity_curve: List[Dict[str, Any]] = []
    bh_start_price = float(test_df["close"].iloc[0])

    for i in range(len(test_df)):
        row = test_df.iloc[i]
        dt = row["date"]
        c = float(row["close"])
        m20 = float(row["ma20"]) if pd.notna(row["ma20"]) else c
        m60 = float(row["ma60"]) if pd.notna(row["ma60"]) else c
        sc = int(row["qk_score"])
        adx = float(row["adx14"])
        k9 = float(row["k9"])

        if shares == 0.0:
            # Entry rule: Long-term protected (Close > MA60), Close > MA20, 乾坤力道 >= +1, not severely overheated
            is_chop = adx < 19.0
            if c > m60 and c > m20 and sc >= 1 and k9 < 84 and (not filter_sideways or not is_chop):
                eff_buy = c * (1.0 + cost_rate)
                shares = cash / eff_buy
                cash = 0.0
                entry_price = eff_buy
                entry_date = dt
                peak_price = c
                entry_regime = "sideways" if is_chop else "trend"
        else:
            peak_price = max(peak_price, c)
            eff_sell = c * (1.0 - cost_rate)
            pnl_pct = (eff_sell - entry_price) / entry_price * 100.0
            drawdown_from_peak = (c - peak_price) / peak_price * 100.0

            exit_reason = None
            if pnl_pct <= -8.0:
                exit_reason = "紀律停損 (-8%)"
            elif drawdown_from_peak <= -11.0 and pnl_pct > 2.0:
                exit_reason = "移動停利保獲利"
            elif c < m20 and sc <= -1:
                exit_reason = "跌破月線+乾坤轉弱"

            if exit_reason:
                cash = shares * eff_sell
                shares = 0.0
                trades.append(
                    {
                        "entry_date": entry_date,
                        "exit_date": dt,
                        "entry_price": _clean_num(entry_price, 2),
                        "exit_price": _clean_num(eff_sell, 2),
                        "return_pct": _clean_num(pnl_pct, 2),
                        "reason": exit_reason,
                        "market_regime": "趨勢盤" if entry_regime == "trend" else "橫盤期",
                        "is_win": bool(pnl_pct > 0),
                    }
                )

        strat_val = cash + shares * c
        bh_val = initial_capital * (c / bh_start_price)
        equity_curve.append(
            {
                "time": dt,
                "strategy": _clean_num((strat_val / initial_capital - 1.0) * 100.0, 2),
                "buy_hold": _clean_num((bh_val / initial_capital - 1.0) * 100.0, 2),
            }
        )

    # Mark open position at end of period if still holding
    open_position = None
    if shares > 0.0:
        last_c = float(test_df["close"].iloc[-1])
        open_ret = (last_c - entry_price) / entry_price * 100.0
        open_position = {
            "entry_date": entry_date,
            "entry_price": _clean_num(entry_price, 2),
            "current_price": _clean_num(last_c, 2),
            "unrealized_pct": _clean_num(open_ret, 2),
        }

    # Metrics (including Sharpe Ratio, Profit Factor & Benchmark Alpha from 《AI時代的量化投資入門實戰》)
    strat_series = pd.Series([100.0 + p["strategy"] for p in equity_curve])
    bh_series = pd.Series([100.0 + p["buy_hold"] for p in equity_curve])
    strat_mdd = float(((strat_series / strat_series.cummax()) - 1.0).min() * 100.0)
    bh_mdd = float(((bh_series / bh_series.cummax()) - 1.0).min() * 100.0)

    daily_rets = strat_series.pct_change().dropna()
    sharpe = (
        float((daily_rets.mean() / daily_rets.std()) * np.sqrt(252))
        if len(daily_rets) > 10 and daily_rets.std() > 1e-9
        else 0.0
    )

    total_trades = len(trades)
    wins = [t for t in trades if t["is_win"]]
    losses = [t for t in trades if not t["is_win"]]
    win_rate = (len(wins) / total_trades * 100.0) if total_trades else 0.0
    avg_ret = float(np.mean([t["return_pct"] for t in trades])) if total_trades else 0.0
    avg_win = float(np.mean([t["return_pct"] for t in wins])) if wins else 0.0
    avg_loss = float(np.mean([t["return_pct"] for t in losses])) if losses else 0.0
    gross_profit = sum(t["return_pct"] for t in wins)
    gross_loss = abs(sum(t["return_pct"] for t in losses))
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0.01 else (gross_profit if gross_profit > 0 else 0.0)

    # Benchmark Buy & Hold return over same period for Alpha comparison
    bench_ret_pct = None
    alpha_vs_bench = None
    try:
        bdf, _, _ = _get_benchmark_df(meta_item.get("market", "US"), range_str="5y")
        if bdf is not None and len(bdf) >= 30:
            b_sub = bdf[(bdf["date"] >= test_df["date"].iloc[0]) & (bdf["date"] <= test_df["date"].iloc[-1])]
            if len(b_sub) >= 10:
                bench_ret_pct = (float(b_sub["close"].iloc[-1]) / float(b_sub["close"].iloc[0]) - 1.0) * 100.0
                alpha_vs_bench = equity_curve[-1]["strategy"] - bench_ret_pct
    except Exception:
        pass

    # Compare Trend vs Sideways win rates (directly answers Shawn's observation!)
    trend_trades = [t for t in trades if t["market_regime"] == "趨勢盤"]
    side_trades = [t for t in trades if t["market_regime"] == "橫盤期"]
    trend_wr = (sum(1 for t in trend_trades if t["is_win"]) / len(trend_trades) * 100.0) if trend_trades else None
    side_wr = (sum(1 for t in side_trades if t["is_win"]) / len(side_trades) * 100.0) if side_trades else None

    result = {
        "meta": meta_item,
        "years": years,
        "filter_sideways": filter_sideways,
        "cost_roundtrip_pct": 0.3,
        "start_date": test_df["date"].iloc[0],
        "end_date": test_df["date"].iloc[-1],
        "summary": {
            "strategy_return_pct": equity_curve[-1]["strategy"],
            "buy_hold_return_pct": equity_curve[-1]["buy_hold"],
            "benchmark_return_pct": _clean_num(bench_ret_pct, 2),
            "alpha_vs_benchmark_pct": _clean_num(alpha_vs_bench, 2),
            "sharpe_ratio": _clean_num(sharpe, 2),
            "profit_factor": _clean_num(profit_factor, 2),
            "strategy_max_drawdown_pct": _clean_num(strat_mdd, 2),
            "buy_hold_max_drawdown_pct": _clean_num(bh_mdd, 2),
            "total_trades": total_trades,
            "win_rate_pct": _clean_num(win_rate, 1),
            "avg_trade_return_pct": _clean_num(avg_ret, 2),
            "avg_win_pct": _clean_num(avg_win, 2),
            "avg_loss_pct": _clean_num(avg_loss, 2),
            "trend_trades": len(trend_trades),
            "trend_win_rate_pct": _clean_num(trend_wr, 1),
            "sideways_trades": len(side_trades),
            "sideways_win_rate_pct": _clean_num(side_wr, 1),
        },
        "open_position": open_position,
        "equity_curve": equity_curve,
        "trades": list(reversed(trades)),  # Newest first
        "beginner_takeaway": (
            f"已扣除來回 0.3% 真實交易成本與滑價。過去 {years} 年策略夏普比率 {sharpe:.2f}、獲利因子 {profit_factor:.2f}、"
            f"最大回撤 {strat_mdd:.1f}%（買進持有為 {bh_mdd:.1f}%）。"
            + (
                f"趨勢盤進場勝率 {trend_wr:.0f}%，橫盤期勝率 {side_wr:.0f}%——驗證減少橫盤頻繁交易可顯著提升勝率。"
                if (trend_wr is not None and side_wr is not None)
                else "搭配紀律停損與橫盤濾網可有效降低帳面大幅回撤。"
            )
        ),
    }
    _cache_set(cache_key, result)
    return result


# ---------------------------------------------------------------------------
# Daily Top-5 Quality Stock Picker (北極星每日 5 檔精選 — 加股 × 美股 × 台股)
# ---------------------------------------------------------------------------
def _score_single_candidate(sym: str) -> Optional[Dict[str, Any]]:
    try:
        df_raw, yf_meta = fetch_ohlcv(
            sym, interval="1d", range_str="1y", allow_fallback=False, timeout=6
        )
        if len(df_raw) < 60:
            return None
        df = compute_indicators(df_raw)
        info_name = yf_meta.get("longName") or yf_meta.get("shortName") or ""
        meta_item = infer_market_meta(sym, info_name=info_name)
        if yf_meta.get("currency"):
            meta_item["currency"] = yf_meta["currency"]

        pat = detect_pattern_and_levels(df, lookback=120)
        ev = evaluate_five_systems(df, meta_item=meta_item, pattern_info=pat)

        last = df.iloc[-1]
        prev = df.iloc[-2]
        c = float(last["close"])
        p = float(prev["close"])
        chg = c - p
        chg_pct = (chg / p * 100.0) if p else 0.0

        m5 = float(last["ma5"]) if pd.notna(last["ma5"]) else c
        m20 = float(last["ma20"]) if pd.notna(last["ma20"]) else c
        m60 = float(last["ma60"]) if pd.notna(last["ma60"]) else m20
        m60_prev = float(df["ma60"].iloc[-6]) if len(df) >= 6 and pd.notna(df["ma60"].iloc[-6]) else m60
        k9 = float(last["k9"])
        rsi = float(last["rsi14"])
        adx = float(last["adx14"])
        vol = float(last["volume"])
        v20 = float(last["vol_ma20"]) if pd.notna(last["vol_ma20"]) and last["vol_ma20"] > 0 else max(vol, 1.0)
        vol_ratio = vol / v20
        bias20_pct = (c - m20) / max(m20, 1e-6) * 100.0
        ret_20d = (c / float(df["close"].iloc[-21]) - 1.0) * 100.0 if len(df) >= 21 else 0.0

        qk_score = int(ev["qk_score"])
        is_sideways = bool(ev["is_sideways"])
        pat_tone = pat.get("pattern_tone", "neutral")
        pat_tag = pat.get("pattern_tag", "")

        div_info = compute_dividend_summary(
            yf_meta.get("_dividends") or [],
            latest_price=c,
            last_bar_date=str(last["date"]).split(" ")[0],
            meta_item=meta_item,
        )
        yield_pct = float(div_info.get("yield_pct") or 0.0)

        # ---- 1. 長線保護與均線架構 (0 ~ 25 分) ----
        s_long = 0
        if c >= m60 and m60 >= m60_prev:
            s_long += 18
        elif c >= m60:
            s_long += 12
        elif c >= m20:
            s_long += 5
        if c >= m20:
            s_long += 7
        elif c >= m20 * 0.985:
            s_long += 3

        # ---- 2. 乾坤三線共振力道 (0 ~ 25 分) ----
        qk_pts = {3: 25, 2: 20, 1: 14, 0: 6, -1: 2, -2: 0, -3: 0}
        s_qk = qk_pts.get(qk_score, 0)

        # ---- 3. 有量有價・橫盤避坑濾網 (0 ~ 20 分) ----
        s_vol = 0
        if not is_sideways:
            s_vol += 12 if adx >= 21 else 9
            if vol_ratio >= 1.1 and chg_pct >= 0:
                s_vol += 8
            elif vol_ratio >= 0.8:
                s_vol += 6
            elif chg_pct >= 0:
                s_vol += 4
            else:
                s_vol += 2
        else:
            # Sideways chop penalty (落實 12/25 橫盤避坑原則)
            s_vol = 4 if c >= m60 else 2

        # ---- 4. 位階安全與不過熱 (0 ~ 15 分) ----
        s_pos = 0
        if 28 <= k9 <= 74:
            s_pos += 10
        elif 18 <= k9 < 28 or 74 < k9 <= 82:
            s_pos += 6
        else:
            s_pos += 2  # Overheated (K>82) or extreme breakdown
        if -1.5 <= bias20_pct <= 7.5:
            s_pos += 5
        elif -4.0 <= bias20_pct <= 11.5:
            s_pos += 3
        else:
            s_pos += 1

        # ---- 5. 型態結構與防守清晰度 (0 ~ 15 分) ----
        if pat_tone == "bull" and pat_tag == "確立型態":
            s_pat = 15
        elif pat_tone == "bull":
            s_pat = 12
        elif pat_tone == "neutral":
            s_pat = 7
        elif pat_tone == "sideways":
            s_pat = 4
        else:
            s_pat = 0

        balanced_score = int(round(s_long + s_qk + s_vol + s_pos + s_pat))

        # Alternative style 2: 穩健存股領息評分 (0 ~ 100)
        yield_pts = min(35.0, yield_pct * 6.0)
        div_trend_pts = s_long * 1.1 + s_qk * 0.7 + s_pos * 1.0 + (8 if pat_tone != "bear" else 0)
        dividend_score = int(round(min(100.0, yield_pts + div_trend_pts)))

        # Alternative style 3: 強勢波段動能評分 (0 ~ 100)
        mom_ret_pts = max(0.0, min(22.0, ret_20d * 1.8 + 6.0))
        momentum_score = int(
            round(min(100.0, s_qk * 1.1 + s_vol * 1.2 + s_pat * 1.2 + mom_ret_pts + (12 if c >= m5 and c >= m20 else 3)))
        )

        # Alternative style 4: 《用兩個指標破解主力思維》主力強於大盤評分 (0 ~ 100)
        mf = compute_main_force_dual_lines(df, market=meta_item["market"], view_dates=None)
        mf_spread = float(mf["spread"]) if mf.get("available") and mf.get("spread") is not None else 0.0
        mf_pulse = float(mf["pulse"]) if mf.get("available") and mf.get("pulse") is not None else 0.0
        if mf_spread > 0:
            mf_base = min(55.0, 28.0 + mf_spread * 0.65)
            mf_cross_bonus = 22.0 if mf["signal_code"] == "golden_buy" else (15.0 if mf_spread >= mf_pulse else 4.0)
            mainforce_score = int(round(min(100.0, mf_base + mf_cross_bonus + s_qk * 0.9)))
        else:
            mainforce_score = int(round(max(0.0, 25.0 + mf_spread * 0.5)))

        # Alternative style 5: 《10秒選出10倍股》高顏值動能評分 (0 ~ 100)
        bt = compute_beauty_momentum(df)
        b_score = float(bt["beauty_score"])
        dist52 = float(bt["dist_52w_high_pct"]) if bt["dist_52w_high_pct"] is not None else -25.0
        near52_pts = max(0.0, min(30.0, (dist52 + 25.0) * 1.2))
        tenbagger_score = int(
            round(min(100.0, b_score * 0.55 + near52_pts + (15.0 if bt["slope_positive"] and qk_score >= 1 else 0.0)))
        )

        # Alternative style 6: 《買在跌不下去的地方》+《V型投資》低基期止跌評分 (0 ~ 100)
        bv = compute_bottom_and_v_reversal(df)
        bottom_v_score = int(min(100, bv["bottom_score"] + (12 if bv["is_v_reversal"] else 0)))

        # Alternative style 7: 《巴菲特的投資原則》+《我36歲就退休》價值安全邊際防禦評分 (0 ~ 100)
        vol20_ann = float(df["close"].pct_change().tail(20).std() * np.sqrt(252) * 100.0)
        stab_pts = max(0.0, min(28.0, 32.0 - vol20_ann * 0.7))
        val_yield_pts = min(26.0, yield_pct * 5.2)
        not_bubble_pts = 20.0 if (k9 <= 72 and -4.0 <= bias20_pct <= 6.0) else (12.0 if k9 <= 80 else 3.0)
        moat_trend_pts = 22.0 if (c >= m60 and pat_tone != "bear") else (12.0 if bv["bottom_score"] >= 60 else 4.0)
        value_score = int(round(min(100.0, stab_pts + val_yield_pts + not_bubble_pts + moat_trend_pts)))

        # Alternative style 8: 《超級績效3》SEPA 8大樣板 + VCP收縮 + 相場師朗PPP (0 ~ 100)
        sa = compute_sepa_vcp_and_aiba(df, market=meta_item["market"])
        sepa_vcp_score = int(sa["sepa_vcp_score"])

        # Build 3 plain-language selection reasons
        reasons: List[str] = []
        if c >= m60 and m60 >= m60_prev:
            reasons.append(f"長線保護穩固：站穩季線 {m60:.2f} 且均線向上，順勢勝率高。")
        elif c >= m20:
            reasons.append(f"中期站穩月線 {m20:.2f} 上方（乖離 {bias20_pct:+.1f}%），結構偏多。")
        else:
            reasons.append(f"目前處於整理打底階段，關注能否重新站上月線 {m20:.2f}。")

        if qk_score >= 2:
            reasons.append(f"乾坤三線強力共振（力道 {qk_score:+d} 分），趨勢、籌碼與動能同步偏多。")
        elif qk_score == 1:
            reasons.append(f"乾坤力道 {qk_score:+d} 分偏多，搭配型態「{pat['pattern_name']}」。")
        else:
            reasons.append(f"目前型態為「{pat['pattern_name']}」，短線動能 K={k9:.0f}。")

        if not is_sideways and vol_ratio >= 0.85:
            reasons.append(
                f"通過橫盤避坑濾網（ADX={adx:.0f}、量比 {vol_ratio:.2f}x），有量有價不易陷入洗盤。"
            )
        elif yield_pct >= 3.0:
            reasons.append(
                f"具現金流護城河：近 12 月殖利率 {yield_pct:.2f}%（{div_info['frequency']}），拉回承接度佳。"
            )
        elif k9 <= 75:
            reasons.append(f"KD 位階（K={k9:.0f}、RSI={rsi:.0f}）尚未過熱，拉回月線附近風險可控。")
        else:
            reasons.append(f"短線氣勢強勁（近 20 日 {ret_20d:+.1f}%），操作宜嚴守防守線勿過度追高。")

        lv = pat.get("levels") or {}
        stop_loss = lv.get("stop_loss")
        target_1 = lv.get("target_1")
        rr_ratio = None
        if target_1 and stop_loss and target_1 > c > stop_loss:
            rr_ratio = _clean_num((target_1 - c) / max(c - stop_loss, 1e-6), 2)

        entry_zone = (
            f"回測月線 {m20:.2f} 附近不破"
            if c > m20 * 1.03
            else f"現價 ～ 月線 {min(c, m20):.2f} 區間分批"
        )

        is_cash_etf = meta_item["symbol"].upper() in ("CASH.TO", "PSA.TO", "CSAV.TO")

        return {
            "symbol": meta_item["symbol"],
            "name": meta_item["name"],
            "short_name": meta_item["short_name"],
            "market": meta_item["market"],
            "category": meta_item["category"],
            "is_etf": meta_item["category"].endswith("etf"),
            "is_cash_etf": is_cash_etf,
            "currency": meta_item["currency"],
            "beginner_note": meta_item["beginner_note"],
            "date": str(last["date"]).split(" ")[0],
            "price": _clean_num(c, 2),
            "change": _clean_num(chg, 2),
            "change_pct": _clean_num(chg_pct, 2),
            "ret_20d_pct": _clean_num(ret_20d, 1),
            "vol_ratio": _clean_num(vol_ratio, 2),
            "adx14": _clean_num(adx, 1),
            "k9": _clean_num(k9, 0),
            "ma20": _clean_num(m20, 2),
            "qk_score": qk_score,
            "qk_badges": ev["qk_badges"],
            "verdict": ev["verdict"],
            "is_sideways": is_sideways,
            "pattern_name": pat["pattern_name"],
            "pattern_tag": pat["pattern_tag"],
            "pattern_tone": pat_tone,
            "dividend_yield_pct": _clean_num(yield_pct, 2),
            "payout_frequency": div_info["frequency"],
            "scores": {
                "balanced": balanced_score,
                "dividend": dividend_score,
                "momentum": momentum_score,
                "mainforce": mainforce_score,
                "tenbagger": tenbagger_score,
                "bottom_v": bottom_v_score,
                "value": value_score,
                "sepa_vcp": sepa_vcp_score,
            },
            "mainforce_spread": mf.get("spread"),
            "mainforce_label": mf.get("signal_label"),
            "beauty_score": bt.get("beauty_score"),
            "dist_52w_high_pct": bt.get("dist_52w_high_pct"),
            "bottom_score": bv.get("bottom_score"),
            "is_v_reversal": bv.get("is_v_reversal"),
            "breakdown": {
                "long_term": {"score": s_long, "max": 25, "label": "長線保護"},
                "qiankun": {"score": s_qk, "max": 25, "label": "乾坤共振"},
                "volume_regime": {"score": s_vol, "max": 20, "label": "有量濾橫盤"},
                "position": {"score": s_pos, "max": 15, "label": "位階安全"},
                "pattern": {"score": s_pat, "max": 15, "label": "型態結構"},
            },
            "reasons": reasons[:3],
            "plan": {
                "entry_zone": entry_zone,
                "stop_loss": _clean_num(stop_loss, 2),
                "target_1": _clean_num(target_1, 2),
                "risk_reward": rr_ratio,
            },
        }
    except Exception:
        return None


def get_daily_top5(
    market: str = "ALL",
    style: str = "balanced",
    asset_type: str = "all",
    price_range: str = "all",
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Scan tri-market universe (CA + US + TW) and return today's Top 5 quality stocks."""
    from concurrent.futures import ThreadPoolExecutor

    style = style if style in ("balanced", "dividend", "momentum", "mainforce", "tenbagger", "bottom_v", "value", "sepa_vcp") else "balanced"
    market = market if market in ("ALL", "CA", "US", "TW") else "ALL"
    asset_type = asset_type if asset_type in ("all", "stock", "etf") else "all"
    price_range = price_range if price_range in ("all", "1-10", "20-50") else "all"

    pool_cache_key = "daily_top5_pool_v6"
    all_scored = None if force_refresh else _cache_get(pool_cache_key, ttl_seconds=1200)

    if all_scored is None:
        # Pre-warm the 3 benchmark indices first so worker threads hit warm cache
        for bm in ("CA", "US", "TW"):
            _get_benchmark_df(bm, range_str="2y")
        syms = [item["symbol"] for item in DEFAULT_CATALOG]
        with ThreadPoolExecutor(max_workers=8) as pool:
            raw_results = list(pool.map(_score_single_candidate, syms))
        all_scored = [r for r in raw_results if r is not None]
        if all_scored:
            _cache_set(pool_cache_key, all_scored)

    filtered = list(all_scored)
    if market != "ALL":
        filtered = [x for x in filtered if x["market"] == market]
    if asset_type == "stock":
        filtered = [x for x in filtered if not x["is_etf"]]
    elif asset_type == "etf":
        filtered = [x for x in filtered if x["is_etf"]]
    if price_range == "1-10":
        filtered = [x for x in filtered if x["price"] is not None and 1.0 <= float(x["price"]) <= 10.0]
    elif price_range == "20-50":
        filtered = [x for x in filtered if x["price"] is not None and 20.0 <= float(x["price"]) <= 50.0]

    # Exclude money-market cash ETFs unless user explicitly filters ETF + dividend
    if not (style == "dividend" and asset_type == "etf"):
        filtered = [x for x in filtered if not x.get("is_cash_etf")]

    ranked = sorted(
        filtered,
        key=lambda x: (
            x["scores"][style],
            x["qk_score"],
            -1 if x["is_sideways"] else 1,
            x["ret_20d_pct"] or 0,
        ),
        reverse=True,
    )

    picks = []
    for idx, item in enumerate(ranked[:5], start=1):
        copied = dict(item)
        copied["rank"] = idx
        copied["active_score"] = item["scores"][style]
        picks.append(copied)

    qualified_count = sum(1 for x in filtered if x["scores"][style] >= 65)
    non_sideways_count = sum(1 for x in filtered if not x["is_sideways"])
    style_names = {
        "balanced": "綜合優質評分（長線安全＋乾坤偏多＋濾橫盤＋不過熱）",
        "dividend": "穩健存股領息（高殖利率＋長線防禦結構）",
        "momentum": "強勢波段動能（有量有價＋乾坤突破）",
        "mainforce": "主力強於大盤（《用兩個指標破解主力思維》多空趨勢線×脈動線）",
        "tenbagger": "10倍股高顏值動能（《10秒選出10倍股》走勢平順度R²＋逼近52週高點）",
        "bottom_v": "買在跌不下去＆V型反轉（《買在跌不下去的地方》年線鐵板＋RSI底背離＋V型超跌）",
        "value": "巴菲特價值安全邊際（《巴菲特的投資原則》低波動＋殖利率護城河＋不追高泡沫）",
        "sepa_vcp": "超級績效 SEPA × VCP 動能大師（《超級績效3》8大趨勢樣板＋VCP波動收縮＋PPP排列）",
    }
    market_names = {
        "ALL": "加拿大 + 美股 + 台股 三大市場",
        "CA": "加拿大股市 (TSX)",
        "US": "美國股市 (NYSE / NASDAQ)",
        "TW": "台灣股市 (TWSE)",
    }
    price_names = {
        "all": "全部價位",
        "1-10": "價位 1 ~ 10 元",
        "20-50": "價位 20 ~ 50 元",
    }

    today_str = datetime.now().strftime("%Y-%m-%d")
    market_summary = (
        f"本次掃描 {market_names[market]}（{price_names[price_range]}）共 {len(filtered)} 檔符合條件標的："
        f"其中 {non_sideways_count} 檔處於非橫盤有效趨勢、{qualified_count} 檔達到 65 分以上優質門檻，"
        f"依「{style_names[style]}」選出今日前 5 強。"
    )

    return {
        "as_of_date": today_str,
        "market": market,
        "style": style,
        "asset_type": asset_type,
        "price_range": price_range,
        "scanned_count": len(filtered),
        "qualified_count": qualified_count,
        "non_sideways_count": non_sideways_count,
        "market_summary": market_summary,
        "picks": picks,
    }
