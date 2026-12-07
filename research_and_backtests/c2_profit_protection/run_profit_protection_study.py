"""
C-2 vs (1) breakeven lock after +10% and (2) standalone Kijun exit, on the frozen C-2
7-year N-PORT PIT setup (same data, universe, friction and engine as test_four_c_candidates).
Writes per-variant equity/trades to results.pkl next to this file.
"""
import os
import sys
import time
import pickle

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.join(PROJECT_ROOT, "research_and_backtests"))
sys.path.insert(0, HERE)  # our copies of the engine win over any other path

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from c1_v1_tuning import align_panels, aligned_ohlc, composite_rs, snapshot_index, pack_tune  # noqa: E402
from research_and_backtests.qqq_beat_alpha_backtester import rolling_rs, RS_LB  # noqa: E402
import backtest_c_variants as engine  # noqa: E402
from backtest_c_variants import CVariantSpec, run_variant_book  # noqa: E402
from pit_sec_nport_universe import SECNportUniverseProvider  # noqa: E402
from backtest_four_proposals import build_filtered_pit_universes  # noqa: E402

assert os.path.dirname(os.path.abspath(engine.__file__)) == HERE, engine.__file__

C2 = dict(bull_weights=(0.34, 0.33, 0.33), stop_pct=-0.070, emergency_stop_pct=-0.10,
          trail_trigger=0.18, atr_mult=3.0)
VARIANTS = {
    "C-2 baseline": CVariantSpec("C-2", **C2),
    "(1) breakeven @+10%": CVariantSpec("C-2+BE10", breakeven_trigger=0.10, **C2),
    "(2) kijun exit": CVariantSpec("C-2+KIJUN", standalone_kijun_exit=True, **C2),
    # sensitivity around (1): is +10% on a plateau or a needle?
    "BE @+8%": CVariantSpec("C-2+BE8", breakeven_trigger=0.08, **C2),
    "BE @+12%": CVariantSpec("C-2+BE12", breakeven_trigger=0.12, **C2),
    "BE @+15%": CVariantSpec("C-2+BE15", breakeven_trigger=0.15, **C2),
}
only = [a for a in sys.argv[1:]]

t0 = time.time()
raw = pd.read_pickle(os.path.join(PROJECT_ROOT, "data", "backtest_cache", "nport_full_530_ohlcv.pkl"))
provider = SECNportUniverseProvider()
calendar, panels, bench = align_panels(raw)
proxy_ohlc = {"QQQ": aligned_ohlc(raw, "QQQ", calendar), "QLD": aligned_ohlc(raw, "QLD", calendar)}
composite = {t: composite_rs(p["close"]) for t, p in panels.items()}
rs_1m_map = {t: rolling_rs(p["close"], RS_LB[0]) for t, p in panels.items()}
rs_3m_map = {t: rolling_rs(p["close"], RS_LB[1]) for t, p in panels.items()}
u_pit_full = build_filtered_pit_universes(calendar, raw, provider, sector_hurdle=0.0)
start_i = max(snapshot_index(calendar, "2019-09-30"), 2)
print(f"setup {time.time() - t0:.0f}s | {calendar[start_i].date()} ~ {calendar[-1].date()}", flush=True)

out = {"bench_qqq": bench["qqq"].iloc[start_i:], "dates": [d.strftime("%Y-%m-%d") for d in calendar[start_i:]]}
for name, spec in VARIANTS.items():
    if only and not any(o in name for o in only):
        continue
    t1 = time.time()
    bk, sl = run_variant_book(spec, calendar, panels, bench, composite, rs_1m_map, rs_3m_map, u_pit_full, proxy_ohlc, start_i)
    pk = pack_tune(bk, bench, sl)
    tr = pk["trades"]
    out[name] = {"equity": list(bk.equity), "dates": list(bk.dates), "trades": list(bk.trades),
                 "cagr": pk["cagr_pct"], "mdd": pk["mdd_pct"], "pf": tr["profit_factor"], "n": tr["n"],
                 "win": tr["win_rate"], "reasons": {k: v.get("n") for k, v in tr["reasons"].items()},
                 "sleeve": pk.get("sleeve")}
    print(f"[{name}] CAGR {pk['cagr_pct']:.2f}% | MDD {pk['mdd_pct']:.2f}% | PF {tr['profit_factor']:.3f} | "
          f"N {tr['n']} | win {tr['win_rate']:.2f}% | {time.time() - t1:.0f}s", flush=True)
    with open(os.path.join(HERE, "results.pkl"), "wb") as fh:
        pickle.dump(out, fh)
print(f"done {time.time() - t0:.0f}s")
