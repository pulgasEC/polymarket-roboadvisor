"""Broader per-wallet profitability KPIs and a leakage-free walk-forward PCA (analysis only)."""
import os
import sqlite3
import numpy as np
import pandas as pd
from scipy import stats

DAY = 86400.0
# +1: higher is better; -1: lower is better (ranked inverted before PCA)
EXT_KPIS = {
    'pnl': 1, 'roi': 1, 'mean_ret': 1, 'median_ret': 1, 'top3': -1,
    'sharpe_bet': 1, 'sharpe_day': 1, 'sortino_day': 1, 'max_dd': -1, 'calmar': 1,
    'profit_factor': 1, 'payoff': 1, 'expectancy_r': 1, 'win_rate': 1, 'edge_price': 1,
    'edge_low': 1, 'edge_mid': 1, 'edge_high': 1, 'pos_weeks': 1, 'pos_months': 1,
    'vol_week_roi': -1, 'std_month_roi': -1, 'tail_ratio': 1, 'omega': 1, 'kelly_growth': 1,
}
LABELS = dict(
    pnl='P&L', roi='ROI', mean_ret='Retorno medio/apuesta', median_ret='Retorno mediano/apuesta', top3='Concentración top-3',
    sharpe_bet='Sharpe por apuesta', sharpe_day='Sharpe diario', sortino_day='Sortino diario', max_dd='Máx. drawdown',
    calmar='Calmar', profit_factor='Profit factor', payoff='Payoff (gan. media/pérd. media)', expectancy_r='Esperanza (R)',
    win_rate='Tasa de acierto', edge_price='Edge vs precio', edge_low='Edge precio <0.30', edge_mid='Edge precio 0.30–0.70',
    edge_high='Edge precio >0.70', pos_weeks='% semanas positivas', pos_months='% meses positivos',
    vol_week_roi='Volatilidad ROI semanal', std_month_roi='Desv. ROI mensual', tail_ratio='Tail ratio', omega='Omega(0)',
    kelly_growth='Crecimiento log Kelly')
KELLY_F = np.linspace(0.0, 1.0, 41)
# Research scratch data (not iCloud, not /tmp: macOS purges /tmp after a few days)
WI = os.environ.get('WI_DIR', os.path.expanduser('~/Library/Application Support/polymarket-roboadvisor/research_wi'))
os.makedirs(WI, exist_ok=True)
HIST_DB = '/Users/crimsonprof/Library/Application Support/polymarket-roboadvisor/wallet_history.sqlite'


def load_positions(db=HIST_DB):
    """wallet_history positions with cost >= $1 and known P&L; ret = pnl/cost clipped to [-1, 10]."""
    c = sqlite3.connect(f'file:{db.replace(" ", "%20")}?mode=ro', uri=True)
    df = pd.read_sql("select wallet, condition_id, event_id, first_entry_at, last_event_at, status, total_pnl, avg_price, total_size from positions", c)
    df['cost'] = df.avg_price * df.total_size
    df = df[(df.cost >= 1) & df.total_pnl.notna()].copy()
    df['ret'] = (df.total_pnl / df.cost).clip(-1, 10)
    return df


def _period_roi(g, freq):
    """ROI per calendar period of resolution (last_event_at)."""
    key = pd.to_datetime(g.last_event_at, unit='s').dt.to_period(freq)
    s = g.groupby(key).agg(pnl=('total_pnl', 'sum'), cost=('cost', 'sum'))
    return s.pnl / s.cost


def _edge(sub):
    return float((sub.total_pnl > 0).mean() - sub.avg_price.mean()) if len(sub) >= 5 else np.nan


