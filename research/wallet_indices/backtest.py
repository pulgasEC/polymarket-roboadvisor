"""Walk-forward backtest: the bot's current rules vs the composite profitability index R (analysis only).

At each cutoff, using only data available then:
  * eligibility = the bot's own rules (copytrade.tracker.stats_from_positions + history.monthly_stats/style_stats
    on wallet_history positions as of the cutoff); 'rules' = every current rule, 'keep' = INDEX_KEEP_RULES only;
  * 'rules'  = union of the top-30 by 30-day P&L and top-30 by median monthly return among wallets passing every rule;
    'R'      = the top 15 by copytrade.r_index.r_scores (the function the shadow bot runs) among 'keep' wallets;
  * outcome: copy every BUY entry of the selected wallets in the next 30 days, 2 min late at the market price
    + 1 tick, never at/above 0.99, 5 shares, held to resolution; also with a $400 cash budget (80% of $500).

Universe: the wallets of the wallet_history store when the first run was made (UNIVERSE_FILE), so later cutoffs are
comparable with earlier ones; BT_UNIVERSE=all uses every wallet now in the store (sensitivity).
Steps: plan (eligibility, selections) -> fetch_trades.py trades_since / token_prices / markets -> run.
"""
import json, os, sqlite3, sys
import numpy as np, pandas as pd
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..'))
from ext_kpis import WI, DAY, HIST_DB
import copy_sim as CS
from copytrade import history as H
from copytrade import r_index
from copytrade.tracker import SELECTION_DEFAULTS, INDEX_KEEP_RULES, qualification_failures, stats_from_positions

TR = WI + '/trades.sqlite'
CUTOFFS = pd.date_range('2026-07-31', '2026-10-31', freq='10D', tz='UTC')
OUT_DAYS = 30
TOP_N = 15
BUDGET = 400.0
POS_SINCE = pd.Timestamp('2026-03-01', tz='UTC').timestamp()
CFG = {**SELECTION_DEFAULTS, **json.load(open(os.path.join(os.path.dirname(__file__), '..', '..', 'config', 'strategy.json')))['copy_trading']['whale_selection'],
       'index_tick': 0.01, 'index_max_copy_price': 0.99, 'index_shares': 5.0}
UNIVERSE_FILE = WI + '/bt_universe.json'
SUFFIX = '' if os.environ.get('BT_UNIVERSE', 'first') == 'first' else '_' + os.environ['BT_UNIVERSE']


def short(w):
    return f'{w[:6]}…{w[-4:]}'


def universe():
    """Wallets of the first run (trades.sqlite wallet_done at that time, frozen in UNIVERSE_FILE), or all wallets now."""
    if os.environ.get('BT_UNIVERSE') == 'all':
        return None
    if not os.path.exists(UNIVERSE_FILE):
        json.dump(sorted(r[0] for r in sqlite3.connect(TR).execute('select wallet from wallet_done')), open(UNIVERSE_FILE, 'w'))
    return set(json.load(open(UNIVERSE_FILE)))


def load_pos(uni):
    """wallet_history positions (as load_positions: cost >= $1, P&L known) plus realized_pnl, since POS_SINCE."""
    raw = sqlite3.connect(f'file:{HIST_DB.replace(" ", "%20")}?mode=ro', uri=True, timeout=120)
    wallets = sorted(uni) if uni is not None else [r[0] for r in raw.execute('select wallet from wallets')]
    fr = [pd.read_sql('select wallet, condition_id, event_id, first_entry_at, last_event_at, status, total_pnl, realized_pnl, avg_price, total_size, current_price, end_date '
                      'from positions where wallet = ? and last_event_at >= ?', raw, params=(w, POS_SINCE)) for w in wallets]
    df = pd.concat(fr, ignore_index=True)
    df = df[(df.avg_price * df.total_size >= 1) & df.total_pnl.notna()].copy()
    df['cost'] = df.avg_price * df.total_size
    return df


def eligibility(df, conn, t):
    """Per wallet: failures of every current rule as of t (positions entered/closed before t only)."""
    out = {}
    win = t - float(CFG['window_days']) * DAY
    d = df[(df.first_entry_at < t) & ((df.first_entry_at >= win) | (df.last_event_at >= win))]
    for w, g in d.groupby('wallet'):
        closed, opened = [], []
        known = r_index.known_at(g, t, float(CFG['settled_low']), float(CFG['settled_high']))
        for r, k in zip(g.itertuples(), known):
            row = dict(first_entry_at=r.first_entry_at, avg_price=r.avg_price, total_size=r.total_size)
            if r.status == 'CLOSED' and r.last_event_at < t:
                closed.append(dict(row, realized_pnl=r.realized_pnl, last_event_at=r.last_event_at))
            elif k:  # resolved by t, never sold/redeemed: settled at its payout (price ~0/~1), as live
                opened.append(dict(row, total_pnl=r.total_pnl, current_price=r.current_price,
                                   last_event_at=min(r.last_event_at, t - 1)))
            else:   # still open at t: unsettled, P&L unknown then
                opened.append(dict(row, total_pnl=0.0, current_price=0.5, last_event_at=min(r.last_event_at, t - 1)))
        s = stats_from_positions(closed, opened, CFG, t)
        s['history'] = {**H.monthly_stats(conn, w, CFG, t), **H.style_stats(conn, w, CFG, t)}
        out[w] = dict(fail=qualification_failures(s, CFG), net_pnl=s['net_pnl'], median=s['history']['median_monthly'],
                      mean=s['history']['mean_monthly'])
    return out


