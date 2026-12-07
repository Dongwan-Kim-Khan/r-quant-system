"""
Dashboard feed builder.

compute_all_indicators() turns one ticker's daily OHLCV into the chart payload and
quant scores; build_dashboard_data() scans the active universe and writes
dashboard_data.json, the per-ticker chart files and, once the bars are confirmed
end-of-day, dashboard_data.eod.json (the feed AutoPilot enters from).
The build is read-only against the trade ledger.
"""
import os
import json
import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pandas as pd
import yfinance as yf

from al_sangmoo.core.console import ensure_utf8_stdout
from al_sangmoo.core.constants import (
    ATR_MULTIPLIER,
    CASH_PROXY_TICKER,
    EMERGENCY_STOP_LOSS_PCT,
    EOD_STOP_LOSS_PCT,
    HARD_STOP_PCT,
    SLOT_WEIGHTS_BEAR,
    SLOT_WEIGHTS_BULL,
    STOP_LOSS_PCT,
    TAKE_PROFIT_PCT,
    TRAILING_ACTIVATE_PCT,
    TICKER_SECTORS,
    DEFAULT_BASE_ACCOUNT_USD,
    get_active_watchlist,
    get_macro_tailwind_sectors,
)
from al_sangmoo.core.frames import flatten_price_columns
from al_sangmoo.core.market_time import latest_completed_us_session, now_us_eastern
from al_sangmoo.domain.quant.conviction_engine import rank_and_select_top_picks
from al_sangmoo.domain.quant.dynamic_universe import load_universe_sectors
from al_sangmoo.domain.quant.ichimoku import (
    calculate_ichimoku_indicators,
    detect_cloud_trampoline_bounce,
    compute_institutional_flow_indicators,
    build_ichimoku_series_payload
)
from al_sangmoo.domain.quant.macro import (
    extract_msi_score,
    fetch_qqq_trend_regime,
    fetch_spy_trend_regime,
    gauge_value,
    reevaluate_macro_climate,
    resolve_capital_regime,
)
from al_sangmoo.domain.quant.scoring import (
    evaluate_quant_score,
    classify_3tier_candidates,
    latest_composite_rs,
)
from al_sangmoo.domain.risk.cash_proxy import proxy_holdings, satellite_holdings
from al_sangmoo.domain.risk.macro_guardrail import evaluate_dynamic_leverage
from al_sangmoo.infrastructure.atomic_io import atomic_save_json, atomic_read_json
from al_sangmoo.infrastructure.persistence import (
    get_connection,
    get_daily_recommendation_history,
    get_live_portfolio,
    get_recommendation_streaks,
    init_database,
)

ensure_utf8_stdout()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_JSON = os.path.join(BASE_DIR, "dashboard_data.json")
CONFIRMED_EOD_JSON = os.path.join(BASE_DIR, "dashboard_data.eod.json")
STREAM_CACHE = os.path.join(BASE_DIR, "wepoll_latest_stream.json")
CHARTS_DIR = os.path.join(BASE_DIR, "data", "charts")

OHLCV_REQUIRED_COLUMNS = ['Close', 'High', 'Low', 'Volume']
MIN_INDICATOR_BARS = 60          # fewer daily bars than this cannot be scored
DAILY_SERIES_BARS = 500
WEEKLY_SERIES_BARS = 150
HISTORY_LOOKBACK_DAYS = 365 * 3 + 45
# A saved chart with at least this many bars is never replaced by a shorter recompute.
CHART_KEEP_MIN_BARS = 250
# Yahoo throttles (HTTP 429) above a handful of parallel downloads.
SCAN_WORKERS = 6
# Unranked feeds are stamped with a session only when this share of charts agrees on it.
PROVENANCE_MIN_AGREEMENT = 0.8
FLOW_FIELDS = ("obv_status", "obv_label", "flow_ratio", "flow_label", "flow_score", "is_stealth_accum")


