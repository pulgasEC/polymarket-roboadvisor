"""Walk-forward prototype of two composite wallet indices (Rentabilidad, Actividad). Analysis only."""
import json, os, sqlite3, sys, numpy as np, pandas as pd
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ext_kpis import WI, build_kpi_rows, ext_kpis, rank_scores, pooled_pca, walk_forward, load_positions, EXT_KPIS, LABELS
from scipy import stats
df = load_positions()
DAY = 86400.0
data_end = df.first_entry_at.max()
FORM, OUT, MIN_BETS = 90, 30, 30
cutoffs = pd.date_range('2026-05-15', '2026-10-14', freq='15D', tz='UTC').append(pd.DatetimeIndex([pd.Timestamp('2026-10-14', tz='UTC')])).unique()
cutoffs = [t for t in cutoffs if t.timestamp() + OUT * DAY <= data_end + DAY]

K = build_kpi_rows(df, cutoffs, FORM, OUT, MIN_BETS)
import os
VARIANT = os.environ.get('VARIANT', 'base')
if VARIANT == 'base':
    R_KPIS = {'pnl': 1, 'top3': -1, 'mean_ret': 1, 'roi': 1}      # +1 higher is better, -1 penalty
    A_KPIS = {'bets_wk': 1, 'active_days': 1, 'markets': 1, 'recency': -1}
else:  # 'lean': drop the collinear/negative-IC parts (exploratory: chosen after seeing the base run)
    R_KPIS = {'mean_ret': 1, 'roi': 1}
    A_KPIS = {'bets_wk': 1, 'active_days': 1}
for col, sign in {**R_KPIS, **A_KPIS}.items():
    K[f's_{col}'] = K.groupby('cutoff')[col].rank(pct=True, ascending=(sign > 0))
K['R'] = K[[f's_{k}' for k in R_KPIS]].mean(axis=1)
K['A'] = K[[f's_{k}' for k in A_KPIS]].mean(axis=1)
for col in ('R', 'A'):  # rescale to exactly 0..1 within each cutoff
    K[col] = K.groupby('cutoff')[col].transform(lambda s: (s - s.min()) / (s.max() - s.min()))
K.to_csv(f'{WI}/kpis_{VARIANT}.csv', index=False)

# Collinearity (pooled, rank-based)
allk = ['pnl', 'top3', 'gini', 'kurt', 'mean_ret', 'roi', 'bets_wk', 'active_days', 'markets', 'recency']
spear = K[allk].rank().corr(method='pearson').round(3)
def vif(cols):
    X = K[cols].rank().values; X = (X - X.mean(0)) / X.std(0); out = {}
    for i, col in enumerate(cols):
        y, Z = X[:, i], np.delete(X, i, 1); Z = np.c_[np.ones(len(Z)), Z]
        beta = np.linalg.lstsq(Z, y, rcond=None)[0]; r2 = 1 - ((y - Z @ beta) ** 2).sum() / ((y - y.mean()) ** 2).sum()
        out[col] = round(1 / (1 - r2), 2)
    return out
def pca(cols):
    X = K[cols].rank().values; X = (X - X.mean(0)) / X.std(0)
    vals, vecs = np.linalg.eigh(np.corrcoef(X.T)); order = vals.argsort()[::-1]
    return dict(explained=(vals[order] / vals.sum()).round(3).tolist(), loadings={c: vecs[:, order][i, :2].round(3).tolist() for i, c in enumerate(cols)})
coll = dict(spearman=spear.to_dict(), vif_R=vif(list(R_KPIS)), vif_A=vif(list(A_KPIS)), vif_all=vif(list(R_KPIS) + list(A_KPIS)),
            pca_R=pca(list(R_KPIS)), pca_A=pca(list(A_KPIS)), corr_RA=round(stats.spearmanr(K.R, K.A).statistic, 3),
            conc_alt=dict(top3_gini=round(stats.spearmanr(K.top3, K.gini).statistic, 3), top3_kurt=round(stats.spearmanr(K['top3'], K['kurt'], nan_policy='omit').statistic, 3)))

# Predictive check: Spearman of each score with next-30d ROI, per cutoff then averaged
pred = {}
for col in [f's_{k}' for k in {**R_KPIS, **A_KPIS}] + ['R', 'A']:
    v = [stats.spearmanr(g[col], g.out_roi, nan_policy='omit').statistic for _, g in K[K.out_bets >= 5].groupby('cutoff')]
    pred[col] = dict(mean_ic=round(float(np.nanmean(v)), 3), positive_folds=int(np.sum(np.array(v) > 0)), folds=len(v))

