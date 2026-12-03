"""Copy-oriented wallet metrics (copiabilidad, timing, especialización, convicción, persistencia) and a
majority-vote (consensus) layer, both walk-forward. Analysis only: nothing here is wired into the bot.

Inputs: <WI_DIR>/kpis_base.csv (analysis.py), <WI_DIR>/trades.sqlite (fetch_trades.py), wallet_history positions.
Output: <WI_DIR>/summary_copy.json (read by build_html.py).
"""
import json, os, sqlite3, sys
import numpy as np, pandas as pd
from scipy import stats
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..'))
import copy_sim as CI  # noqa: E402
from ext_kpis import WI, rank_scores, walk_forward, load_positions, EXT_KPIS, DAY

TR = WI + '/trades.sqlite'
SEL = os.path.expanduser('~/Library/Application Support/polymarket-roboadvisor/whale_selection.json')
DELAYS = (30, 120, 600)
MAIN_DELAY = 120          # seconds between the whale's fill and our order
TICK = 0.01               # extra slippage on top of the observed minute price
MAX_COPY_PRICE = 0.99     # the bot's max_copy_price guard (config/strategy.yaml)
FORM, OUT = 90, 30
MIN_ENTRIES = 10
TRADE_CUTOFF0 = '2026-08-13'   # first cutoff with >= ~25 days of trade history before it
REF = ['roi', 'edge_price', 'payoff']   # existing KPIs kept as yardsticks

CATS = [('eSports', {'Esports', 'counter strike 2', 'Dota 2', 'league of legends', 'Valorant'}), ('Tenis', {'Tennis'}),
        ('Fútbol', {'Soccer'}), ('Fútbol americano', {'NFL (All)', 'CFB (All)', 'CFB', 'NFL'}), ('Béisbol', {'baseball', 'MLB'}),
        ('Baloncesto', {'Basketball', 'NBA', 'NCAA Basketball', 'WNBA'}), ('Hockey', {'NHL', 'Hockey'}), ('MMA/UFC', {'UFC'}),
        ('Cripto', {'Crypto', 'Bitcoin', 'Crypto Prices'}), ('Política', {'Politics', 'Elections', 'Geopolitics'})]


def short(w):
    return f'{w[:6]}…{w[-4:]}'


def category(labels):
    labels = set(labels)
    for name, keys in CATS:
        if labels & keys:
            return name
    return 'Deportes (otros)' if 'Sports' in labels else 'Otros'