# ---------------------------------------------------------------------- signal provenance

def _unverified_provenance(seen):
    return {
        "session_date": "",
        "is_confirmed": False,
        "source_hash": "",
        "source_tickers": sorted(seen),
        "source_rows": [],
    }


def _bar_stamp(bar):
    return str(bar.get("time") or bar.get("date") or "")


def derive_signal_provenance(
    chart_data,
    ranked_candidates,
    signal_clock_et=None,
):
    """Prove that every ranked signal was computed from one closed daily bar."""
    clock = now_us_eastern(signal_clock_et)
    source_rows = []
    seen = set()
    candidates = list(ranked_candidates or [])
    strict_ranked_sources = bool(candidates)
    if not candidates:
        candidates = [{"ticker": ticker} for ticker in sorted(chart_data)]
    for candidate in candidates:
        ticker = str((candidate or {}).get("ticker") or "").upper().strip()
        if not ticker or ticker in seen:
            continue
        seen.add(ticker)
        candles = (chart_data.get(ticker) or {}).get("candles") or []
        if not candles:
            if strict_ranked_sources:
                return _unverified_provenance(seen)
            continue
        last_bar = max(
            (bar for bar in candles if isinstance(bar, dict)),
            key=_bar_stamp,
            default={},
        )
        bar_date = _bar_stamp(last_bar)[:10]
        if len(bar_date) != 10:
            return _unverified_provenance(seen)
        source_rows.append({
            "ticker": ticker,
            "bar_date": bar_date,
            "close": float(last_bar.get("close") or 0.0),
        })

    source_dates = [row["bar_date"] for row in source_rows]
    if strict_ranked_sources:
        # Ranked signals must all come from the very same session.
        distinct_dates = set(source_dates)
        source_session = (
            next(iter(distinct_dates)) if len(distinct_dates) == 1 else ""
        )
    else:
        source_session = (
            max(set(source_dates), key=source_dates.count)
            if source_dates
            else ""
        )
        agreeing = sum(
            1 for row in source_rows
            if row["bar_date"] == source_session
        )
        if not source_rows or agreeing / len(source_rows) < PROVENANCE_MIN_AGREEMENT:
            source_session = ""
        source_rows = [
            row for row in source_rows
            if row["bar_date"] == source_session
        ]
    # Confirmed only when the bars are exactly the latest completed NYSE session: an older
    # session means a missed day (stale source), a newer/today-before-close one is partial.
    expected_session = latest_completed_us_session(clock).isoformat()
    clock_confirms_close = bool(source_session) and source_session == expected_session
    is_confirmed = bool(source_rows and source_session and clock_confirms_close)
    sorted_rows = sorted(source_rows, key=lambda row: row["ticker"])
    canonical = json.dumps(
        sorted_rows,
        sort_keys=True,
        separators=(",", ":"),
    )
    return {
        "session_date": source_session,
        "is_confirmed": is_confirmed,
        "source_hash": (
            hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            if source_rows
            else ""
        ),
        "source_tickers": sorted(seen),
        "source_rows": sorted_rows,
    }


# ------------------------------------------------------------------- per-ticker indicators

def _download_daily_history(ticker):
    end = datetime.now()
    start = end - timedelta(days=HISTORY_LOOKBACK_DAYS)
    return yf.download(
        ticker,
        start=start.strftime("%Y-%m-%d"),
        end=(end + timedelta(days=1)).strftime("%Y-%m-%d"),
        interval="1d",
        auto_adjust=True,
        progress=False,
        threads=False,
    )