def ext_kpis(g):
    """KPIs of one wallet's closed bets in the formation window (columns: total_pnl, cost, ret, avg_price, last_event_at)."""
    r, pnl = g.ret.values, g.total_pnl.values
    wins, losses = r[r > 0], r[r < 0]
    day = _period_roi(g, 'D'); week = _period_roi(g, 'W'); month = _period_roi(g, 'M')
    curve = g.sort_values('last_event_at').total_pnl.cumsum().values / g.cost.sum()  # cumulative ROI path
    dd = float(np.max(np.maximum.accumulate(np.r_[0.0, curve])[1:] - curve)) if len(curve) else 0.0
    roi = pnl.sum() / g.cost.sum()
    down = day[day < 0]
    p95, p5 = np.percentile(r, 95), np.percentile(r, 5)
    wr = len(wins) / len(r)
    payoff = wins.mean() / -losses.mean() if len(wins) and len(losses) else np.nan
    lr = np.clip(r, -0.999, None)
    growth = max(np.mean(np.log1p(f * lr)) for f in KELLY_F)
    return dict(
        median_ret=float(np.median(r)),
        sharpe_bet=float(r.mean() / r.std()) if r.std() > 0 else np.nan,
        sharpe_day=float(day.mean() / day.std()) if len(day) > 2 and day.std() > 0 else np.nan,
        sortino_day=float(day.mean() / np.sqrt((down ** 2).mean())) if len(down) else np.nan,
        max_dd=dd, calmar=float(roi / dd) if dd > 1e-9 else np.nan,
        profit_factor=float(pnl[pnl > 0].sum() / -pnl[pnl < 0].sum()) if (pnl < 0).any() else np.nan,
        payoff=float(payoff), expectancy_r=float(wr * payoff - (1 - wr)) if not np.isnan(payoff) else np.nan,
        win_rate=float(wr), edge_price=_edge(g),
        edge_low=_edge(g[g.avg_price < 0.3]), edge_mid=_edge(g[(g.avg_price >= 0.3) & (g.avg_price <= 0.7)]), edge_high=_edge(g[g.avg_price > 0.7]),
        pos_weeks=float((week > 0).mean()), pos_months=float((month > 0).mean()),
        vol_week_roi=float(week.std()) if len(week) > 2 else np.nan, std_month_roi=float(month.std()) if len(month) > 1 else np.nan,
        tail_ratio=float(abs(p95) / abs(p5)) if abs(p5) > 1e-9 else np.nan,
        omega=float(wins.sum() / -losses.sum()) if len(losses) else np.nan,
        kelly_growth=float(growth))


def gini(x):
    x = np.sort(np.asarray(x, float)); n = len(x)
    return 0.0 if n == 0 or x.sum() <= 0 else float((2 * np.arange(1, n + 1) - n - 1).dot(x) / (n * x.sum()))


def build_kpi_rows(df, cutoffs, form_days=90, out_days=30, min_bets=30):
    """One row per (cutoff, wallet with >= min_bets closed bets in the formation window): formation KPIs
    (closed before the cutoff) and the next out_days outcome (positions entered after the cutoff)."""
    rows = []
    for cut in cutoffs:
        t = cut.timestamp()
        form = df[(df.first_entry_at >= t - form_days * DAY) & (df.first_entry_at < t) & (df.status == 'CLOSED') & (df.last_event_at < t)]
        out = df[(df.first_entry_at >= t) & (df.first_entry_at < t + out_days * DAY)]
        for w, g in form.groupby('wallet'):
            if len(g) < min_bets:
                continue
            gains = g.total_pnl[g.total_pnl > 0].sort_values(ascending=False)
            o = out[out.wallet == w]
            days = pd.to_datetime(g.first_entry_at, unit='s').dt.floor('D')
            rows.append(dict(
                cutoff=cut.strftime('%Y-%m-%d'), wallet=w,
                pnl=g.total_pnl.sum(), roi=g.total_pnl.sum() / g.cost.sum(), mean_ret=g.ret.mean(),
                top3=float(gains.head(3).sum() / gains.sum()) if gains.sum() > 0 else 1.0,
                gini=gini(gains.values), kurt=float(stats.kurtosis(g.ret, fisher=True)) if len(g) > 3 else np.nan,
                bets_wk=len(g) / (form_days / 7), active_days=days.nunique() / form_days, markets=g.event_id.fillna(g.condition_id).nunique(),
                recency=(t - g.first_entry_at.max()) / DAY,
                n_bets=len(g), **ext_kpis(g),
                out_bets=len(o), out_roi=(o.total_pnl.sum() / o.cost.sum()) if len(o) else np.nan,
                out_mean_ret=o.ret.mean() if len(o) else np.nan, out_pnl=o.total_pnl.sum()))
    return pd.DataFrame(rows)


def rank_scores(K, kpis=EXT_KPIS):
    """Per-cutoff percentile ranks, oriented so 1 = better; missing values sit at the median (0.5)."""
    S = pd.DataFrame(index=K.index)
    for col, sign in kpis.items():
        S[col] = K.groupby('cutoff')[col].rank(pct=True, ascending=(sign > 0)).fillna(0.5)
    return S


