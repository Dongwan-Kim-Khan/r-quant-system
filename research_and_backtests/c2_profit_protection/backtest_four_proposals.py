# Repo copy of the frozen C-2 research engine (originally in the Antigravity scratch dir).
# Changes vs. the original: repo-relative paths only.
"""
AL-SANGMOO QUANT TERMINAL: 4-PROPOSAL SURVIVORSHIP-BIAS-FREE BACKTEST ENGINE
Evaluates Proposals A, B, C, D on authentic SEC Form N-PORT Point-in-Time Universe across 11 Sectors.

Proposals:
- Proposal A (Minimalist Alpha Gate): Bull 50/30/20 + Sector Alpha Gate + Mode C Exit (-7.5%) + QQQ 20MA
- Proposal B (Balanced Double Alpha): Bull 40/30/30 + Sector & Stock Alpha Gate + Mode C Exit (-7.5%) + QQQ 20MA
- Proposal C (Trend Runner): Bull 40/30/30 + Double Alpha Gate + Wide Exit (-8.0% / ATR 3.0 / Trail +18%) + QQQ 20MA
- Proposal D (High-Bar Selective Sniper): Bull 35/35/30 + Strict Alpha Gate (+5% hurdle) + Idle QLD Max + Mode C Exit
"""
from __future__ import annotations

import os
import sys
import time
import copy
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple, Any
import numpy as np
import pandas as pd

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.join(PROJECT_ROOT, "research_and_backtests"))

SCRATCH_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRATCH_DIR not in sys.path:
    sys.path.insert(0, SCRATCH_DIR)

from al_sangmoo.domain.quant.dynamic_universe import SECTOR_ETF_MAP, DYNAMIC_SLOT_QUOTAS
from c1_v1_tuning import (
    TuneSpec, TuneSleeve, Book, Position,
    download_master, ensure_qld, stock_names, align_panels, aligned_ohlc,
    composite_rs, snapshot_index, pack_tune,
    entry_signal, _fill_buy, _fill_sell, _px, proxy_mix, target_leverage,
    close_position, FEE, SLIPPAGE, INITIAL, MAX_SLOTS, CONVICTION, DRIFT_BAND, BENCH
)
from pit_sec_nport_universe import SECNportUniverseProvider
from research_and_backtests.qqq_beat_alpha_backtester import aligned_close, listed_mask

WINDOW_7Y = "2019-09-30"  # 7-Year SEC N-PORT regime start
WINDOW_3Y = "2023-08-31"  # 3-Year AI boom window


@dataclass
class ProposalSpec(TuneSpec):
    exit_mode: str = "EOD_CLOSE_WIDER"  # "EOD_CLOSE_WIDER", "INTRADAY_LOW", etc.
    emergency_stop_pct: float = -0.10
    bull_weights: Tuple[float, ...] = (0.50, 0.30, 0.20)
    sector_alpha_hurdle: float = 0.0  # rs_sector >= rs_qqq + hurdle
    stock_alpha_gate: bool = True     # rs_stock >= rs_qqq
    qqq_20ma_gate: bool = True


def decide_proposal_exit(
    entry: float,
    peak_high: float,
    close: float,
    low: float,
    kijun: float,
    atr: float,
    spec: ProposalSpec,
) -> Optional[Tuple[str, float]]:
    if entry <= 0 or close <= 0:
        return None
    
    hard = entry * (1.0 + spec.stop_pct)
    emergency = entry * (1.0 + spec.emergency_stop_pct)

    if spec.exit_mode == "INTRADAY_LOW":
        if np.isfinite(low) and low <= hard:
            return ("HARD_STOP", hard)
    elif "EOD_CLOSE" in spec.exit_mode:
        if np.isfinite(low) and low <= emergency:
            return ("EMERGENCY_STOP", emergency)
        if np.isfinite(close) and close <= hard:
            return ("EOD_STOP", close)

    # Trailing stop
    peak_gain = (peak_high - entry) / entry if peak_high > 0 else 0.0
    if peak_gain >= spec.trail_trigger:
        cands = []
        if np.isfinite(kijun) and kijun > 0:
            cands.append(kijun)
        if np.isfinite(atr) and atr > 0 and peak_high > 0:
            atr_leg = peak_high - spec.atr_mult * atr
            if atr_leg > 0:
                cands.append(atr_leg)
        floor = max(cands) if cands else 0.0
        if floor > 0 and close < floor:
            return ("TRAILING", close)
            
    return None