def _load_daily_ohlcv(ticker, df=None):
    """Clean daily OHLCV (Yahoo, then the KIS broker), or None without enough bars to score."""
    df = _download_daily_history(ticker) if df is None else df.copy()
    flatten_price_columns(df)

    if df is not None and not df.empty and set(OHLCV_REQUIRED_COLUMNS).issubset(set(df.columns)):
        df = df.dropna(subset=OHLCV_REQUIRED_COLUMNS).copy()
    else:
        df = None
    if df is None or len(df) < MIN_INDICATOR_BARS:
        try:
            from al_sangmoo.infrastructure.brokers.kis_broker import default_kis_broker
            kis_df = default_kis_broker.get_daily_ohlcv(ticker, min_bars=500)
            if kis_df is not None and len(kis_df) >= MIN_INDICATOR_BARS:
                df = kis_df.dropna(subset=OHLCV_REQUIRED_COLUMNS).copy()
        except Exception:
            pass
    if df is None or len(df) < MIN_INDICATOR_BARS:
        return None
    return df


def _resample_weekly(df):
    return df[['Open', 'High', 'Low', 'Close', 'Volume']].resample('W-FRI').agg({
        'Open': 'first', 'High': 'max', 'Low': 'min', 'Close': 'last', 'Volume': 'sum'
    }).dropna()


def _value_or(value, fallback):
    return float(value) if not pd.isna(value) else fallback


def _is_weekly_bull(df_w, close, cloud_top):
    """Weekly close holding the weekly cloud top (2% slack); daily cloud (3%) without weekly data."""
    w_clean = df_w.dropna(subset=['Close', 'High', 'Low', 'Kijun', 'Tenkan'])
    if w_clean.empty:
        return (close >= cloud_top * 0.97)
    w_last = w_clean.iloc[-1]
    w_close = float(w_last['Close'])
    w_cloud_top = max(_value_or(w_last['SpanA'], w_close), _value_or(w_last['SpanB'], w_close))
    return (w_close >= w_cloud_top * 0.98)


def _momentum_3m_pct(df_clean, close):
    """Return over the last 60 bars (or the whole frame when shorter)."""
    if len(df_clean) >= 60:
        reference = float(df_clean.iloc[-60]['Close'])
    elif len(df_clean) > 1:
        reference = float(df_clean.iloc[0]['Close'])
    else:
        return 0.0
    return ((close - reference) / reference) * 100.0


def _is_20d_breakout(df_clean, close):
    if len(df_clean) < 21:
        return False
    return bool(close >= float(df_clean.iloc[-21:-1]['High'].max()))


def _composite_rs(df_clean):
    try:
        return round(float(latest_composite_rs(df_clean["Close"].values)), 6)
    except Exception:
        return None