def load_entries(light=False):
    """One row per 'entry' = a wallet's BUYs of one token with no gap > 24h (copy_sim.entries_from_trades).
    Adds the copy prices observed 30s/2m/10m/1h/24h after the first fill, the token's resolution (1/0) and the
    market category. light=True skips the sampling weights (backtest: prices fetched for every needed entry)."""
    c = sqlite3.connect(TR)
    T = pd.read_sql("select wallet, side, token, condition, size, price, ts from trades where side='BUY'", c)
    rows = []
    for w, g in T.groupby('wallet'):
        rows += [dict(wallet=w, **{k: e[k] for k in ('token', 'condition', 'ts', 'p0', 'usd')}) for e in CI.entries_from_trades(g.to_dict('records'))]
    E = pd.DataFrame(rows)
    P = {(t, int(t0)): json.loads(p) for t, t0, p in c.execute('select token, t0, points from prices')}
    cols = {'pre': 'pre', '30': 'q30', '120': 'q120', '600': 'q600', '3600': 'p1h', '86400': 'p24h'}
    vals = {v: [] for v in cols.values()}
    for tok, t0 in zip(E.token, E.ts):
        pts = P.get((tok, int(t0)))
        for k, v in cols.items():
            vals[v].append(pts.get(k) if pts else np.nan)
    for v, arr in vals.items():
        E[v] = pd.to_numeric(pd.Series(arr, index=E.index), errors='coerce')
    E['priced'] = E.q120.notna()
    res, end, cat = {}, {}, {}
    for cond, payload in c.execute('select condition, payload from markets'):
        m = json.loads(payload)
        toks = json.loads(m['clobTokenIds']) if m.get('clobTokenIds') else []
        prices = [float(x) for x in json.loads(m['outcomePrices'])] if m.get('outcomePrices') else []
        labels = [t.get('label') for t in (m.get('tags') or [])]
        cat[cond] = category(labels)
        try:
            end[cond] = pd.Timestamp(m['endDate']).timestamp() if m.get('endDate') else np.nan
        except Exception:
            end[cond] = np.nan
        if m.get('closed') and prices and max(prices) >= 0.99 and len(toks) == len(prices):
            for t, p in zip(toks, prices):
                res[t] = 1.0 if p >= 0.99 else (0.0 if p <= 0.01 else np.nan)
    E['res'] = E.token.map(res)
    E['end'] = E.condition.map(end)
    E['end'] = np.where(E.end.isna() | (E.end < E.ts), E.ts + DAY, E.end)   # resolution time proxy
    E['cat'] = E.condition.map(cat).fillna('Otros')
    for d in DELAYS:
        q = (E[f'q{d}'] + TICK).clip(upper=0.995)
        E[f'cq{d}'] = q
        E[f'cret{d}'] = E.res / q - 1                 # our return per $1 if we copy d seconds later
    E['wret'] = E.res / E.p0 - 1                       # the whale's own return on its first fill
    E['slip'] = E.cq120 - E.p0                         # price we pay above the whale's fill (copy decay)
    E['drift1h'] = E.p1h - E.p0
    E['drift24h'] = E.p24h - E.p0
    E['edge_w'] = E.res - E.p0
    E['edge_c'] = E.res - E.cq120
    # Sampling weights: prices were fetched for every entry of the selected wallets and every entry shared with
    # another wallet within 24h, plus a random sample of the rest; weights undo that sampling.
    sel = {w['address'] for w in json.load(open(SEL))['whales']}
    E['w15'] = E.wallet.isin(sel)
    if light:
        E['wt'] = 1.0
        return E, sel
    E = E.sort_values(['token', 'ts']).reset_index(drop=True)
    E['multi'] = False
    for tok, g in E[E.token.duplicated(keep=False)].groupby('token'):
        t, w = g.ts.values, g.wallet.values
        E.loc[g.index, 'multi'] = [bool(((np.abs(t - t[i]) <= DAY) & (w != w[i])).any()) for i in range(len(g))]
    full = E.w15 | E.multi
    rest = E[~full]
    n_rest = rest.groupby('wallet').size()
    n_rest_priced = rest[rest.priced].groupby('wallet').size()
    E['wt'] = np.where(full, 1.0, E.wallet.map(n_rest / n_rest_priced).fillna(0.0))
    E['wt'] = np.where(E.priced, E.wt, 0.0)
    return E, sel


def wmean(x, w):
    m = x.notna() & (w > 0)
    return float(np.average(x[m], weights=w[m])) if m.sum() else np.nan


def trade_metrics(E, K):
    """Per (cutoff, wallet): metrics from entries in the 90 days before the cutoff whose outcome was known then;
    plus the next-30-day copy return as an alternative target."""
    rows = []
    for cut in sorted(K.cutoff.unique()):
        if cut < TRADE_CUTOFF0:
            continue
        t = pd.Timestamp(cut, tz='UTC').timestamp()
        form = E[(E.ts >= t - FORM * DAY) & (E.ts < t) & (E.wt > 0)]
        known = form[(form.end < t) & form.res.notna()]
        drift_ok = form[form.ts + DAY < t]
        out = E[(E.ts >= t) & (E.ts < t + OUT * DAY) & (E.wt > 0) & E.res.notna()]
        for w in K[K.cutoff == cut].wallet:
            g, d, o = known[known.wallet == w], drift_ok[drift_ok.wallet == w], out[out.wallet == w]
            r = dict(cutoff=cut, wallet=w, n_known=len(g))
            if len(g) >= MIN_ENTRIES:
                r.update(copy_edge=wmean(g.edge_c, g.wt), copy_ret=wmean(g.cret120.clip(-1, 10), g.wt),
                         copy_decay=wmean(g.slip, g.wt), decay_10m=wmean(g.cq600 - g.p0, g.wt),
                         keep_share=(wmean(g.edge_c, g.wt) / wmean(g.edge_w, g.wt)) if wmean(g.edge_w, g.wt) > 0 else np.nan,
                         drift_res=wmean(g.edge_w, g.wt))
                by = g.groupby('cat').apply(lambda s: pd.Series(dict(n=s.wt.sum(), edge=wmean(s.edge_c, s.wt))))
                by = by[by.n >= 8]
                share = g.groupby('cat').wt.sum() / g.wt.sum()
                r['spec_hhi'] = float((share ** 2).sum())
                if len(by):
                    r['spec_cat'] = by.edge.idxmax()
                    r['spec_gap'] = float(by.edge.max() - r['copy_edge'])
            if len(d) >= MIN_ENTRIES:
                r.update(drift1h=wmean(d.drift1h, d.wt), drift24h=wmean(d.drift24h, d.wt))
            if len(o):
                r.update(out_copy_n=float(o.wt.sum()), out_copy_ret=wmean(o.cret120.clip(-1, 10), o.wt))
                if isinstance(r.get('spec_cat'), str):
                    s = o[o.cat == r['spec_cat']]
                    r.update(out_spec_n=float(s.wt.sum()), out_spec_ret=wmean(s.cret120.clip(-1, 10), s.wt) if len(s) else np.nan)
            rows.append(r)
    return pd.DataFrame(rows)