def run_proposal_book(
    spec: ProposalSpec,
    calendar: pd.DatetimeIndex,
    panels: Dict[str, dict],
    bench: pd.DataFrame,
    composite: Dict[str, np.ndarray],
    allowed_by_day: List[Optional[Set[str]]],
    proxy_ohlc: Dict[str, dict],
    start_i: int,
) -> Tuple[Book, TuneSleeve]:
    n = len(calendar)
    dates = [d.strftime("%Y-%m-%d") for d in calendar]
    spy = bench["spy"].to_numpy(dtype=float)
    sma200 = bench["spy_sma200"].to_numpy(dtype=float)
    vix = bench["vix"].to_numpy(dtype=float)
    book = Book(cash=INITIAL)
    sl = TuneSleeve()
    has_qld = "QLD" in proxy_ohlc and bool(np.nanmax(proxy_ohlc["QLD"]["ok"]))
    qqq_crs = composite_rs(proxy_ohlc["QQQ"]["close"]) if "QQQ" in proxy_ohlc else np.full(n, np.nan)
    
    qqq_close = proxy_ohlc["QQQ"]["close"]
    qqq_sma20 = pd.Series(qqq_close).rolling(20).mean().to_numpy()
    
    start_i = max(1, int(start_i))
    prev_lev = None

    def stock_mark(i: int, which: str) -> float:
        tot = 0.0
        for tk, pos in book.positions.items():
            p = panels[tk]
            arr = p["open"] if which == "open" else p["close"]
            px = arr[i]
            tot += pos.shares * (float(px) if np.isfinite(px) and px > 0 else pos.entry)
        return tot

    def proxy_mark(i: int, which: str) -> float:
        tot = 0.0
        for tk, pos in sl.proxy.items():
            if pos.shares <= 0:
                continue
            px = _px(proxy_ohlc[tk], i, which)
            tot += pos.shares * (px if px > 0 else pos.entry)
        return tot

    def equity_now(i: int, which: str) -> float:
        return book.cash + stock_mark(i, which) + proxy_mark(i, which)

    def sell_proxy(ticker: str, i: int, which: str, shares: Optional[float] = None) -> None:
        pos = sl.proxy.get(ticker)
        if pos is None or pos.shares <= 0:
            return
        qty = pos.shares if shares is None else min(pos.shares, shares)
        if qty <= 1e-12:
            return
        px = _px(proxy_ohlc[ticker], i, which)
        if px <= 0:
            px = pos.entry
        fill = _fill_sell(px)
        book.cash += qty * fill * (1.0 - FEE)
        sl.proxy_trades += 1
        pos.shares -= qty
        if pos.shares <= 1e-9:
            pos.shares = 0.0
            pos.entry = 0.0

    def buy_proxy(ticker: str, i: int, which: str, target_val: float) -> None:
        px_raw = _px(proxy_ohlc[ticker], i, which)
        if px_raw <= 0 or target_val < px_raw:
            return
        fill = _fill_buy(px_raw)
        budget = min(book.cash * 0.995, target_val)
        if budget < fill:
            return
        shares = (budget * (1.0 - FEE)) / fill
        cost = shares * fill
        if cost > book.cash or shares <= 0:
            return
        book.cash -= cost
        pos = sl.proxy.get(ticker)
        if pos is None:
            sl.proxy[ticker] = Position(ticker=ticker, shares=shares, entry=fill, entry_i=i, entry_date=dates[i], peak_high=fill)
        else:
            old_cost = pos.shares * pos.entry
            pos.shares += shares
            pos.entry = (old_cost + cost) / pos.shares if pos.shares > 0 else fill
        sl.proxy_trades += 1

    def set_proxy_weight(ticker: str, i: int, which: str, target_w: float, eq: float) -> None:
        target_val = eq * target_w
        pos = sl.proxy.get(ticker)
        cur_shares = pos.shares if pos else 0.0
        px = _px(proxy_ohlc[ticker], i, which)
        if px <= 0:
            return
        cur_val = cur_shares * px
        diff = target_val - cur_val
        if diff > 10.0:
            buy_proxy(ticker, i, which, diff)
        elif diff < -10.0:
            sell_proxy(ticker, i, which, shares=min(cur_shares, abs(diff) / px))

    def free_cash(i: int, needed: float) -> None:
        for ticker in ("QLD", "QQQ"):
            if book.cash >= needed:
                return
            pos = sl.proxy.get(ticker)
            if pos is None or pos.shares <= 0:
                continue
            px = _px(proxy_ohlc[ticker], i, "open")
            if px <= 0:
                continue
            gap = needed - book.cash
            shares = min(pos.shares, gap / (px * (1.0 - SLIPPAGE) * (1.0 - FEE) + 1e-12))
            sell_proxy(ticker, i, "open", shares=shares)

    def rebalance_proxy(i: int, lev: float, which: str, force: bool = False) -> None:
        eq = equity_now(i, which)
        if eq <= 0:
            return
        stock_w = stock_mark(i, which) / eq
        qqq_w, qld_w = proxy_mix(stock_w, lev, has_qld)
        cur_qqq = sl.proxy.get("QQQ")
        px_q = _px(proxy_ohlc["QQQ"], i, which) if "QQQ" in proxy_ohlc else 0.0
        q_val = cur_qqq.shares * px_q if cur_qqq and px_q > 0 else 0.0
        if q_val > eq * qqq_w:
            set_proxy_weight("QQQ", i, which, qqq_w, eq)
            set_proxy_weight("QLD", i, which, qld_w, equity_now(i, which))
        else:
            set_proxy_weight("QLD", i, which, qld_w, eq)
            set_proxy_weight("QQQ", i, which, qqq_w, equity_now(i, which))

    for i in range(start_i, n):
        asof = i - 1
        lev = target_leverage(spy[asof], sma200[asof], vix[asof])
        is_bear = (
            np.isfinite(spy[asof])
            and np.isfinite(sma200[asof])
            and sma200[asof] > 0
            and spy[asof] < sma200[asof]
        )
        if is_bear:
            max_slots = int(spec.bear_slots)
            slot_w = tuple(spec.bear_weights)
            regime = f"bear_{max_slots}slot"
        else:
            max_slots = MAX_SLOTS
            slot_w = tuple(spec.bull_weights)
            regime = "bull_lowvol" if lev > 1.0 else "bull"
        sl.regime_days[regime] += 1
        force_proxy = prev_lev is None or abs((prev_lev or 0.0) - lev) > 1e-9 or i == start_i

        # Trend gate
        qqq_gate_pass = True
        if spec.qqq_20ma_gate and asof >= 20:
            if np.isfinite(qqq_close[asof]) and np.isfinite(qqq_sma20[asof]):
                qqq_gate_pass = (qqq_close[asof] >= qqq_sma20[asof])

        # Entries
        if qqq_gate_pass and len(book.positions) < max_slots and i >= 1:
            scored: List[Tuple[float, str]] = []
            allowed = allowed_by_day[i] if allowed_by_day is not None else None
            for tk, p in panels.items():
                if tk in book.positions:
                    continue
                if allowed is not None and tk not in allowed:
                    continue
                if not p["listed"][i] or not p["listed"][i - 1]:
                    continue
                if not entry_signal(p, i - 1):
                    continue
                rs = composite[tk][i - 1] if tk in composite else np.nan
                if not np.isfinite(rs):
                    continue
                qrs = qqq_crs[i - 1]
                if spec.stock_alpha_gate and np.isfinite(qrs) and rs < qrs:
                    continue
                scored.append((float(rs), tk))
            scored.sort(reverse=True)

            n_free = max_slots - len(book.positions)
            taken = len(book.positions)
            needed = equity_now(i, "open") * float(sum(slot_w[taken : taken + n_free]))
            if needed > book.cash:
                free_cash(i, needed)

            for _, tk in scored:
                if len(book.positions) >= max_slots:
                    break
                p = panels[tk]
                raw_open = p["open"][i]
                if not np.isfinite(raw_open) or raw_open <= 0:
                    continue
                fill = _fill_buy(float(raw_open))
                slot_frac = slot_w[min(len(book.positions), len(slot_w) - 1)]
                eq_open = equity_now(i, "open")
                cap = eq_open * slot_frac
                if fill <= 0 or cap < fill:
                    continue
                if cap > book.cash:
                    free_cash(i, cap)
                budget = min(cap, book.cash * 0.995)
                shares = (budget * (1.0 - FEE)) / fill
                if shares <= 0:
                    continue
                cost = shares * fill
                if cost > book.cash:
                    continue
                book.cash -= cost
                book.positions[tk] = Position(
                    ticker=tk,
                    shares=shares,
                    entry=fill,
                    entry_i=i,
                    peak_high=max(fill, p["high"][i] if np.isfinite(p["high"][i]) else fill),
                    entry_date=dates[i],
                )

        # Exits evaluation
        for tk in list(book.positions.keys()):
            pos = book.positions[tk]
            p = panels[tk]
            if not p["listed"][i]:
                continue
            high = p["high"][i]
            if np.isfinite(high):
                pos.peak_high = max(pos.peak_high, high)
            
            res = decide_proposal_exit(
                pos.entry,
                pos.peak_high,
                p["close"][i],
                p["low"][i],
                p["kijun"][i],
                p["atr"][i],
                spec,
            )
            if not res:
                continue
            reason, raw = res
            if "STOP" in reason:
                if spec.exit_mode == "INTRADAY_LOW":
                    raw = min(p["open"][i], raw) if np.isfinite(p["open"][i]) else p["close"][i]
                sl.hard_stops += 1
            else:
                sl.trail_exits += 1
            if not np.isfinite(raw) or raw <= 0:
                continue
            close_position(book, pos, float(raw), dates[i], reason, i)

        rebalance_proxy(i, lev, "close", force=force_proxy)
        eq = equity_now(i, "close")
        book.equity.append(eq)
        book.dates.append(dates[i])
        prev_lev = lev

    last_i = n - 1
    for tk in list(book.positions.keys()):
        pos = book.positions[tk]
        px = panels[tk]["close"][last_i]
        if not np.isfinite(px) or px <= 0:
            px = pos.entry
        close_position(book, pos, float(px), dates[last_i], "EOB", last_i)
    for tk in list(sl.proxy.keys()):
        sell_proxy(tk, last_i, "close")

    return book, sl