# Threshold grid
E = K[K.out_bets >= 5].copy()
grid_vals = np.round(np.arange(0, 0.96, 0.05), 2)
def evaluate(sub):
    if sub.empty: return dict(n=0, roi_eq=np.nan, hit=np.nan, bet_ret=np.nan)
    return dict(n=len(sub), roi_eq=sub.out_roi.mean(), hit=(sub.out_roi > 0).mean(), bet_ret=np.average(sub.out_mean_ret, weights=sub.out_bets))
grid = []
for r in grid_vals:
    for a in grid_vals:
        per = [evaluate(g[(g.R >= r) & (g.A >= a)]) | dict(cutoff=cut) for cut, g in E.groupby('cutoff')]
        P = pd.DataFrame(per)
        grid.append(dict(r=float(r), a=float(a), avg_n=P.n.mean(), roi_eq=P.roi_eq.mean(), hit=P.hit.mean(), bet_ret=P.bet_ret.mean(), folds_pos=int((P.roi_eq > 0).sum())))
G = pd.DataFrame(grid)
base = pd.DataFrame([evaluate(g) | dict(cutoff=cut) for cut, g in E.groupby('cutoff')])

# Honest walk-forward: pick (r,a) on past folds only (avg_n 30..50 there), apply to the next fold
folds = sorted(E.cutoff.unique()); wf = []
for k in range(2, len(folds)):
    past = E[E.cutoff.isin(folds[:k])]; best = None
    for r in grid_vals:
        for a in grid_vals:
            per = [evaluate(g[(g.R >= r) & (g.A >= a)]) for _, g in past.groupby('cutoff')]
            n = np.mean([p['n'] for p in per]); score = np.nanmean([p['roi_eq'] for p in per])
            if 30 <= n <= 50 and (best is None or score > best[2]): best = (r, a, score)
    if best is None: continue
    cur = E[E.cutoff == folds[k]]
    sel = evaluate(cur[(cur.R >= best[0]) & (cur.A >= best[1])]); allw = evaluate(cur)
    wf.append(dict(cutoff=folds[k], r=float(best[0]), a=float(best[1]), n=sel['n'], roi_sel=sel['roi_eq'], roi_all=allw['roi_eq'], hit_sel=sel['hit'], hit_all=allw['hit'], n_all=allw['n']))
summary = dict(
    universe_wallets=int(df.wallet.nunique()), positions=int(len(df)), cutoffs=[str(x) for x in folds], form_days=FORM, out_days=OUT, min_bets=MIN_BETS,
    eligible_per_cutoff=K.groupby('cutoff').size().to_dict(), evaluable_per_cutoff=E.groupby('cutoff').size().to_dict(),
    data_end=pd.Timestamp(data_end, unit='s', tz='UTC').strftime('%Y-%m-%d'),
    base=dict(avg_n=base.n.mean(), roi_eq=base.roi_eq.mean(), hit=base.hit.mean(), bet_ret=base.bet_ret.mean()),
    coll=coll, pred=pred, wf=wf,
    grid_near40=G[(G.avg_n >= 35) & (G.avg_n <= 45)].sort_values('roi_eq', ascending=False).head(12).round(4).to_dict('records'),
    grid=G.round(4).to_dict('records'))
if VARIANT == 'base':  # broader profitability KPIs + PCA (pooled view and leakage-free walk-forward)
    S = rank_scores(K)
    summary['ext'] = dict(kpis=list(EXT_KPIS), labels=LABELS, signs=EXT_KPIS,
                          coverage={k: float(K[k].notna().mean()) for k in EXT_KPIS},
                          spearman=S.corr(method='spearman').round(3).to_dict(),
                          pca=pooled_pca(S), wf=walk_forward(K, S))
latest = K[K.cutoff == K.cutoff.max()].sort_values('R', ascending=False)
summary['latest'] = [dict(wallet=f"{w[:6]}…{w[-4:]}", R=round(r, 3), A=round(a, 3), roi=round(ro, 4), top3=round(t3, 3), bets_wk=round(b, 1))
                     for w, r, a, ro, t3, b in latest[['wallet', 'R', 'A', 'roi', 'top3', 'bets_wk']].itertuples(index=False)]
json.dump(summary, open(f'{WI}/summary_{VARIANT}.json', 'w'), default=lambda o: None if (isinstance(o, float) and np.isnan(o)) else (float(o) if isinstance(o, (np.floating, np.integer)) else str(o)), indent=1)
print(VARIANT); print(json.dumps({k: summary[k] for k in ('universe_wallets', 'positions', 'cutoffs', 'eligible_per_cutoff', 'evaluable_per_cutoff', 'base', 'wf', 'pred')}, default=str, indent=1))
print('near40', summary['grid_near40'][:5]); print('vif', coll['vif_R'], coll['vif_A'], 'corrRA', coll['corr_RA'], coll['conc_alt']); print('pcaR', coll['pca_R']['explained'], 'pcaA', coll['pca_A']['explained'])
