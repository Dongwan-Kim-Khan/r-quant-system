"""Summaries for run_profit_protection_study results: full window, sub-periods, years, exits."""
import os
import pickle
import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
res = pickle.load(open(os.path.join(HERE, "results.pkl"), "rb"))
qqq = pd.Series(res["bench_qqq"].to_numpy(), index=pd.to_datetime(res["dates"]))
names = [k for k in res if k not in ("bench_qqq", "dates")]


def stats(s: pd.Series):
    s = s.dropna()
    yrs = max((s.index[-1] - s.index[0]).days / 365.25, 1e-9)
    cagr = (s.iloc[-1] / s.iloc[0]) ** (1 / yrs) - 1
    mdd = (s / s.cummax() - 1).min()
    return cagr * 100, mdd * 100


periods = {
    "7y 2019-09~2026-08": ("2019-09-30", "2026-12-31"),
    "2019-09~2022-12 (2020 crash, 2022 bear)": ("2019-09-30", "2022-12-31"),
    "2023-01~2026-08 (AI bull)": ("2023-01-01", "2026-12-31"),
}
curves = {n: pd.Series(res[n]["equity"], index=pd.to_datetime(res[n]["dates"])) for n in names}

print("== Full-run metrics (engine pack_tune)")
for n in names:
    r = res[n]
    print(f"  {n:22} CAGR {r['cagr']:6.2f}% | MDD {r['mdd']:7.2f}% | PF {r['pf']:.3f} | N {r['n']:3} | win {r['win']:5.2f}% | exits {r['reasons']}")

print("\n== Sub-periods (CAGR / MDD from the equity curve)")
for label, (a, b) in periods.items():
    qc, qm = stats(qqq.loc[a:b])
    row = [f"QQQ {qc:6.2f}%/{qm:6.2f}%"]
    for n in names:
        c, m = stats(curves[n].loc[a:b])
        row.append(f"{n} {c:6.2f}%/{m:6.2f}%")
    print(f"  {label}:\n    " + "\n    ".join(row))

print("\n== Calendar-year returns (%)")
yr = {}
for n in names:
    s = curves[n]
    yr[n] = s.groupby(s.index.year).last() / s.groupby(s.index.year).first() - 1
q = qqq.groupby(qqq.index.year).last() / qqq.groupby(qqq.index.year).first() - 1
tbl = pd.DataFrame({**{n: yr[n] * 100 for n in names}, "QQQ": q * 100}).round(1)
print(tbl.to_string())
base = "C-2 baseline"
for n in names:
    if n == base:
        continue
    diff = (yr[n] - yr[base]) * 100
    print(f"  {n}: beats baseline in {int((diff > 0).sum())}/{len(diff)} years | yearly diff {diff.round(1).to_dict()}")

print("\n== Satellite trades: winners kept vs cut")
for n in names:
    t = pd.DataFrame(res[n]["trades"])
    t = t[~t["ticker"].isin(["QQQ", "QLD"])]
    big = (t["pnl_pct"] >= 30).sum()
    print(f"  {n:22} trades {len(t):3} | >=+30%: {big:2} | avg win {t.loc[t.pnl_pct > 0, 'pnl_pct'].mean():6.2f}% | "
          f"avg loss {t.loc[t.pnl_pct <= 0, 'pnl_pct'].mean():6.2f}% | best {t['pnl_pct'].max():6.1f}% | "
          f"sum of trade % {t['pnl_pct'].sum():7.1f}")