def build_filtered_pit_universes(
    calendar: pd.DatetimeIndex,
    raw_ohlcv: Dict[str, pd.DataFrame],
    provider: SECNportUniverseProvider,
    sector_hurdle: float = 0.0,
) -> List[Optional[Set[str]]]:
    n = len(calendar)
    etf_rs = {etf: composite_rs(aligned_close(raw_ohlcv, etf, calendar)) for etf in SECTOR_ETF_MAP.values()}
    etf_ok = {etf: listed_mask(aligned_close(raw_ohlcv, etf, calendar), min_bars=15) for etf in SECTOR_ETF_MAP.values()}
    qqq_rs = composite_rs(aligned_close(raw_ohlcv, "QQQ", calendar))

    all_tickers = [t for t in provider.get_all_unique_tickers() if t in raw_ohlcv]
    stock_crs = {t: composite_rs(aligned_close(raw_ohlcv, t, calendar)) for t in all_tickers}
    stock_ok = {t: listed_mask(aligned_close(raw_ohlcv, t, calendar), min_bars=20) for t in all_tickers}

    universes: List[Optional[Set[str]]] = [None] * n

    for i in range(1, n):
        cur_date_str = calendar[i].strftime("%Y-%m-%d")
        asof = i - 1
        q_rs_val = qqq_rs[asof] if np.isfinite(qqq_rs[asof]) else -999.0

        ranked = []
        for sector, etf in SECTOR_ETF_MAP.items():
            rs = etf_rs[etf][asof] if etf_ok[etf][asof] else np.nan
            ranked.append((float(rs) if np.isfinite(rs) else -999.0, sector, etf))
        ranked.sort(reverse=True)

        picked: List[str] = []
        seen: Set[str] = set()

        for rank, (sec_rs, sector, etf) in enumerate(ranked):
            quota = DYNAMIC_SLOT_QUOTAS[rank] if rank < len(DYNAMIC_SLOT_QUOTAS) else 1
            
            # If sector is lagging QQQ + hurdle, penalize/skip quota
            if sector_hurdle > -900.0:
                if sec_rs < q_rs_val + sector_hurdle:
                    quota = min(quota, 1) # Demote lagging sector to max 1 candidate

            historical_candidates = provider.get_etf_candidates_at_date(etf, cur_date_str)
            scored = []
            for t in historical_candidates:
                if t not in stock_ok or not stock_ok[t][asof]:
                    continue
                srs = stock_crs[t][asof]
                scored.append((float(srs) if np.isfinite(srs) else -999.0, t))
            scored.sort(reverse=True)

            chosen = 0
            for _, t in scored:
                if t in seen:
                    continue
                seen.add(t)
                picked.append(t)
                chosen += 1
                if chosen >= quota or len(picked) >= 60:
                    break
            if len(picked) >= 60:
                break

        universes[i] = set(picked[:60])

    return universes