def compute_all_indicators(ticker, df=None):
    try:
        df = _load_daily_ohlcv(ticker, df)
        if df is None:
            return None

        # Daily & weekly Ichimoku plus the chart series payloads (SSOT domain engine)
        df = calculate_ichimoku_indicators(df)
        df_w = calculate_ichimoku_indicators(_resample_weekly(df))
        daily_series = build_ichimoku_series_payload(df, is_weekly=False, max_bars=DAILY_SERIES_BARS)
        weekly_series = build_ichimoku_series_payload(df_w, is_weekly=True, max_bars=WEEKLY_SERIES_BARS)

        df_clean = df.dropna(subset=['Close', 'High', 'Low', 'Kijun', 'Tenkan']).tail(DAILY_SERIES_BARS)
        last = df_clean.iloc[-1]
        close = float(last['Close'])
        kijun = float(last['Kijun'])
        tenkan = float(last['Tenkan'])
        vol_ratio = _value_or(last['Vol_Ratio'], 1.0)
        span_a = _value_or(last['SpanA'], close)
        span_b = _value_or(last['SpanB'], close)

        cloud_top = max(span_a, span_b)
        kijun_gap = ((close - kijun) / kijun) * 100
        is_weekly_bull = _is_weekly_bull(df_w, close, cloud_top)

        # Forward (26 bars ahead) cloud
        future_span_a_vals = daily_series.get("future_span_a", [])
        future_span_b_vals = daily_series.get("future_span_b", [])
        future_a_latest = future_span_a_vals[-1] if future_span_a_vals else span_a
        future_b_latest = future_span_b_vals[-1] if future_span_b_vals else span_b
        is_future_bull_cloud = future_a_latest >= future_b_latest
        future_cloud_type = "양운 (상승 지지 구름대)" if is_future_bull_cloud else "음운 (하락 저항 구름대)"
        future_cloud_gap = abs(future_a_latest - future_b_latest)

        trampoline_detected, trampoline_days_ago, touch_gap_pct, close_gap_pct = detect_cloud_trampoline_bounce(df_clean, max_lookback=14)

        sector = TICKER_SECTORS.get(ticker, "GENERAL")
        flow_data = compute_institutional_flow_indicators(df_clean)
        flow_fields = {key: flow_data[key] for key in FLOW_FIELDS}

        # Canonical 17-Year Quant Scoring via SSOT Domain Engine
        quant_eval = evaluate_quant_score(
            close=close,
            kijun=kijun,
            tenkan=tenkan,
            span_a=span_a,
            span_b=span_b,
            vol_ratio=vol_ratio,
            trampoline_detected=trampoline_detected,
            is_weekly_bull=is_weekly_bull,
            days_ago=trampoline_days_ago
        )
        is_sniper_active = quant_eval["is_sniper_active"]

        rs_3m = round(_momentum_3m_pct(df_clean, close), 2)
        is_breakout = _is_20d_breakout(df_clean, close)
        momentum = {
            "rs_3m": rs_3m,
            "momentum_3m": rs_3m,
            "composite_rs": _composite_rs(df_clean),
            "is_breakout": is_breakout,
        }

        intelligence = dict(quant_eval["intelligence"])
        intelligence.update({
            "is_sniper": is_sniper_active,
            "is_weekly_bull": is_weekly_bull,
            "trampoline_detected": trampoline_detected,
            "sector": sector,
            **flow_fields,
            **momentum,
        })

        return {
            "ticker": ticker,
            "sector": sector,
            **flow_fields,
            "latest_close": round(close, 2),
            "kijun": round(kijun, 2),
            "tenkan": round(tenkan, 2),
            "span_a": round(span_a, 2),
            "span_b": round(span_b, 2),
            "future_span_a_latest": round(future_a_latest, 2),
            "future_span_b_latest": round(future_b_latest, 2),
            "future_cloud_type": future_cloud_type,
            "future_cloud_gap": round(future_cloud_gap, 2),
            "kijun_gap_pct": round(kijun_gap, 2),
            "vol_ratio": round(vol_ratio, 2),
            "bull_score": quant_eval["bull_score"],
            "bear_score": quant_eval["bear_score"],
            "sniper_score": quant_eval["sniper_score"],
            "is_sniper": is_sniper_active,
            "is_weekly_bull": is_weekly_bull,
            "trampoline_detected": trampoline_detected,
            "trampoline_days_ago": trampoline_days_ago,
            "touch_gap_pct": touch_gap_pct,
            "close_gap_pct": close_gap_pct,
            **momentum,
            "intelligence": intelligence,
            "status_tag": quant_eval["quant_type"],
            "status_text": quant_eval["quant_verdict"],
            "timeframes": {
                "daily": daily_series,
                "weekly": weekly_series
            },
            "candles": daily_series.get("candles", []),
            "kijun_line": daily_series.get("kijun_line", []),
            "tenkan_line": daily_series.get("tenkan_line", []),
            "span_a_line": daily_series.get("span_a_line", []),
            "span_b_line": daily_series.get("span_b_line", []),
            "sma20": daily_series.get("sma20", []),
            "sma60": daily_series.get("sma60", []),
            "volume": daily_series.get("volume", [])
        }
    except Exception as e:
        print(f"Error computing {ticker}: {e}")
        return None


# -------------------------------------------------------------------- feed build stages