def position_metrics(df, K):
    """Per (cutoff, wallet) from positions: convicción (does the wallet win more on its bigger bets?) and
    persistencia (recent 30-day ROI, worst of the three 30-day ROIs)."""
    rows = []
    for cut in sorted(K.cutoff.unique()):
        t = pd.Timestamp(cut, tz='UTC').timestamp()
        form = df[(df.first_entry_at >= t - FORM * DAY) & (df.first_entry_at < t) & (df.status == 'CLOSED') & (df.last_event_at < t)]
        for w, g in form[form.wallet.isin(set(K[K.cutoff == cut].wallet))].groupby('wallet'):
            med = g.cost.median()
            big, small = g[g.cost >= med], g[g.cost < med]
            m30 = []
            for i in range(3):
                s = g[(g.first_entry_at >= t - (i + 1) * 30 * DAY) & (g.first_entry_at < t - i * 30 * DAY)]
                m30.append(s.total_pnl.sum() / s.cost.sum() if len(s) >= 5 else np.nan)
            rows.append(dict(cutoff=cut, wallet=w,
                             conv_ic=float(stats.spearmanr(g.cost, g.ret).statistic) if len(g) >= 10 else np.nan,
                             conv_gap=float(big.total_pnl.sum() / big.cost.sum() - small.total_pnl.sum() / small.cost.sum()) if len(small) >= 5 else np.nan,
                             roi_30d=m30[0], pers_min30=float(np.nanmin(m30)) if np.isfinite(m30).any() else np.nan))
    return pd.DataFrame(rows)


def conviction_pooled(df, E):
    """Bucket bets by size relative to the wallet's own median of its previous bets (no look-ahead)."""
    d = df.sort_values('first_entry_at').copy()
    d['med'] = d.groupby('wallet').cost.transform(lambda s: s.shift().rolling(200, min_periods=20).median())
    d = d[d.med.notna() & (d.status == 'CLOSED')]
    d['rel'] = d.cost / d.med
    bins, labels = [0, 0.5, 1, 2, 5, np.inf], ['<0.5×', '0.5–1×', '1–2×', '2–5×', '>5×']
    d['b'] = pd.cut(d.rel, bins, labels=labels)
    pos = [dict(bucket=str(b), n=len(g), win=float((g.total_pnl > 0).mean()), price=float(g.avg_price.mean()),
                edge=float((g.total_pnl > 0).mean() - g.avg_price.mean()), roi=float(g.total_pnl.sum() / g.cost.sum()))
           for b, g in d.groupby('b', observed=True)]
    e = E.sort_values('ts').copy()
    e['med'] = e.groupby('wallet').usd.transform(lambda s: s.shift().rolling(200, min_periods=20).median())
    e = e[e.med.notna() & (e.wt > 0) & e.res.notna()]
    e['b'] = pd.cut(e.usd / e.med, bins, labels=labels)
    cp = [dict(bucket=str(b), n=int(len(g)), copy_ret=wmean(g.cret120, g.wt), copy_edge=wmean(g.edge_c, g.wt), whale_edge=wmean(g.edge_w, g.wt))
          for b, g in e.groupby('b', observed=True)]
    return dict(positions=pos, copies=cp)