def run_all_proposals():
    print("="*105)
    print("SURVIVORSHIP-BIAS-FREE COMPREHENSIVE BACKTEST: PROPOSALS A, B, C, D (2019~2026)")
    print("="*105)

    provider = SECNportUniverseProvider()
    raw = download_master()
    raw = ensure_qld(raw)
    names = [t for t in stock_names() if t in raw]
    calendar, panels, bench = align_panels({k: v for k, v in raw.items() if k in set(names) | set(BENCH)})
    proxy_ohlc = {"QQQ": aligned_ohlc(raw, "QQQ", calendar), "QLD": aligned_ohlc(raw, "QLD", calendar)}
    composite = {t: composite_rs(p["close"]) for t, p in panels.items()}

    print("\n[Data] Generating Authentic Point-in-Time Universes from SEC N-PORT...")
    t0 = time.time()
    # Universe 1: Standard Sector Alpha Gate (Hurdle = 0)
    u_std_alpha = build_filtered_pit_universes(calendar, raw, provider, sector_hurdle=0.0)
    # Universe 2: Strict Sector Alpha Gate (Hurdle = +0.05)
    u_strict_alpha = build_filtered_pit_universes(calendar, raw, provider, sector_hurdle=0.05)
    # Universe 3: Unfiltered Raw PIT Universe (No Gate - for Baseline Mode A)
    u_raw_pit = build_filtered_pit_universes(calendar, raw, provider, sector_hurdle=-999.0)
    print(f"[Data] Universes built in {time.time() - t0:.1f}s.")

    proposals: Dict[str, Tuple[ProposalSpec, List]] = {
        "Baseline (Current M2: Intraday Low -5% Stop, No Gate)": (
            ProposalSpec("Baseline M2", bear_slots=2, bear_weights=(0.40, 0.40), bull_weights=(0.50, 0.30, 0.20),
                         stop_pct=-0.05, exit_mode="INTRADAY_LOW", stock_alpha_gate=False, qqq_20ma_gate=False),
            u_raw_pit
        ),
        "Proposal A (Minimal Alpha: 50/30/20 + Sector Gate + Mode C Exit)": (
            ProposalSpec("Proposal A", bear_slots=2, bear_weights=(0.40, 0.40), bull_weights=(0.50, 0.30, 0.20),
                         stop_pct=-0.075, emergency_stop_pct=-0.10, trail_trigger=0.15, atr_mult=2.5,
                         exit_mode="EOD_CLOSE_WIDER", stock_alpha_gate=False, qqq_20ma_gate=True),
            u_std_alpha
        ),
        "Proposal B (Balanced Double Alpha: 40/30/30 + Sector/Stock Gate + Mode C)": (
            ProposalSpec("Proposal B", bear_slots=2, bear_weights=(0.40, 0.40), bull_weights=(0.40, 0.30, 0.30),
                         stop_pct=-0.075, emergency_stop_pct=-0.10, trail_trigger=0.15, atr_mult=2.5,
                         exit_mode="EOD_CLOSE_WIDER", stock_alpha_gate=True, qqq_20ma_gate=True),
            u_std_alpha
        ),
        "Proposal C (Trend Runner: 40/30/30 + Wide Exit -8%/ATR3.0 + Double Gate)": (
            ProposalSpec("Proposal C", bear_slots=2, bear_weights=(0.40, 0.40), bull_weights=(0.40, 0.30, 0.30),
                         stop_pct=-0.080, emergency_stop_pct=-0.12, trail_trigger=0.18, atr_mult=3.0,
                         exit_mode="EOD_CLOSE_WIDER", stock_alpha_gate=True, qqq_20ma_gate=True),
            u_std_alpha
        ),
        "Proposal D (High-Bar Selective: 35/35/30 + Strict +5% Hurdle + Idle QLD)": (
            ProposalSpec("Proposal D", bear_slots=2, bear_weights=(0.40, 0.40), bull_weights=(0.35, 0.35, 0.30),
                         stop_pct=-0.075, emergency_stop_pct=-0.10, trail_trigger=0.15, atr_mult=2.5,
                         exit_mode="EOD_CLOSE_WIDER", stock_alpha_gate=True, qqq_20ma_gate=True),
            u_strict_alpha
        ),
    }

    # Evaluate on both 7-Year (2019~2026) and 3-Year AI (2023~2026)
    for window_name, win_start in [("7-YEAR N-PORT REGIME (2019-09-30 ~ 2026-08-28)", WINDOW_7Y),
                                    ("3-YEAR AI BULL WINDOW (2023-08-31 ~ 2026-08-28)", WINDOW_3Y)]:
        start_i = max(snapshot_index(calendar, win_start), 2)
        start_dt = calendar[start_i].date()
        end_dt = calendar[-1].date()
        n_days = len(calendar) - start_i
        yrs = n_days / 252.0

        q_close = bench["qqq"].iloc[start_i:].to_numpy()
        q_ret = (q_close[-1] / q_close[0] - 1.0) * 100.0
        q_cagr = ((1.0 + q_ret / 100.0) ** (1.0 / yrs) - 1.0) * 100.0
        q_pk = np.maximum.accumulate(q_close)
        q_mdd = np.min((q_close - q_pk) / q_pk) * 100.0

        print("\n" + "="*105)
        print(f"WINDOW: {window_name} | {start_dt} ~ {end_dt} ({yrs:.1f} Years) — SURVIVORSHIP-BIAS-FREE")
        print("="*105)
        print(f"Benchmark [QQQ Buy & Hold]: Total Return: {q_ret:+.1f}% | CAGR: {q_cagr:.2f}% | MDD: {q_mdd:.2f}%\n" + "-"*105)

        for name, (sp, u_pool) in proposals.items():
            bk, sl = run_proposal_book(sp, calendar, panels, bench, composite, u_pool, proxy_ohlc, start_i)
            packed = pack_tune(bk, bench, sl)
            cagr = packed["cagr_pct"]
            mdd = packed["mdd_pct"]
            tr = packed["trades"]
            hard = tr["reasons"].get("HARD_STOP", {}).get("n", 0) + tr["reasons"].get("EOD_STOP", {}).get("n", 0) + tr["reasons"].get("EMERGENCY_STOP", {}).get("n", 0)
            trail = tr["reasons"].get("TRAILING", {}).get("n", 0)
            alpha = cagr - q_cagr
            
            print(f"[{name}]")
            print(f"  * CAGR: {cagr:5.2f}% (vs QQQ Alpha: {alpha:+5.2f}%p) | MDD: {mdd:6.2f}% (vs QQQ: {mdd - q_mdd:+5.2f}%p)")
            print(f"  * Total Trades: {tr['n']:3} | Win Rate: {tr['win_rate']:5.2f}% | Profit Factor: {tr['profit_factor']:5.3f} | Avg Hold: {tr['avg_bars']:4.1f}d")
            print(f"  * Stops Hit: {hard:3} times | Trailing Exits: {trail:3} times")
            print("-" * 105)


if __name__ == "__main__":
    run_all_proposals()