def keep_ok(v):
    return not [f for f in v['fail'] if f in INDEX_KEEP_RULES or f in ('no_data', 'no_history')]


def outcome(E, wallets, t):
    """Copy every entry of `wallets` in [t, t+30d): 2 min late + 1 tick, < 0.99, 5 shares, to resolution."""
    o = E[E.wallet.isin(wallets) & (E.ts >= t) & (E.ts < t + OUT_DAYS * DAY)].copy()
    n_all = len(o)
    o['q'] = [CS.copy_price(None if pd.isna(x) else x, CFG['index_tick'], CFG['index_max_copy_price']) for x in o.q120]
    o = o[o.q.notna()]
    n_copyable = len(o)
    o = o[o.res.notna()].sort_values('ts')
    sh = CFG['index_shares']
    o['cost'] = sh * o.q
    o['pnl'] = [CS.copy_pnl(r, q, sh) for r, q in zip(o.res, o.q)]
    # $400 budget: buy only with free cash; cash comes back at resolution (proxy: market end time)
    cash, open_, taken = BUDGET, [], []
    for ts, cost, pnl, end in zip(o.ts, o.cost, o.pnl, o.end):
        open_.sort()
        while open_ and open_[0][0] <= ts:
            cash += open_.pop(0)[1]
        ok = cash >= cost
        taken.append(ok)
        if ok:
            cash -= cost
            open_.append((max(end, ts + 60), cost + pnl))
    o['taken'] = taken if len(o) else []
    b = o[o.taken] if len(o) else o
    return dict(n_entries=n_all, n_copyable=n_copyable, n=len(o), unresolved=n_copyable - len(o),
                mean_ret=float((o.pnl / o.cost).mean()) if len(o) else np.nan,
                roi=float(o.pnl.sum() / o.cost.sum()) if len(o) else np.nan, pnl=float(o.pnl.sum()) if len(o) else 0.0,
                hit=float((o.pnl > 0).mean()) if len(o) else np.nan,
                budget_n=int(len(b)), budget_pnl=float(b.pnl.sum()) if len(b) else 0.0,
                budget_roi=float(b.pnl.sum() / b.cost.sum()) if len(b) else np.nan,
                budget_hit=float((b.pnl > 0).mean()) if len(b) else np.nan, wallets=len(wallets))


def selections(df, e, cut):
    """The two selections as of cutoff `cut` from eligibility `e` and positions `df`: current rules vs R top-N."""
    t = cut.timestamp()
    keep = sorted(w for w, v in e.items() if keep_ok(v))
    rules_q = [w for w, v in e.items() if not v['fail']]
    by_pnl = sorted(rules_q, key=lambda w: e[w]['net_pnl'], reverse=True)[:int(CFG['top_n_pnl'])]
    by_cons = sorted(rules_q, key=lambda w: (e[w]['median'], e[w]['mean']), reverse=True)[:int(CFG['top_n_consistent'])]
    K = r_index.r_scores(df, t, 90, 30, float(CFG['settled_low']), float(CFG['settled_high']))
    score = K.R.to_dict() if len(K) else {}
    R = sorted((w for w in keep if w in score), key=lambda w: -score[w])[:TOP_N]
    return dict(rules=sorted(set(by_pnl) | set(by_cons)), R=R), dict(keep=len(keep), rules_q=len(rules_q), ranked=len(K))


def plan():
    """Eligibility for cutoffs not done yet (incremental), then the wallets whose trades/prices the outcomes need."""
    uni = universe()
    df = load_pos(uni)
    conn = H.connect(HIST_DB)
    elig = json.load(open(WI + '/bt_eligibility.json'))
    if uni is not None:
        elig = {c: {w: v for w, v in e.items() if w in uni} for c, e in elig.items()}
    for cut in CUTOFFS:
        c = cut.strftime('%Y-%m-%d')
        if c not in elig or SUFFIX:
            elig[c] = eligibility(df, conn, cut.timestamp())
        sel, n = selections(df, elig[c], cut)
        print(c, 'wallets', len(elig[c]), n, {k: len(v) for k, v in sel.items()}, flush=True)
    json.dump(elig, open(WI + f'/bt_eligibility{SUFFIX}.json', 'w'))
    picks = {cut.strftime('%Y-%m-%d'): selections(df, elig[cut.strftime('%Y-%m-%d')], cut)[0] for cut in CUTOFFS}
    json.dump(picks, open(WI + f'/bt_picks{SUFFIX}.json', 'w'))
    json.dump(sorted({w for p in picks.values() for ws in p.values() for w in ws}), open(WI + f'/bt_wallets{SUFFIX}.json', 'w'))
    print('selected wallets', len(json.load(open(WI + f'/bt_wallets{SUFFIX}.json'))), flush=True)