def persistence_pooled(df):
    """Rank correlation of wallet ROI between consecutive non-overlapping 30-day windows (>= 10 bets each)."""
    d = df[df.status == 'CLOSED'].copy()
    t0 = d.first_entry_at.min()
    d['win'] = ((d.first_entry_at - t0) // (30 * DAY)).astype(int)
    W = d.groupby(['wallet', 'win']).agg(n=('cost', 'size'), pnl=('total_pnl', 'sum'), cost=('cost', 'sum'), wins=('total_pnl', lambda s: (s > 0).mean()), price=('avg_price', 'mean'))
    W = W[W.n >= 10]
    W['roi'] = W.pnl / W.cost
    W['edge'] = W.wins - W.price
    W = W.reset_index()
    pairs = []
    for i in sorted(W.win.unique())[:-1]:
        a, b = W[W.win == i].set_index('wallet'), W[W.win == i + 1].set_index('wallet')
        j = a.index.intersection(b.index)
        if len(j) < 15:
            continue
        top = a.loc[j].roi >= a.loc[j].roi.quantile(0.8)
        pairs.append(dict(win=int(i), start=pd.Timestamp(t0 + i * 30 * DAY, unit='s').strftime('%Y-%m-%d'), n=len(j),
                          rho_roi=float(stats.spearmanr(a.loc[j].roi, b.loc[j].roi).statistic),
                          rho_edge=float(stats.spearmanr(a.loc[j].edge, b.loc[j].edge).statistic),
                          top_stays_pos=float((b.loc[j].roi[top] > 0).mean()), all_pos=float((b.loc[j].roi > 0).mean())))
    return pairs


def wf_table(K, cols, target='out_roi', nbets='out_bets', min_out=5):
    """Run ext_kpis.walk_forward on chosen columns (+ yardsticks); optional alternative target."""
    K2 = K.copy()
    if target != 'out_roi':
        K2['out_roi'], K2['out_bets'] = K2[target], K2[nbets].fillna(0)
    signs = {c: s for c, s in cols.items()}
    S = rank_scores(K2, {**{r: EXT_KPIS[r] for r in REF}, **signs})
    wf = walk_forward(K2, S, min_out_bets=min_out)
    return dict(table=[r for r in wf['table'] if not r['name'].startswith('PC')], roi_all=wf['roi_all'],
                folds=len(wf['folds']), cutoffs=[f['cutoff'] for f in wf['folds']],
                n_per_fold=[f['n_all'] for f in wf['folds']])


# ---------------- Part 2: majority vote ----------------
def simulate(E, wallets, k, window, conflict, weight=None, delay=MAIN_DELAY, _cache={}):
    """Enter a token once, at the first moment >= k distinct wallets (or weighted votes) bought it within `window`
    seconds; price = minute price `delay` s after the deciding wallet's entry + 1 tick. With `conflict`, skip while
    any of the wallets bought the opposite outcome of the same market within the window."""
    key = (id(E), tuple(wallets))
    if key not in _cache:
        U = E[E.wallet.isin(wallets)]
        nw = U.groupby('condition').wallet.nunique()
        M = U[U.condition.isin(nw[nw >= 2].index)].sort_values(['condition', 'ts'])
        wcols = [c for c in M.columns if c.startswith('w_')]
        cond = M.condition.values
        cuts = np.flatnonzero(np.r_[True, cond[1:] != cond[:-1], True])
        arr = dict(idx=M.index.values, ts=M.ts.values.astype(float), wl=M.wallet.values, tok=M.token.values, **{c: M[c].values for c in wcols})
        groups = [(a, b) for a, b in zip(cuts[:-1], cuts[1:])]
        first = U.sort_values('ts').drop_duplicates('token').index.values
        _cache[key] = (arr, groups, first)
    arr, groups, first = _cache[key]
    if k <= 1 and weight is None and not conflict:
        B = E.loc[first].copy(); B['ret'] = B[f'cret{delay}']   # copy-all: the first entry on each token
        return B[B.ret.notna() & (B.wt > 0) & (B[f'cq{delay}'] < MAX_COPY_PRICE)]
    TS, WL, TOK, IDX = arr['ts'], arr['wl'], arr['tok'], arr['idx']
    WV = arr[weight] if weight else np.ones(len(TS))
    bets = []
    for a, b in groups:
        ts = TS[a:b]
        fired = set()
        for i in range(b - a):
            ti = TOK[a + i]
            if ti in fired:
                continue
            lo = a + int(np.searchsorted(ts, ts[i] - window))
            votes, other = {}, False
            for j in range(lo, a + i + 1):
                if TOK[j] == ti:
                    if WV[j] > votes.get(WL[j], -1):
                        votes[WL[j]] = WV[j]
                else:
                    other = True
            if sum(votes.values()) < k - 1e-9 or (conflict and other):
                continue
            fired.add(ti)
            bets.append(IDX[a + i])
    B = E.loc[bets].copy()
    B['ret'] = B[f'cret{delay}']
    return B[B.ret.notna() & (B.wt > 0) & (B[f'cq{delay}'] < MAX_COPY_PRICE)]


def bet_stats(B):
    if B.empty:
        return dict(n=0)
    B = B.sort_values('end')
    w = B.wt.values
    pnl = B.ret.values * w
    curve = np.cumsum(pnl)
    dd = float(np.max(np.maximum.accumulate(np.r_[0, curve])[1:] - curve))
    return dict(n=float(w.sum()), n_raw=int(len(B)), roi=float(pnl.sum() / w.sum()), pnl=float(pnl.sum()),
                roi_cap=float(np.average(np.minimum(B.ret.values, 10), weights=w)), hit=float(np.average(B.ret > 0, weights=w)),
                med=float(B.ret.median()), price=float(np.average(B.cq120, weights=w)), dd=dd,
                se=float(np.sqrt(np.cov(B.ret, aweights=w) / len(B))) if len(B) > 2 else np.nan)


def add_scores(E, K, T):
    """Wallet weight at entry time = 2 × percentile score at the latest cutoff before the entry (0.5 if unknown)."""
    sc = K[['cutoff', 'wallet']].copy()
    sc['edge_price'] = K.groupby('cutoff').edge_price.rank(pct=True)
    sc['payoff'] = K.groupby('cutoff').payoff.rank(pct=True)
    sc = sc.merge(T[['cutoff', 'wallet', 'copy_edge']], on=['cutoff', 'wallet'], how='left')
    sc['copy_edge'] = sc.groupby('cutoff').copy_edge.rank(pct=True)
    sc['ct'] = pd.to_datetime(sc.cutoff).map(lambda x: x.tz_localize('UTC').timestamp())
    cuts = np.sort(sc.ct.unique())
    E = E.copy()
    idx = np.searchsorted(cuts, E.ts.values, side='right') - 1
    E['ct'] = np.where(idx >= 0, cuts[np.clip(idx, 0, None)], np.nan)
    E = E.merge(sc[['ct', 'wallet', 'edge_price', 'payoff', 'copy_edge']], on=['ct', 'wallet'], how='left').set_index(E.index)
    for c in ('edge_price', 'payoff', 'copy_edge'):
        E[f'w_{c}'] = 2 * E[c].fillna(0.5)
    return E


MONTHS = [('2026-08-01', '2026-09-01'), ('2026-09-01', '2026-10-01'), ('2026-10-01', '2026-11-01'), ('2026-11-01', '2026-11-16')]


def consensus(E, universes):
    out = {}
    for uname, wallets in universes.items():
        configs = [dict(k=1, window=3600, conflict=False, weight=None)]
        ks = (2, 3) if uname == 'sel' else (2, 3, 4, 5)
        for k in ks:
            for win in (3600, 6 * 3600, 24 * 3600):
                for conflict in (False, True):
                    for weight in (None, 'w_edge_price', 'w_payoff', 'w_copy_edge'):
                        configs.append(dict(k=k, window=win, conflict=conflict, weight=weight))
        res = []
        for cfg in configs:
            B = simulate(E, wallets, **cfg)
            B = B[B.ts >= pd.Timestamp(MONTHS[0][0], tz='UTC').timestamp()]
            row = dict(cfg, **bet_stats(B))
            row['months'] = [bet_stats(B[(B.ts >= pd.Timestamp(a, tz='UTC').timestamp()) & (B.ts < pd.Timestamp(b, tz='UTC').timestamp())]) for a, b in MONTHS]
            row['delay'] = {str(d): bet_stats(B.assign(ret=B[f'cret{d}']).dropna(subset=['ret'])) for d in DELAYS}
            row['delay']['0'] = bet_stats(B.assign(ret=B.wret))   # at the deciding wallet's own fill price (not achievable)
            res.append(row)
        # copy every entry (no dedup per token) for reference
        A = E[E.wallet.isin(wallets) & (E.wt > 0) & (E.cq120 < MAX_COPY_PRICE) & (E.ts >= pd.Timestamp(MONTHS[0][0], tz='UTC').timestamp())].assign(ret=lambda x: x.cret120).dropna(subset=['ret'])
        allrow = dict(bet_stats(A), months=[bet_stats(A[(A.ts >= pd.Timestamp(a, tz='UTC').timestamp()) & (A.ts < pd.Timestamp(b, tz='UTC').timestamp())]) for a, b in MONTHS])
        # walk-forward: in each month use the config with the best ROI on earlier months (>= 30 bets per month there)
        wf = []
        for mi in range(1, len(MONTHS)):
            best = None
            for r in res:
                past = [r['months'][j] for j in range(mi)]
                if any(p.get('n', 0) < 30 for p in past):
                    continue
                score = np.mean([p['roi'] for p in past])
                if best is None or score > best[0]:
                    best = (score, r)
            if best is None:
                continue
            r = best[1]
            wf.append(dict(month=MONTHS[mi][0][:7], cfg={k: r[k] for k in ('k', 'window', 'conflict', 'weight')}, past_roi=best[0],
                           chosen=r['months'][mi], copy_all=res[0]['months'][mi], every_entry=allrow['months'][mi]))
        out[uname] = dict(wallets=len(wallets), results=res, every_entry=allrow, wf=wf)
        json.dump(out, open(f'{WI}/consensus_partial.json', 'w'), default=str)   # checkpoint
        print('consensus universe done', uname, flush=True)
    return out


def _dump(summary):
    json.dump(summary, open(WI + '/summary_copy.json', 'w'), indent=1,
              default=lambda o: None if (isinstance(o, float) and np.isnan(o)) else (float(o) if isinstance(o, (np.floating, np.integer)) else (bool(o) if isinstance(o, np.bool_) else str(o))))


def main():
    K = pd.read_csv(WI + '/kpis_base.csv')
    df = load_positions()
    df = df[df.first_entry_at < pd.Timestamp('2026-11-14', tz='UTC').timestamp()]   # freeze at the earlier report's data
    import time; t0 = time.time()
    E, sel = load_entries(); print('entries', round(time.time() - t0), flush=True)
    E.to_pickle(WI + '/E_copy.pkl')   # checkpoint
    T = trade_metrics(E, K)
    T.to_csv(WI + '/trade_metrics.csv', index=False)   # checkpoint
    print('trade metrics', round(time.time() - t0), flush=True)
    Pm = position_metrics(df, K)
    print('position metrics', round(time.time() - t0), flush=True)
    KK = K.merge(Pm, on=['cutoff', 'wallet'], how='left').merge(T, on=['cutoff', 'wallet'], how='left')
    pos_cols = {'conv_ic': 1, 'conv_gap': 1, 'roi_30d': 1, 'pers_min30': 1}
    tr_cols = {'copy_edge': 1, 'copy_ret': 1, 'copy_decay': -1, 'decay_10m': -1, 'keep_share': 1, 'drift1h': 1, 'drift24h': 1, 'drift_res': 1, 'spec_gap': 1, 'spec_hhi': 1}
    KT = KK[KK.cutoff >= TRADE_CUTOFF0]
    summary = dict(
        data=dict(trades=int(sqlite3.connect(TR).execute('select count(*) from trades').fetchone()[0]), entries=int(len(E)),
                  priced=int(E.priced.sum()), resolved_priced=int((E.priced & E.res.notna()).sum()), wallets=int(E.wallet.nunique()),
                  sel_wallets=len(sel), sel_with_buys=int(E[E.w15].wallet.nunique()),
                  first=pd.Timestamp(E.ts.min(), unit='s').strftime('%Y-%m-%d'), last=pd.Timestamp(E.ts.max(), unit='s').strftime('%Y-%m-%d'),
                  truncated=[(short(w), pd.Timestamp(o, unit='s').strftime('%Y-%m-%d')) for w, n, o in sqlite3.connect(TR).execute('select wallet, n, oldest from wallet_done where n >= 12000')],
                  cats=E[E.res.notna() & (E.wt > 0)].groupby('cat').wt.sum().round().sort_values(ascending=False).to_dict()),
        pooled=dict(
            whale_edge=wmean(E.edge_w, E.wt * E.res.notna()), copy_edge={str(d): wmean(E.res - E[f'cq{d}'], E.wt * E.res.notna()) for d in DELAYS},
            slip={str(d): wmean(E[f'cq{d}'] - E.p0, E.wt) for d in DELAYS}, drift1h=wmean(E.drift1h, E.wt), drift24h=wmean(E.drift24h, E.wt),
            whale_ret=wmean(E.wret.clip(-1, 10), E.wt * E.res.notna()), copy_ret={str(d): wmean(E[f'cret{d}'].clip(-1, 10), E.wt) for d in DELAYS},
            by_cat=[dict(cat=c, n=float(g.wt.sum()), whale_edge=wmean(g.edge_w, g.wt), copy_edge=wmean(g.edge_c, g.wt), copy_ret=wmean(g.cret120.clip(-1, 10), g.wt))
                    for c, g in E[E.res.notna() & (E.wt > 0)].groupby('cat')]),
        wf_pos=wf_table(KK, pos_cols),
        wf_trade=wf_table(KT, tr_cols),
        wf_trade_copy=wf_table(KT, tr_cols, target='out_copy_ret', nbets='out_copy_n'),
        conviction=conviction_pooled(df, E),
        persistence=persistence_pooled(df),
    )
    sp = T.dropna(subset=['out_spec_ret', 'out_copy_ret'])
    sp = sp[sp.out_spec_n >= 3]
    summary['spec_test'] = dict(n=int(len(sp)), all_ret=float(sp.out_copy_ret.mean()), spec_ret=float(sp.out_spec_ret.mean()),
                                better=int((sp.out_spec_ret > sp.out_copy_ret).sum()),
                                per_cut=sp.groupby('cutoff').apply(lambda g: dict(n=len(g), all=g.out_copy_ret.mean(), spec=g.out_spec_ret.mean())).to_dict(),
                                cats=sp.spec_cat.value_counts().to_dict())
    # example wallets (latest cutoff, truncated addresses)
    lt = KK[KK.cutoff == KK.cutoff.max()].dropna(subset=['copy_edge'])
    summary['examples'] = [dict(wallet=short(r.wallet), sel=r.wallet in sel, edge_w=r.drift_res, copy_edge=r.copy_edge, decay=r.copy_decay, drift1h=r.drift1h,
                                spec_cat=r.spec_cat if isinstance(r.spec_cat, str) else None, spec_gap=r.spec_gap, n=r.n_known)
                           for r in lt.sort_values('copy_edge', ascending=False).itertuples()]
    _dump(summary)   # checkpoint without consensus
    Es = add_scores(E, K, T)
    universes = dict(sel=sorted(sel), all=sorted(E.wallet.unique()))
    print('pre-consensus', round(time.time() - t0), flush=True)
    summary['consensus'] = consensus(Es, universes)
    print('consensus', round(time.time() - t0), flush=True)
    _dump(summary)
    KK.to_csv(WI + '/kpis_copy.csv', index=False)
    print(json.dumps({k: summary[k] for k in ('data', 'pooled')}, indent=1, default=str)[:4000])


if __name__ == '__main__':
    main()
