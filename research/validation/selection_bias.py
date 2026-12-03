"""How much of the copy edge comes from WHO is in the wallet universe (survivorship) vs the R selection.

The universe (backtest.universe: 145 wallets) was pulled from Polymarket leaderboards (month/week/all, PNL/VOLUME)
in Nov 2026, i.e. wallets that look good *at the end* of the backtest. R picks inside it are point-in-time, the
universe is not. Here, on one simple fill model for everyone (copy price 30 s after the first fill + 1 tick, the
prices table, $1 per entry, held to resolution, no cash limit), per 10-day window:
  R15 (the backtest picks) vs ALL universe wallets vs 300 random draws of 15 universe wallets active in the window;
plus the wallets' own return at their first-fill price, by period (survivorship shows up as a universe that wins
everywhere, most in the months closest to the leaderboard snapshot). Writes WI/validation/selection_bias.json.
"""
import json, os, random, sys
import numpy as np, pandas as pd
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'wallet_indices'))
sys.path.insert(0, os.path.join(HERE, '..', '..'))
import copy_metrics as CM  # noqa: E402
from ext_kpis import WI, DAY  # noqa: E402


def roi(g, col='cret30'):
    g = g[g[col].notna()]
    if not len(g):
        return np.nan, 0
    return float(g[col].mean()), len(g)     # $1 per entry -> mean return = ROI


def main():
    E, _ = CM.load_entries(light=True)
    E = E[E.res.notna()].copy()
    tick = np.where((E.q30 < 0.04) | (E.q30 > 0.96), 0.001, 0.01)
    q = E.q30 + tick
    E['cret30'] = np.where(q < 0.99, E.res / q - 1, np.nan)
    E['wret'] = E.res / E.p0 - 1
    picks = json.load(open(WI + '/delay_picks.json'))
    cuts = sorted(picks)
    T = [pd.Timestamp(c, tz='UTC').timestamp() for c in cuts]
    rng = random.Random(7)
    rows = []
    for i, c in enumerate(cuts):
        if not picks[c]:
            continue
        a = T[i]; b = T[i + 1] if i + 1 < len(T) else a + 10 * DAY
        W = E[(E.ts >= a) & (E.ts < b)]
        active = sorted(W.wallet.unique())
        r15, n15 = roi(W[W.wallet.isin(picks[c])])
        rall, nall = roi(W)
        rand = []
        for _ in range(300):
            ws = rng.sample(active, min(15, len(active)))
            rand.append(roi(W[W.wallet.isin(ws)])[0])
        rand = [x for x in rand if x == x]
        rows.append(dict(cutoff=c, R15=r15, n_R15=n15, ALL=rall, n_ALL=nall, RAND_med=float(np.median(rand)) if rand else None,
                         RAND_p90=float(np.percentile(rand, 90)) if rand else None,
                         R15_pctile=float(np.mean([x < r15 for x in rand])) if rand and r15 == r15 else None,
                         wret_ALL=float(W.wret.mean()), active=len(active)))
    D = pd.DataFrame(rows)
    D['period'] = pd.cut(pd.to_datetime(D.cutoff), [pd.Timestamp('2026-01-01'), pd.Timestamp('2026-07-01'),
                                                     pd.Timestamp('2026-10-01'), pd.Timestamp('2027-01-01')],
                         labels=['Mar-Jun', 'Jul-Sep', 'Oct-Nov'])
    per = D.groupby('period', observed=True)[['R15', 'ALL', 'RAND_med', 'wret_ALL', 'R15_pctile']].mean()
    print(D.round(4).to_string(index=False))
    print(per.round(4).to_string())
    tot = dict(R15=float(D.R15.mean()), ALL=float(D.ALL.mean()), RAND_med=float(D.RAND_med.mean()),
               R15_beats_rand_median_windows=int((D.R15 > D.RAND_med).sum()), windows=len(D))
    print(tot)
    os.makedirs(WI + '/validation', exist_ok=True)
    json.dump(dict(windows=D.astype({'period': str}).to_dict('records'), by_period=per.reset_index().astype({'period': str}).to_dict('records'),
                   total=tot), open(WI + '/validation/selection_bias.json', 'w'), indent=1, default=float)


if __name__ == '__main__':
    main()