def needs():
    """After trades are fetched: (token -> entry times) of the selected wallets in their outcome windows with no price yet."""
    picks = json.load(open(WI + f'/bt_picks{SUFFIX}.json'))
    tr = sqlite3.connect(TR)
    sel = sorted({w for p in picks.values() for ws in p.values() for w in ws})
    T = pd.read_sql('select wallet, side, token, condition, size, price, ts from trades where wallet in (%s)' % ','.join('?' * len(sel)), tr, params=sel)
    need = {}
    for w, g in T.groupby('wallet'):
        E = CS.entries_from_trades(g.to_dict('records'))
        for cut, p in picks.items():
            if w not in p['rules'] and w not in p['R']:
                continue
            t = pd.Timestamp(cut, tz='UTC').timestamp()
            for x in E:
                if t <= x['ts'] < t + OUT_DAYS * DAY:
                    need.setdefault(x['token'], set()).add(x['ts'])
    have = {(a, b) for a, b in tr.execute('select token, t0 from prices')}
    todo = {k: sorted(t for t in v if (k, t) not in have) for k, v in need.items()}
    todo = {k: v for k, v in todo.items() if v}
    json.dump(todo, open(WI + '/bt_tok_t0s.json', 'w'))
    conds = sorted(set(T[T.token.isin(set(need))].condition))
    json.dump(conds, open(WI + '/bt_conds.json', 'w'))
    print('tokens', len(todo), 'points', sum(len(v) for v in todo.values()), 'conditions', len(conds))


def run():
    import copy_metrics as CM
    uni = universe()
    df = load_pos(uni)
    elig = json.load(open(WI + f'/bt_eligibility{SUFFIX}.json'))
    E, _ = CM.load_entries(light=True)
    rows, picks = [], {}
    for cut in CUTOFFS:
        c, t = cut.strftime('%Y-%m-%d'), cut.timestamp()
        sets, n = selections(df, elig[c], cut)
        picks[c] = {k: [short(w) for w in v] for k, v in sets.items()}
        for name, ws in sets.items():
            rows.append(dict(cutoff=c, strategy=name, **outcome(E, ws, t)))
        print(c, {k: len(v) for k, v in sets.items()}, flush=True)
    R = pd.DataFrame(rows)
    R.to_csv(WI + f'/bt_rows{SUFFIX}.csv', index=False)
    piv = lambda col: R.pivot(index='cutoff', columns='strategy', values=col)
    d = (piv('budget_pnl')['R'] - piv('budget_pnl')['rules'])
    summ = {}
    for name in R.strategy.unique():
        g = R[R.strategy == name]
        summ[name] = dict(wallets=float(g.wallets.mean()), hit=float(g.hit.mean()), budget_hit=float(g.budget_hit.mean()),
                          budget_pnl_per_cut=float(g.budget_pnl.mean()), pnl_per_cut=float(g.pnl.mean()), mean_ret=float(g.mean_ret.mean()),
                          n_per_cut=float(g.n.mean()), budget_n=float(g.budget_n.mean()))
    summ['R_vs_rules'] = dict(wins=int((d > 0.5).sum()), ties=int((d.abs() <= 0.5).sum()), losses=int((d < -0.5).sum()),
                              mean_diff=float(d.mean()), se_diff=float(d.std(ddof=1) / np.sqrt(len(d))) if len(d) > 1 else None)
    out = dict(cutoffs=[c.strftime('%Y-%m-%d') for c in CUTOFFS], rows=R.to_dict('records'), summary=summ, picks=picks,
               top_n=TOP_N, budget=BUDGET, universe=len(uni) if uni is not None else 'all',
               trades_from=pd.Timestamp(E.ts.min(), unit='s').strftime('%Y-%m-%d'), data_to=pd.Timestamp(E.ts.max(), unit='s').strftime('%Y-%m-%d'))
    json.dump(out, open(WI + f'/summary_backtest{SUFFIX}.json', 'w'), indent=1, default=lambda o: None if (isinstance(o, float) and np.isnan(o)) else (float(o) if isinstance(o, (np.floating, np.integer)) else str(o)))
    print(pd.DataFrame(summ).T.round(4).to_string())


if __name__ == '__main__':
    {'plan': plan, 'needs': needs, 'run': run}[sys.argv[1]]()
