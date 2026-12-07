# Repo copy of the frozen C-2 research engine (originally in the Antigravity scratch dir).
# Changes vs. the original: repo-relative paths only and the opt-in `standalone_kijun_exit` flag (default off).
"""
AL-SANGMOO QUANT TERMINAL: PROPOSAL C EVOLUTION MATRIX (C-1, C-2, C-3, C-4)
Tested on authentic 543-Stock SEC Form N-PORT Point-in-Time Universe (2019-2026).

Baseline: Proposal C (CAGR 24.42%, MDD -39.19%)

Variants:
- C-1 (Breakeven Lock & Tiered Trailing): Move stop to Entry+1% at +12% gain; tighten to 2.2 ATR at +25%.
- C-2 (Macro Bear Shield): In Bear (SPY < SMA200), idle proxy switches to 0.0x QQQ (100% Cash) instead of 1.0x QQQ.
- C-3 (Momentum Acceleration): Requires RS_1M >= RS_3M (accelerating momentum, no peaking stocks).
- C-4 (Master Synthesis): C-1 (Breakeven) + C-2 (Bear Shield) + C-3 (RS Acceleration) combined.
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
    align_panels, aligned_ohlc, composite_rs, snapshot_index, pack_tune,
    entry_signal, _fill_buy, _fill_sell, _px, proxy_mix, target_leverage,
    close_position, FEE, SLIPPAGE, INITIAL, MAX_SLOTS, DRIFT_BAND, BENCH
)
from pit_sec_nport_universe import SECNportUniverseProvider
from research_and_backtests.qqq_beat_alpha_backtester import aligned_close, listed_mask, rolling_rs, RS_LB

WINDOW_7Y = "2019-09-30"
WINDOW_3Y = "2023-08-31"


@dataclass
class CVariantSpec(TuneSpec):
    exit_mode: str = "EOD_CLOSE_WIDER"
    stop_pct: float = -0.080
    emergency_stop_pct: float = -0.12
    trail_trigger: float = 0.18
    atr_mult: float = 3.0
    bull_weights: Tuple[float, ...] = (0.40, 0.30, 0.30)
    bear_weights: Tuple[float, ...] = (0.25, 0.25)
    bear_proxy_exposure: float = 1.0  # 1.0 = 100% QQQ (Standard), 0.0 = 100% Cash
    breakeven_trigger: float = 0.0    # e.g. 0.12 = at +12% gain, move stop to entry
    tiered_trail_trigger: float = 0.0 # e.g. 0.25 = at +25% gain, tighten ATR to 2.2
    tiered_atr_mult: float = 2.2
    require_rs_acceleration: bool = False
    qqq_20ma_gate: bool = True
    # Added for the 2026-10-24 study: C1-M2-style exit on an EOD close below Kijun-26
    # while the trailing stop is not yet active (C-2 keeps Kijun only as a trail floor).
    standalone_kijun_exit: bool = False


def decide_variant_exit(
    entry: float,
    peak_high: float,
    close: float,
    low: float,
    kijun: float,
    atr: float,
    spec: CVariantSpec,
) -> Optional[Tuple[str, float]]:
    if entry <= 0 or close <= 0:
        return None
    
    peak_gain = (peak_high - entry) / entry if peak_high > 0 else 0.0
    emergency = entry * (1.0 + spec.emergency_stop_pct)

    # 1. Catastrophic intraday plunge emergency stop
    if np.isfinite(low) and low <= emergency:
        return ("EMERGENCY_STOP", emergency)

    # 2. Dynamic Hard Stop (with Breakeven Lock)
    current_hard_stop = entry * (1.0 + spec.stop_pct)
    if spec.breakeven_trigger > 0 and peak_gain >= spec.breakeven_trigger:
        # Move stop to Entry Price + 1%
        current_hard_stop = max(current_hard_stop, entry * 1.01)

    if np.isfinite(close) and close <= current_hard_stop:
        reason = "BREAKEVEN_STOP" if current_hard_stop > entry else "EOD_STOP"
        return (reason, close)

    # 3. Trailing Stop
    trail_active = peak_gain >= spec.trail_trigger
    if (
        spec.standalone_kijun_exit
        and not trail_active
        and np.isfinite(kijun)
        and kijun > 0
        and np.isfinite(close)
        and close < kijun
    ):
        return ("KIJUN_EXIT", close)
    if trail_active:
        cands = []
        if np.isfinite(kijun) and kijun > 0:
            cands.append(kijun)
        if np.isfinite(atr) and atr > 0 and peak_high > 0:
            # Check tiered tightening
            effective_atr_mult = spec.atr_mult
            if spec.tiered_trail_trigger > 0 and peak_gain >= spec.tiered_trail_trigger:
                effective_atr_mult = spec.tiered_atr_mult
            atr_leg = peak_high - effective_atr_mult * atr
            if atr_leg > 0:
                cands.append(atr_leg)
        floor = max(cands) if cands else 0.0
        if floor > 0 and close < floor:
            return ("TRAILING", close)
            
    return None


def run_variant_book(
    spec: CVariantSpec,
    calendar: pd.DatetimeIndex,
    panels: Dict[str, dict],
    bench: pd.DataFrame,
    composite: Dict[str, np.ndarray],
    rs_1m_map: Dict[str, np.ndarray],
    rs_3m_map: Dict[str, np.ndarray],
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
        is_bear = (
            np.isfinite(spy[asof])
            and np.isfinite(sma200[asof])
            and sma200[asof] > 0
            and spy[asof] < sma200[asof]
        )
        
        # Calculate target leverage with Bear Shield option
        if is_bear:
            lev = spec.bear_proxy_exposure  # 1.0 (default QQQ) or 0.0 (Cash Shield)
            max_slots = int(spec.bear_slots)
            slot_w = tuple(spec.bear_weights)
            regime = f"bear_{max_slots}slot"
        else:
            lev = target_leverage(spy[asof], sma200[asof], vix[asof])
            max_slots = len(spec.bull_weights)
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
                if np.isfinite(qrs) and rs < qrs:
                    continue
                
                # Check RS acceleration (C-3): RS 1M >= RS 3M
                if spec.require_rs_acceleration:
                    r1 = rs_1m_map[tk][i - 1] if tk in rs_1m_map else np.nan
                    r3 = rs_3m_map[tk][i - 1] if tk in rs_3m_map else np.nan
                    if not (np.isfinite(r1) and np.isfinite(r3) and r1 >= r3):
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
            
            res = decide_variant_exit(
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


def run_c_evolution_matrix():
    print("="*105)
    print("PROPOSAL C EVOLUTION MATRIX: C-1, C-2, C-3, C-4 (FULL 543-STOCK SEC N-PORT PIT UNIVERSE)")
    print("="*105)

    raw = pd.read_pickle(os.path.join(PROJECT_ROOT, "data", "backtest_cache", "nport_full_530_ohlcv.pkl"))
    provider = SECNportUniverseProvider()
    calendar, panels, bench = align_panels(raw)
    print(f"[Data] Loaded {len(panels)} active stocks, {len(calendar)} trading days.")

    proxy_ohlc = {"QQQ": aligned_ohlc(raw, "QQQ", calendar), "QLD": aligned_ohlc(raw, "QLD", calendar)}
    composite = {t: composite_rs(p["close"]) for t, p in panels.items()}
    
    # Precompute rolling RS 1M and 3M for acceleration checks
    rs_1m_map = {t: rolling_rs(p["close"], RS_LB[0]) for t, p in panels.items()}
    rs_3m_map = {t: rolling_rs(p["close"], RS_LB[1]) for t, p in panels.items()}

    print("[Data] Building PIT universes from SEC N-PORT filings...")
    from backtest_four_proposals import build_filtered_pit_universes
    u_pit_full = build_filtered_pit_universes(calendar, raw, provider, sector_hurdle=0.0)

    specs = {
        "Proposal C (Current Champion: 40/30/30, Wide Stop -8%, ATR 3.0)": CVariantSpec(
            "Proposal C", bull_weights=(0.40, 0.30, 0.30), stop_pct=-0.080, emergency_stop_pct=-0.12,
            trail_trigger=0.18, atr_mult=3.0, bear_proxy_exposure=1.0, breakeven_trigger=0.0,
            require_rs_acceleration=False
        ),
        "Proposal C-1 (Breakeven Lock & Tiered Trailing: +12% Lock, +25% ATR 2.2)": CVariantSpec(
            "Proposal C-1", bull_weights=(0.40, 0.30, 0.30), stop_pct=-0.080, emergency_stop_pct=-0.12,
            trail_trigger=0.18, atr_mult=3.0, bear_proxy_exposure=1.0, breakeven_trigger=0.12,
            tiered_trail_trigger=0.25, tiered_atr_mult=2.2, require_rs_acceleration=False
        ),
        "Proposal C-2 (Macro Bear Shield: SPY < SMA200 -> 100% Cash Defense)": CVariantSpec(
            "Proposal C-2", bull_weights=(0.40, 0.30, 0.30), stop_pct=-0.080, emergency_stop_pct=-0.12,
            trail_trigger=0.18, atr_mult=3.0, bear_proxy_exposure=0.0, breakeven_trigger=0.0,
            require_rs_acceleration=False
        ),
        "Proposal C-3 (Momentum Acceleration: RS_1M >= RS_3M Only)": CVariantSpec(
            "Proposal C-3", bull_weights=(0.40, 0.30, 0.30), stop_pct=-0.080, emergency_stop_pct=-0.12,
            trail_trigger=0.18, atr_mult=3.0, bear_proxy_exposure=1.0, breakeven_trigger=0.0,
            require_rs_acceleration=True
        ),
        "Proposal C-4 (Master Synthesis: C-1 Lock + C-2 Bear Shield + C-3 Accel)": CVariantSpec(
            "Proposal C-4", bull_weights=(0.40, 0.30, 0.30), stop_pct=-0.080, emergency_stop_pct=-0.12,
            trail_trigger=0.18, atr_mult=3.0, bear_proxy_exposure=0.0, breakeven_trigger=0.12,
            tiered_trail_trigger=0.25, tiered_atr_mult=2.2, require_rs_acceleration=True
        ),
    }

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
        print(f"WINDOW: {window_name} | {start_dt} ~ {end_dt} ({yrs:.1f} Years) — 100% SURVIVORSHIP-BIAS-FREE")
        print("="*105)
        print(f"Benchmark [QQQ Buy & Hold]: Total Return: {q_ret:+.1f}% | CAGR: {q_cagr:.2f}% | MDD: {q_mdd:.2f}%\n" + "-"*105)

        for name, sp in specs.items():
            bk, sl = run_variant_book(sp, calendar, panels, bench, composite, rs_1m_map, rs_3m_map, u_pit_full, proxy_ohlc, start_i)
            packed = pack_tune(bk, bench, sl)
            cagr = packed["cagr_pct"]
            mdd = packed["mdd_pct"]
            tr = packed["trades"]
            hard = tr["reasons"].get("HARD_STOP", {}).get("n", 0) + tr["reasons"].get("EOD_STOP", {}).get("n", 0) + tr["reasons"].get("EMERGENCY_STOP", {}).get("n", 0) + tr["reasons"].get("BREAKEVEN_STOP", {}).get("n", 0)
            be_count = tr["reasons"].get("BREAKEVEN_STOP", {}).get("n", 0)
            trail = tr["reasons"].get("TRAILING", {}).get("n", 0)
            alpha = cagr - q_cagr
            calmar = abs(cagr / mdd) if abs(mdd) > 1e-9 else 0.0
            
            be_str = f" (BE: {be_count})" if be_count > 0 else ""
            print(f"[{name}]")
            print(f"  * CAGR: {cagr:5.2f}% (vs QQQ Alpha: {alpha:+5.2f}%p) | MDD: {mdd:6.2f}% (vs QQQ: {mdd - q_mdd:+5.2f}%p) | Calmar: {calmar:.2f}")
            print(f"  * Trades: {tr['n']:3} | Win Rate: {tr['win_rate']:5.2f}% | Profit Factor: {tr['profit_factor']:5.3f} | Avg Hold: {tr['avg_bars']:4.1f}d")
            print(f"  * Stops Hit: {hard:3} times{be_str} | Trailing Exits: {trail:3} times")
            print("-" * 105)


if __name__ == "__main__":
    run_c_evolution_matrix()