def _load_stream_context():
    """Macro context and mentioned tickers from the cached live-stream scan."""
    macro_info = {}
    stream_mentioned_tickers = set()
    if os.path.exists(STREAM_CACHE):
        try:
            with open(STREAM_CACHE, "r", encoding="utf-8") as f:
                macro_info = json.load(f)
                if "mentioned_stocks" in macro_info:
                    for s in macro_info["mentioned_stocks"]:
                        if isinstance(s, dict) and "ticker" in s:
                            stream_mentioned_tickers.add(s["ticker"])
        except Exception:
            pass
    return macro_info, stream_mentioned_tickers


def _scan_universe(watchlist):
    """Chart payload per ticker, computed in parallel; tickers without usable data are dropped."""
    with ThreadPoolExecutor(max_workers=SCAN_WORKERS) as executor:
        results = list(executor.map(compute_all_indicators, watchlist))
    return {res["ticker"]: res for res in results if res}


def _trade_kpis():
    """Executive KPI metrics from the forward-tracking `trades` table."""
    total_trades = 0
    active_count = 0
    closed_count = 0
    win_rate = 0.0
    try:
        init_database()
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT status, pnl_pct FROM trades")
            trade_rows = cursor.fetchall()
            total_trades = len(trade_rows)
            closed = [r for r in trade_rows if str(r['status'] or '').startswith('CLOSED')]
            wins = [r for r in closed if float(r['pnl_pct'] or 0) > 0]
            win_rate = (len(wins) / len(closed) * 100) if closed else 0.0
            active_count = len([r for r in trade_rows if str(r['status'] or '') == 'OPEN'])
            closed_count = len(closed)
    except Exception:
        pass

    return {
        "total_recommendations": total_trades,
        "active_positions": active_count,
        "closed_trades": closed_count,
        "win_rate": f"{win_rate:.1f}%",
        "last_updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    }


def _fetch_live_gauges():
    try:
        from al_sangmoo.interfaces.api.routers.dashboard import get_live_macro_gauges
        return get_live_macro_gauges()
    except Exception:
        try:
            from youtube_stream_scanner import fetch_realtime_macro_gauges
            return fetch_realtime_macro_gauges()
        except Exception:
            return None


def _refresh_live_macro(macro_info):
    """Replace the stream snapshot's gauges with live ones and re-score the MSI from them."""
    live_gauges = _fetch_live_gauges()
    if not (live_gauges and isinstance(live_gauges, dict)):
        return
    macro_info["macro_gauges"] = live_gauges
    try:
        live_climate = reevaluate_macro_climate(
            macro_info.get("macro_climate"),
            live_gauges,
            title=macro_info.get("title", ""),
        )
        if live_climate:
            macro_info["macro_climate"] = live_climate
            macro_info["msi_score"] = live_climate.get("msi_score")
            macro_info["msi_stance"] = live_climate.get("macro_stance")
    except Exception:
        pass


def _macro_tailwind_sectors(macro_info):
    macro_gauges = macro_info.get("macro_gauges", {}) if isinstance(macro_info, dict) else {}
    return get_macro_tailwind_sectors(
        extract_msi_score(macro_info, default=50.0),
        gauge_value(macro_gauges, "us10y", 4.4),
        gauge_value(macro_gauges, "wti", 78.0),
        gauge_value(macro_gauges, "vix", 16.0),
    )


def _tag_wallet_and_streaks(candidates, portfolio, streaks):
    """Mark each candidate with the user's holding (if any) and its recommendation streak."""
    wallet_map = {h['ticker'].upper(): h for h in portfolio.get('holdings', [])}
    for item in candidates:
        holding = wallet_map.get(item["ticker"].upper())
        if holding is not None:
            item["in_wallet"] = True
            item["holding_pnl"] = float(holding.get("pnl_pct", 0.0))
            item["holding_qty"] = float(holding.get("quantity", 0.0))
            item["holding_price"] = float(holding.get("buy_price", 0.0))
        else:
            item["in_wallet"] = False
            item["holding_pnl"] = 0.0
            item["holding_qty"] = 0.0
            item["holding_price"] = 0.0

        streak_days = streaks.get(item["ticker"], 1)
        item["streak_days"] = streak_days
        item["streak_label"] = f"[{streak_days}D STREAK]" if streak_days >= 2 else ""


def _chart_summary(chart):
    """Lightweight per-ticker intelligence so the dashboard loads without the chart files."""
    bull_score = chart.get("bull_score", 0)
    flow_ratio = round(chart.get("flow_ratio", 1.0), 2)
    obv_status = chart.get("obv_status", "NEUTRAL")
    k_gap = round(chart.get("kijun_gap_pct", 0.0), 2)
    return {
        "gate_score": bull_score,
        "score": bull_score,
        "flow_ratio": flow_ratio,
        "obv_status": obv_status,
        "kijun_gap": k_gap,
        "kijun_gap_pct": k_gap,
        "intelligence": {
            "score": bull_score,
            "gate_score": bull_score,
            "flow_ratio": flow_ratio,
            "obv_status": obv_status,
            "kijun_gap": k_gap,
        }
    }


def _save_chart_files(chart_data, charts_dir):
    """Write data/charts/{ticker}.json and return the dashboard's chart_intelligence map."""
    os.makedirs(charts_dir, exist_ok=True)
    chart_intelligence = {}
    for ticker, chart in chart_data.items():
        if not isinstance(chart, dict):
            continue
        chart_path = os.path.join(charts_dir, f"{ticker}.json")
        prev = atomic_read_json(chart_path) or {}
        prev_n = len(prev.get("candles") or []) if isinstance(prev, dict) else 0
        new_n = len(chart.get("candles") or [])
        if prev_n >= CHART_KEEP_MIN_BARS and new_n < prev_n:
            # A shorter recompute (partial download) must not shrink a healthy saved chart.
            chart = prev
        else:
            atomic_save_json(chart_path, chart)
        chart_intelligence[ticker] = _chart_summary(chart)
    return chart_intelligence


def _resolve_vix(macro_info):
    """VIX for the leverage overlay: the feed's own gauge when present, else Yahoo."""
    vix_val = None
    try:
        vix_raw = (macro_info.get("gauges") or {}).get("vix", {})
        if isinstance(vix_raw, dict):
            vix_val = float(vix_raw.get("val") or 0) or None
    except Exception:
        vix_val = None
    if vix_val is None:
        try:
            hist = yf.Ticker("^VIX").history(period="5d")
            if hist is not None and not hist.empty:
                vix_val = float(hist["Close"].iloc[-1])
        except Exception:
            vix_val = None
    return vix_val


def _qqq_benchmark():
    """
    QQQ context for the satellite gates: last close vs its 20-day SMA (trend gate) and
    Composite RS (dual-momentum benchmark). The trend gate passes when QQQ is unreadable.
    """
    qqq_crs = None
    qqq_close = None
    qqq_sma20 = None
    qqq_trend_pass = True
    try:
        qqq_df = yf.download("QQQ", period="1y", interval="1d", progress=False)
        if qqq_df is not None and not qqq_df.empty:
            flatten_price_columns(qqq_df)
            close_series = qqq_df["Close"].dropna()
            if len(close_series) >= 20:
                qqq_close = round(float(close_series.iloc[-1]), 2)
                qqq_sma20 = round(float(close_series.rolling(window=20).mean().iloc[-1]), 2)
                qqq_trend_pass = bool(qqq_close >= qqq_sma20)
            qqq_crs = latest_composite_rs(close_series.values)
    except Exception:
        qqq_crs = None

    if qqq_close is None or qqq_sma20 is None:
        try:
            q_snap = fetch_qqq_trend_regime()
            qqq_close = qqq_close or q_snap.get("qqq_close")
            qqq_sma20 = qqq_sma20 or q_snap.get("qqq_sma20")
            if qqq_close is not None and qqq_sma20 is not None:
                qqq_trend_pass = bool(float(qqq_close) >= float(qqq_sma20))
        except Exception:
            pass

    return {
        "qqq_close": qqq_close,
        "qqq_sma20": qqq_sma20,
        "qqq_trend_gate_pass": qqq_trend_pass,
        "qqq_composite_rs": qqq_crs,
    }


def _risk_constitution():
    return {
        "engine": "C-2",
        "stop_loss_pct": STOP_LOSS_PCT,
        "hard_stop_pct": -HARD_STOP_PCT,
        "emergency_stop_pct": round(EMERGENCY_STOP_LOSS_PCT * 100.0, 1),
        "eod_stop_pct": round(EOD_STOP_LOSS_PCT * 100.0, 1),
        "take_profit_activate_pct": TRAILING_ACTIVATE_PCT,
        "take_profit_pct": TAKE_PROFIT_PCT,
        "atr_multiplier": ATR_MULTIPLIER,
        "slot_weights_bull": list(SLOT_WEIGHTS_BULL),
        "slot_weights_bear": list(SLOT_WEIGHTS_BEAR),
        "cash_proxy": CASH_PROXY_TICKER,
    }


def build_dashboard_data(output_file=None, charts_dir=None):
    target_charts_dir = charts_dir or CHARTS_DIR
    out_path = output_file or OUTPUT_JSON
    active_watchlist = get_active_watchlist()
    print(f"Building full dashboard data feed for {len(active_watchlist)} universe tickers...")

    macro_info, stream_mentioned_tickers = _load_stream_context()
    chart_data = _scan_universe(active_watchlist)
    kpis = _trade_kpis()

    # Macro: live gauges (the stream snapshot can be stale) and the sectors they favour
    _refresh_live_macro(macro_info)
    tailwind_sectors = _macro_tailwind_sectors(macro_info)
    macro_info["tailwind_sectors"] = tailwind_sectors

    # 3-Tier Categorization via SSOT Domain Engine
    dual_consensus_picks, strat1_exclusive, strat2_exclusive = classify_3tier_candidates(
        chart_data=chart_data,
        tailwind_sectors=tailwind_sectors,
        stream_mentioned_tickers=stream_mentioned_tickers
    )
    all_candidates = dual_consensus_picks + strat1_exclusive + strat2_exclusive

    portfolio = get_live_portfolio()
    _tag_wallet_and_streaks(all_candidates, portfolio, get_recommendation_streaks())

    chart_intelligence = _save_chart_files(chart_data, target_charts_dir)
    daily_history = get_daily_recommendation_history()

    # Capital regime (SPY vs SMA200, MSI fallback) -> slot count and weights
    msi_val = extract_msi_score(macro_info, default=50.0)
    capital = resolve_capital_regime(msi_score=msi_val, fetch_spy=True)
    is_bull_regime = bool(capital["is_bull_regime"])
    macro_info["msi_score"] = msi_val
    macro_info["msi_stance"] = capital["msi_stance"]
    macro_info["is_bull_regime"] = is_bull_regime
    macro_info["capital_regime_source"] = capital["regime_source"]
    macro_info["slot_weights"] = list(
        capital.get("slot_weights") or (SLOT_WEIGHTS_BULL if is_bull_regime else SLOT_WEIGHTS_BEAR)
    )

    # Dynamic leverage overlay (SPY>=SMA200 & VIX<20 → 1.5x)
    spy_snap = fetch_spy_trend_regime()
    leverage = evaluate_dynamic_leverage(
        spy_close=spy_snap.get("spy_close") or capital.get("spy_close"),
        spy_sma200=spy_snap.get("spy_sma200") or capital.get("spy_sma200"),
        vix=_resolve_vix(macro_info),
    )
    macro_info["leverage"] = leverage
    # Real SPY vs SMA200 series for the terminal's regime chart (it draws nothing without it).
    macro_info["spy_history"] = spy_snap.get("spy_history") or []

    # QQQ Composite RS dual-momentum benchmark & 20MA Trend Gate
    qqq = _qqq_benchmark()
    macro_info.update(qqq)

    # Conviction ranking & C-2 slot allocation (34/33/33)
    conviction_res = rank_and_select_top_picks(
        candidates=all_candidates,
        portfolio_equity_usd=float(portfolio.get("total_equity_usd", DEFAULT_BASE_ACCOUNT_USD)),
        msi_score=msi_val,
        is_bull_regime=is_bull_regime,
        qqq_composite_rs=qqq["qqq_composite_rs"],
    )
    holdings = portfolio.get("holdings") or []
    slot_summary = conviction_res.get("slot_summary", {})
    slot_summary["qqq_composite_rs"] = qqq["qqq_composite_rs"]
    slot_summary["qqq_close"] = qqq["qqq_close"]
    slot_summary["qqq_sma20"] = qqq["qqq_sma20"]
    slot_summary["qqq_trend_gate_pass"] = qqq["qqq_trend_gate_pass"]
    slot_summary["leverage"] = leverage
    slot_summary["cash_proxy_ticker"] = CASH_PROXY_TICKER
    slot_summary["satellite_count"] = len(satellite_holdings(holdings))
    slot_summary["proxy_holdings"] = [
        {"ticker": h.get("ticker"), "quantity": h.get("quantity"), "current_price": h.get("current_price")}
        for h in proxy_holdings(holdings)
    ]

    signal_provenance = derive_signal_provenance(
        chart_data=chart_data,
        ranked_candidates=conviction_res.get("ranked_candidates", []),
        signal_clock_et=now_us_eastern(),
    )

    payload = {
        "engine": "C-2",
        # Autopilot accepts this feed only on a later US session, preventing a
        # partially formed intraday daily candle from driving entries.
        "signal_session_date": signal_provenance["session_date"],
        "signal_is_eod_confirmed": signal_provenance["is_confirmed"],
        "signal_source_hash": signal_provenance["source_hash"],
        "signal_source_tickers": signal_provenance["source_tickers"],
        "signal_source_rows": signal_provenance["source_rows"],
        "signal_generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "risk_constitution": _risk_constitution(),
        "macro": macro_info,
        "kpis": kpis,
        "daily_history": daily_history,
        "portfolio": portfolio,
        "top_conviction_pick": conviction_res.get("top_pick"),
        "top_conviction_runner_up": conviction_res.get("runner_up"),
        "ranked_conviction_list": conviction_res.get("ranked_candidates", []),
        "slot_allocation_summary": slot_summary,
        "tier1": dual_consensus_picks,
        "tier2": strat1_exclusive,
        "tier3": strat2_exclusive,
        "chart_intelligence": chart_intelligence,
        "universe_sectors": load_universe_sectors(),
        "last_updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    }

    atomic_save_json(out_path, payload, indent=None)
    if (
        signal_provenance["is_confirmed"]
        and os.path.abspath(out_path) == os.path.abspath(OUTPUT_JSON)
    ):
        # Intraday dashboard refreshes may update dashboard_data.json, but can
        # never overwrite the last immutable confirmed-EOD entry artifact.
        atomic_save_json(CONFIRMED_EOD_JSON, payload, indent=None)

    bar_counts = [len((c or {}).get("candles") or []) for c in chart_data.values()]
    bar_min = min(bar_counts) if bar_counts else 0
    bar_max = max(bar_counts) if bar_counts else 0
    print(
        f"Successfully generated modular feed: {out_path} "
        f"(Size: {os.path.getsize(out_path)/1024:.1f} KB, Charts: {len(chart_data)} saved in {target_charts_dir}, "
        f"daily bars min={bar_min} max={bar_max})"
    )
    return payload


if __name__ == "__main__":
    build_dashboard_data()