def pca_fit(X):
    """(mean, components [k x p], explained ratios) of standardized X."""
    mu, sd = X.mean(0), X.std(0)
    sd[sd == 0] = 1
    Z = (X - mu) / sd
    vals, vecs = np.linalg.eigh(np.cov(Z.T))
    order = vals.argsort()[::-1]
    return mu, sd, vecs[:, order].T, vals[order] / vals.sum()


def pooled_pca(S):
    mu, sd, comps, expl = pca_fit(S.values)
    roi_i = list(S.columns).index('roi')
    comps = np.array([c if c[roi_i] >= 0 else -c for c in comps])  # orientation: ROI loads positively
    return dict(explained=expl.round(4).tolist(),
                loadings={k: comps[:4, i].round(3).tolist() for i, k in enumerate(S.columns)})


def walk_forward(K, S, out_days=30, top=40, min_out_bets=5):
    """Per cutoff: fit PCA on earlier cutoffs only, score the current one; compare PCs, single KPIs and 'all'.

    PCA itself uses only formation-window features of earlier cutoffs. 'PC1 learned sign' flips PC1 by its
    sign of correlation with outcomes on earlier cutoffs whose 30-day outcome window ended before this one.
    """
    folds = sorted(K.cutoff.unique()); res = []
    evaluable = K.out_bets >= min_out_bets
    for k, cut in enumerate(folds):
        train = K.cutoff.isin(folds[:k])
        if train.sum() < 50:
            continue
        mu, sd, comps, expl = pca_fit(S[train].values)
        roi_i = list(S.columns).index('roi')
        comps = np.array([c if c[roi_i] >= 0 else -c for c in comps])
        cur = (K.cutoff == cut) & evaluable
        Z = (S[cur].values - mu) / sd
        scores = {f'PC{i+1}': Z @ comps[i] for i in range(3)}
        done = [c for c in folds[:k] if pd.Timestamp(c) + pd.Timedelta(days=out_days) <= pd.Timestamp(cut)]
        tr_out = K.cutoff.isin(done) & evaluable
        if tr_out.sum() >= 30:
            ztr = (S[tr_out].values - mu) / sd
            sign = np.sign(stats.spearmanr(ztr @ comps[0], K.out_roi[tr_out]).statistic) or 1
            scores['PC1 signo aprendido'] = sign * scores['PC1']
        for col in S.columns:
            scores[col] = S[cur][col].values
        y = K.out_roi[cur].values; n = len(y)
        row = dict(cutoff=cut, n_all=n, roi_all=float(np.mean(y)), train_cutoffs=k, pc1_var=float(expl[0]), pc2_var=float(expl[1]))
        for name, sc in scores.items():
            idx = np.argsort(-sc)[:min(top, n)]
            row[f'ic:{name}'] = float(stats.spearmanr(sc, y).statistic)
            row[f'top:{name}'] = float(np.mean(y[idx]))
        res.append(row)
    W = pd.DataFrame(res)
    names = [c[3:] for c in W.columns if c.startswith('ic:')]
    table = [dict(name=nm, mean_ic=float(W[f'ic:{nm}'].mean()), pos_folds=int((W[f'ic:{nm}'] > 0).sum()), folds=int(W[f'ic:{nm}'].notna().sum()),
                  top_roi=float(W[f'top:{nm}'].mean()), beats_all=int((W[f'top:{nm}'] > W.roi_all).sum())) for nm in names]
    # Honest meta-choice: at each cutoff use the score with the best mean IC on earlier cutoffs whose outcome had ended.
    meta = []
    for i, row in W.iterrows():
        done = W[pd.to_datetime(W.cutoff) + pd.Timedelta(days=out_days) <= pd.Timestamp(row.cutoff)]
        if len(done) < 2:
            continue
        best = max(names, key=lambda nm: done[f'ic:{nm}'].mean() if done[f'ic:{nm}'].notna().any() else -9)
        meta.append(dict(cutoff=row.cutoff, chosen=best, top_roi=float(row[f'top:{best}']), roi_all=float(row.roi_all), ic=float(row[f'ic:{best}'])))
    return dict(meta=meta, folds=W[['cutoff', 'n_all', 'roi_all', 'train_cutoffs', 'pc1_var', 'pc2_var'] + [c for c in W.columns if c.startswith(('ic:PC', 'top:PC'))]].to_dict('records'),
                table=sorted(table, key=lambda d: -d['mean_ic']), roi_all=float(W.roi_all.mean()), top=top)
