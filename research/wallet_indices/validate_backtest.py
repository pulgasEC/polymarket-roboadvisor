"""Skeptical validation of the proportional delayed-copy backtest (analysis only; never trades).

Re-runs delay_backtest.simulate on the same walk-forward chain (R top 15 per 10-day cutoff, d1 bot GTD, prop sizing,
every buy, round-up to the venue min) under stress, and writes one JSON + markdown table:
  * fills: delay 1/2/3/5/10/30 s GTD and 2/5 s market; +1/+2/+3/+5 ticks worse; 1%/2% fee on notional;
  * cash: redeem delay of 1/3/7 days after the end proxy; unresolved bets booked as total losses;
  * sizing: no compounding (sized on the starting bankroll), source NAV x3, cap 5%/2%, and the source buy USD taken
    from the wallet's first fill only (the entry USD in copy_metrics is the whole <=24h cluster, known only later);
  * concentration: share of P&L of the top 1/5/10 trades, wallets, markets; reruns without the top 1/3/5 wallets;
  * robustness: per-window returns, start-date sweep, bootstrap of the window order (final multiple, max drawdown);
  * placebos: outcomes redrawn as Bernoulli(entry price) (a fair market must give ~0 minus costs), the complement bought
    instead (inverse), and random universe wallets instead of the R picks (d0, fixed 5 shares; no prints needed);
  * by category of market (fees apply to some categories) and a hand cross-check sample against trades.sqlite.
Usage: python validate_backtest.py [section ...]   (default: all). Outputs WI/validate_*.json and validate.md.
"""
import json, math, os, pickle, random, sqlite3, sys, time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import delay_backtest as DB  # noqa: E402
from ext_kpis import WI, DAY  # noqa: E402

CTX = None
NAV = None
OUT = WI + '/validate'
os.makedirs(OUT, exist_ok=True)


def short(w):
    return f'{w[:6]}…{w[-4:]}'


def ctx():
    global CTX, NAV
    if CTX is None:
        CTX = DB.load_chain(bankroll=500)
        cache = OUT + '/nav_table.pkl'
        if os.path.exists(cache):
            NAV = pickle.load(open(cache, 'rb'))
        else:
            caps = json.load(open(WI + '/delay_trade_caps.json')) if os.path.exists(WI + '/delay_trade_caps.json') else {}
            NAV = DB.build_nav_table(CTX['chain'], caps)
            pickle.dump(NAV, open(cache, 'wb'))
    return CTX, NAV


def first_fill_usd(chain):
    """USD of the wallet's BUY fills on the token at the entry second only (what the bot sees first)."""
    cache = OUT + '/first_fill_usd.pkl'
    if os.path.exists(cache):
        return pickle.load(open(cache, 'rb'))
    import pandas as pd
    ws = sorted({r[1] for r in chain})
    db = sqlite3.connect(f'file:{WI}/trades.sqlite?mode=ro', uri=True, timeout=120)
    T = pd.read_sql('select wallet, token, ts, size*price as usd from trades where side=\'BUY\' and wallet in (%s)'
                    % ','.join('?' * len(ws)), db, params=ws)
    g = T.groupby(['wallet', 'token', 'ts']).usd.sum().to_dict()
    out = {(r[1], r[2], int(r[0])): float(g.get((r[1], r[2], int(r[0])), 0.0)) for r in chain}
    pickle.dump(out, open(cache, 'wb'))
    return out


def max_dd(eq):
    peak, dd = -1e18, 0.0
    for v in eq:
        peak = max(peak, v)
        dd = min(dd, v / peak - 1 if peak > 0 else 0)
    return dd


def run(name, chain=None, version='d1_gtd', sleeve=500.0, stack=True, mode='prop', min_mode='roundup', cap=0.10,
        nav=None, keep_fills=False, **kw):
    c, navt = ctx()
    chain = c['chain'] if chain is None else chain
    t0 = time.time()
    out, stat = DB.simulate(chain, version, c['cc'], sleeve, c['chain_end'], stack=stack, size_mode=mode,
                            cap_frac=cap, nav_table=navt if nav is None else nav, min_mode=min_mode, **kw)
    stat.pop('decisions', None)
    stat.pop('realism', None)
    r = [x for x in out if x['resolved']]
    u = [x for x in out if not x['resolved']]
    pnl = sum(x['pnl'] for x in r)
    cost = sum(x['cost'] for x in r)
    ucost = sum(x['cost'] for x in u)
    daily = DB.daily_series(out, sleeve, chain[0][0] if chain else c['T'][0], c['chain_end'], as_of=c['data_end'])
    eq = list(daily['equity'])
    res = dict(name=name, sleeve=sleeve, version=version, copies=len(out), pnl=pnl, roi=pnl / sleeve,
               worst_case_roi=(pnl - ucost) / sleeve, roi_per_dollar=pnl / cost if cost else None,
               turnover=cost, hit=(sum(x['pnl'] > 0 for x in r) / len(r)) if r else None,
               unresolved=len(u), unresolved_cost=ucost, max_dd=max_dd(eq),
               signals=stat.get('signals'), no_cash=stat.get('no_cash'), expired=stat.get('expired'),
               price_cap=stat.get('price_cap'), rounded_up=stat.get('rounded_up'), cap_hit=stat.get('cap_hit'),
               book_clip=stat.get('book_clip'), secs=round(time.time() - t0, 1))
    if keep_fills:
        res['fills'] = out
    return res


def _job(args):
    name, kw = args
    try:
        return run(name, **kw)
    except Exception as e:  # keep the sweep going; the error is reported in the table
        return dict(name=name, error=repr(e)[:200])


def sweep(jobs, workers=6):
    ctx()   # load before fork so children share it
    import multiprocessing as mp
    with ProcessPoolExecutor(workers, mp_context=mp.get_context('fork')) as ex:
        return list(ex.map(_job, jobs))


_E = None


def entries():
    global _E
    if _E is None:
        import copy_metrics as CM
        _E, _ = CM.load_entries(light=True)
    return _E


def stress_jobs(sleeve):
    c, navt = ctx()
    ff = first_fill_usd(c['chain'])
    chain_ff = [r[:7] + (ff.get((r[1], r[2], int(r[0])), 0.0) or 0.0,) for r in c['chain']]
    nav3 = {k: dict(v, nav=v['nav'] * 3) for k, v in navt.items()}
    lag = lambda d: d * DAY
    J = [('base d1_gtd', {}),
         ('delay 2s GTD', dict(version='d2_gtd')), ('delay 3s GTD', dict(version='d3_gtd')),
         ('delay 5s GTD', dict(version='d5_gtd')), ('delay 10s GTD', dict(version='d10_gtd')),
         ('delay 30s GTD', dict(version='d30_gtd')),
         ('market order 2s (taker)', dict(version='d2')), ('market order 5s (taker)', dict(version='d5')),
         ('+1 tick worse', dict(extra_ticks=1)), ('+2 ticks worse', dict(extra_ticks=2)),
         ('+3 ticks worse', dict(extra_ticks=3)), ('+5 ticks worse', dict(extra_ticks=5)),
         ('fee 1% notional', dict(fee_frac=0.01)), ('fee 2% notional', dict(fee_frac=0.02)),
         ('redeem delay 1d', dict(settle_lag=lag(1))), ('redeem delay 3d', dict(settle_lag=lag(3))),
         ('redeem delay 7d', dict(settle_lag=lag(7))),
         ('no compounding', dict(compound=False)),
         ('source NAV x3', dict(nav=nav3)), ('cap 5%', dict(cap=0.05)), ('cap 2%', dict(cap=0.02)),
         ('first-fill USD sizing', dict(chain=chain_ff)),
         ('one position per market', dict(stack=False)),
         ('CONSERVATIVE: 2s GTD +1 tick, 1d redeem, first-fill USD', dict(version='d2_gtd', extra_ticks=1,
                                                                        settle_lag=lag(1), chain=chain_ff)),
         ('HARSH: 5s GTD +2 ticks, 3d redeem, first-fill USD, fee 1%', dict(version='d5_gtd', extra_ticks=2,
                                                                          settle_lag=lag(3), chain=chain_ff,
                                                                          fee_frac=0.01)),
         ('CONSERVATIVE no compounding', dict(version='d2_gtd', extra_ticks=1, settle_lag=lag(1), chain=chain_ff,
                                              compound=False)),
         ]
    return [(f'{n} | ${sleeve:g}', dict(kw, sleeve=sleeve)) for n, kw in J]


def sec_stress():
    rows = sweep(stress_jobs(500.0) + stress_jobs(100.0))
    json.dump(rows, open(OUT + '/stress.json', 'w'), indent=1, default=str)
    return rows


def sec_conc():
    c, _ = ctx()
    base = run('base', sleeve=500.0, keep_fills=True)
    F = [x for x in base.pop('fills') if x['resolved']]
    tot = sum(x['pnl'] for x in F)
    E = entries()
    cond = dict(zip(E.token, E.condition))
    cat = dict(zip(E.token, E.cat))
    out = dict(total_pnl=tot, n=len(F))
    srt = sorted((x['pnl'] for x in F), reverse=True)
    for k in (1, 5, 10, 50, 100):
        out[f'top{k}_trades_share'] = sum(srt[:k]) / tot
    for key, fn in (('wallet', lambda x: x['wallet']), ('market', lambda x: cond.get(x['token'], x['token'])),
                    ('category', lambda x: cat.get(x['token'], '?'))):
        agg = defaultdict(lambda: [0.0, 0.0, 0])
        for x in F:
            a = agg[fn(x)]
            a[0] += x['pnl']; a[1] += x['cost']; a[2] += 1
        top = sorted(agg.items(), key=lambda kv: -kv[1][0])
        out[f'n_{key}s'] = len(agg)
        out[f'{key}_pos'] = sum(1 for _, v in agg.items() if v[0] > 0)
        for k in (1, 3, 5, 10):
            out[f'top{k}_{key}s_share'] = sum(v[0] for _, v in top[:k]) / tot
        out[f'{key}_table'] = [dict(key=(short(k) if key == 'wallet' else k[:14] if key == 'market' else k),
                                    pnl=v[0], cost=v[1], n=v[2], roi=v[0] / v[1] if v[1] else None)
                               for k, v in (top[:10] + top[-5:] if key != 'category' else top)]
    wtop = [k for k, _ in sorted(((w, sum(x['pnl'] for x in F if x['wallet'] == w)) for w in {x['wallet'] for x in F}),
                                 key=lambda kv: -kv[1])]
    jobs = []
    for k in (1, 3, 5, 10):
        drop = set(wtop[:k])
        ch = [r for r in c['chain'] if r[1] not in drop]
        for sl in (500.0, 100.0):
            jobs.append((f'without top {k} wallets | ${sl:g}', dict(chain=ch, sleeve=sl)))
            jobs.append((f'without top {k} wallets, no compounding | ${sl:g}', dict(chain=ch, sleeve=sl, compound=False)))
    out['exclusions'] = sweep(jobs)
    import pandas as pd
    m = defaultdict(lambda: [0.0, 0.0, 0])
    for x in F:
        k = pd.Timestamp(x['ts'], unit='s', tz='UTC').strftime('%Y-%m')
        m[k][0] += x['pnl']; m[k][1] += x['cost']; m[k][2] += 1
    out['monthly_edge'] = [dict(month=k, pnl=v[0], cost=v[1], n=v[2], roi=v[0] / v[1]) for k, v in sorted(m.items())]
    json.dump(out, open(OUT + '/concentration.json', 'w'), indent=1, default=str)
    return out


def sec_windows():
    c, _ = ctx()
    res = {}
    for sl in (500.0, 100.0):
        for nm, kw in (('base', {}), ('no compounding', dict(compound=False))):
            r = run(nm, sleeve=sl, keep_fills=True, **kw)
            F = r.pop('fills')
            w = []
            for cut, a, b in c['bounds']:
                seg = [x for x in F if a <= x['ts'] < b]
                w.append(dict(cutoff=cut, copies=len(seg), pnl=sum(x['pnl'] for x in seg if x['resolved']),
                              unresolved_cost=sum(x['cost'] for x in seg if not x['resolved'])))
            w = [x for x in w if x['copies']]
            res[f'{nm} | ${sl:g}'] = dict(summary=r, windows=w)
    for sl in (500.0, 100.0):
        wr = [x['pnl'] / sl for x in res[f'no compounding | ${sl:g}']['windows']]
        rng = random.Random(7)
        finals, dds = [], []
        for _ in range(10000):
            eq, path = 1.0, [1.0]
            for _ in wr:
                eq *= max(1 + rng.choice(wr), 0.0)
                path.append(eq)
            finals.append(eq); dds.append(max_dd(path))
        finals.sort(); dds.sort()
        q = lambda a, p: a[int(p * (len(a) - 1))]
        res[f'bootstrap | ${sl:g}'] = dict(
            n_windows=len(wr), window_mean=sum(wr) / len(wr), window_median=sorted(wr)[len(wr) // 2],
            pct_windows_positive=sum(x > 0 for x in wr) / len(wr), worst_window=min(wr), best_window=max(wr),
            final_multiple_p5=q(finals, .05), final_multiple_p50=q(finals, .5), final_multiple_p95=q(finals, .95),
            p_loss=sum(f < 1 for f in finals) / len(finals),
            max_dd_p50=q(dds, .5), max_dd_p5=q(dds, .05), max_dd_p1=q(dds, .01))
    json.dump(res, open(OUT + '/windows.json', 'w'), indent=1, default=str)
    return res


def sec_start():
    import pandas as pd
    c, _ = ctx()
    jobs = []
    for d in ('2026-04-01', '2026-05-01', '2026-06-01', '2026-07-01', '2026-08-01', '2026-09-01', '2026-10-01'):
        t = pd.Timestamp(d, tz='UTC').timestamp()
        ch = [r for r in c['chain'] if r[0] >= t]
        for sl in (500.0, 100.0):
            jobs.append((f'start {d} | ${sl:g}', dict(chain=ch, sleeve=sl)))
    rows = sweep(jobs)
    for r in rows:
        if 'error' not in r:
            d = r['name'][6:16]
            r['days'] = (c['chain_end'] - pd.Timestamp(d, tz='UTC').timestamp()) / DAY
    json.dump(rows, open(OUT + '/start.json', 'w'), indent=1, default=str)
    return rows


def flat_edge(rows, ticks=1):
    """Unlimited cash, 5 shares per entry at the wallet's first-fill price + `ticks` ticks, held to resolution:
    (P&L per $ staked, entries, hit rate). Same rule for every group, so groups compare like for like."""
    pnl = cost = hit = n = 0
    for r in rows:
        res = r[4]
        if res != res:
            continue
        q = float(r[3]) + ticks * DB.tick_of(float(r[3]))
        if q >= 0.99:
            continue
        pnl += res - q; cost += q; hit += res > 0; n += 1
    return dict(roi_per_dollar=pnl / cost if cost else None, n=n, hit=hit / n if n else None)


def sec_placebo():
    c, _ = ctx()
    out = dict(sim=[], flat={})
    jobs = []
    fair = {}
    for seed in (1, 2, 3):
        rng = random.Random(seed)
        fair[seed] = [r[:4] + ((1.0 if rng.random() < r[3] else 0.0) if r[4] == r[4] else r[4],) + r[5:] for r in c['chain']]
        for sl in (500.0, 100.0):
            jobs.append((f'fair-coin outcomes res~Bernoulli(p0) seed {seed} | ${sl:g}', dict(chain=fair[seed], sleeve=sl)))
    out['sim'] = sweep(jobs, workers=6)
    F = out['flat']
    F['R picks'] = flat_edge(c['chain'])
    F['R picks, fair-coin outcomes'] = flat_edge(fair[1])
    F['R picks, inverse (other side at 1-p0)'] = flat_edge(
        [(r[0], r[1], r[2], 1 - r[3], (1 - r[4]) if r[4] == r[4] else r[4]) for r in c['chain']])
    E = entries()
    uni = set(json.load(open(WI + '/bt_universe.json')))
    E2 = E[E.wallet.isin(uni)]
    rows_by = {}
    for cut, a, b in c['bounds']:
        s = E2[(E2.ts >= a) & (E2.ts < b)]
        rows_by[cut] = [(int(r.ts), r.wallet, r.token, float(r.p0), r.res) for r in s.itertuples()]
    allrows = [r for v in rows_by.values() for r in v]
    F['ALL universe wallets (same windows)'] = flat_edge(allrows)
    rnd = []
    for seed in range(20):
        rng = random.Random(1000 + seed)
        rows = []
        for cut, v in rows_by.items():
            act = sorted({r[1] for r in v})
            pick = set(rng.sample(act, min(15, len(act))))
            rows += [r for r in v if r[1] in pick]
        rnd.append(flat_edge(rows)['roi_per_dollar'])
    rnd.sort()
    F['random 15 universe wallets x20'] = dict(p5=rnd[1], median=rnd[10], p95=rnd[18], mean=sum(rnd) / len(rnd))
    per_w = defaultdict(list)
    for r in allrows:
        per_w[r[1]].append(r)
    ew = [flat_edge(v) for v in per_w.values()]
    ew = [x for x in ew if x['n'] >= 30]
    F['universe wallets with >=30 resolved entries: share with positive edge'] = dict(
        wallets=len(ew), positive=sum(x['roi_per_dollar'] > 0 for x in ew) / len(ew))
    json.dump(out, open(OUT + '/placebo.json', 'w'), indent=1, default=str)
    for k, v in F.items():
        print(k, v)
    return out['sim']


def sec_hand():
    """A few base-run fills next to the raw data they came from (wallets truncated)."""
    import pandas as pd
    c, _ = ctx()
    r = run('base', sleeve=500.0, keep_fills=True)
    F = r.pop('fills')
    rng = random.Random(11)
    pick = rng.sample([x for x in F if x['resolved']], 6)
    P = {(row[2], int(row[0])): row for row in c['chain']}
    db = sqlite3.connect(f'file:{WI}/trades.sqlite?mode=ro', uri=True, timeout=120)
    out = []
    for x in pick:
        row = P[(x['token'], int(x['ts']))]
        raw = db.execute('select side, size, price, ts, title, outcome from trades where wallet=? and token=? and ts between ? and ?'
                         ' order by ts limit 5', (x['wallet'], x['token'], int(x['ts']) - 1, int(x['ts']) + 600)).fetchall()
        cond = db.execute('select condition from trades where token=? limit 1', (x['token'],)).fetchone()
        m = db.execute('select payload from markets where condition=?', cond).fetchone() if cond else None
        mk = json.loads(m[0]) if m else {}
        lim = DB.mirror_limit(row[3], c['cc']['mirror_limit_ticks'])
        win = [p for p in (row[6] or []) if x['ts'] + 1 <= p[0] <= x['ts'] + 1 + c['cc']['mirror_order_ttl_seconds']][:6]
        out.append(dict(wallet=short(x['wallet']), utc=pd.Timestamp(x['ts'], unit='s', tz='UTC').isoformat(),
                        title=(raw[0][4] if raw else '')[:70], outcome=raw[0][5] if raw else None,
                        wallet_first_fill_price=row[3], our_limit=lim, our_fill=x['price'], shares=x['shares'],
                        raw_trades=[dict(side=a, size=b, price=p, ts=t) for a, b, p, t, _, _ in raw],
                        prints_in_ttl=win, market_closed=mk.get('closed'), outcome_prices=mk.get('outcomePrices'),
                        outcomes=mk.get('outcomes'), res=row[4], pnl=x['pnl']))
    json.dump(out, open(OUT + '/handcheck.json', 'w'), indent=1, default=str)
    return out


def last_trade_ts():
    """token -> last trade ts by any wallet in trades.sqlite (a lower bound on when the market stopped trading)."""
    cache = OUT + '/last_trade_ts.pkl'
    if os.path.exists(cache):
        return pickle.load(open(cache, 'rb'))
    db = sqlite3.connect(f'file:{WI}/trades.sqlite?mode=ro', uri=True, timeout=120)
    out = {t: int(x) for t, x in db.execute('select token, max(ts) from trades group by token')}
    pickle.dump(out, open(cache, 'wb'))
    return out


def sec_endproxy():
    """Cash back at max(endDate proxy, last observed trade on the token) instead of the endDate proxy alone."""
    c, _ = ctx()
    lt = last_trade_ts()
    ch = [r[:5] + (max(float(r[5]), float(lt.get(r[2], 0))),) + r[6:] for r in c['chain']]
    hold = sorted(max(float(r[5]), float(lt.get(r[2], 0))) - r[0] for r in c['chain'] if r[4] == r[4])
    hold0 = sorted(float(r[5]) - r[0] for r in c['chain'] if r[4] == r[4])
    q = lambda a, p: a[int(p * (len(a) - 1))] / 3600
    info = dict(hold_hours_endDate=dict(p25=q(hold0, .25), p50=q(hold0, .5), p75=q(hold0, .75), p90=q(hold0, .9)),
                hold_hours_lasttrade=dict(p25=q(hold, .25), p50=q(hold, .5), p75=q(hold, .75), p90=q(hold, .9)),
                share_later_than_endDate=sum(1 for r in c['chain'] if lt.get(r[2], 0) > float(r[5]) + 3600) / len(c['chain']))
    jobs = []
    for sl in (500.0, 100.0):
        jobs.append((f'cash back at last trade | ${sl:g}', dict(chain=ch, sleeve=sl)))
        jobs.append((f'cash back at last trade + 1d | ${sl:g}', dict(chain=ch, sleeve=sl, settle_lag=DAY)))
    rows = sweep(jobs, workers=4)
    json.dump(dict(info=info, rows=rows), open(OUT + '/endproxy.json', 'w'), indent=1, default=str)
    print(info)
    return rows


def mirror_exit_chain(chain, ticks=1, lag=2.0):
    """The bot in mode 'mirror' liquidates the whole copy at the bid when the wallet SELLs the token
    (copytrade.executor.handle_whale_exit); the backtest holds to resolution. Here a copy exits at the wallet's first
    SELL price on the token after the entry, minus `ticks` ticks, `lag` s later (res := exit price, end := exit time)."""
    import bisect
    cache = OUT + '/whale_sells.pkl'
    if os.path.exists(cache):
        sells = pickle.load(open(cache, 'rb'))
    else:
        ws = sorted({r[1] for r in chain})
        db = sqlite3.connect(f'file:{WI}/trades.sqlite?mode=ro', uri=True, timeout=120)
        sells = defaultdict(list)
        for w, tok, ts, px in db.execute('select wallet, token, ts, price from trades where side=\'SELL\' and wallet in (%s) '
                                         'order by ts' % ','.join('?' * len(ws)), ws):
            sells[(w, tok)].append((int(ts), float(px)))
        sells = dict(sells)
        pickle.dump(sells, open(cache, 'wb'))
    out, n_exit = [], 0
    for r in chain:
        arr = sells.get((r[1], r[2]))
        hit = None
        if arr:
            i = bisect.bisect_right(arr, (int(r[0]), 9.9))
            if i < len(arr) and (r[4] != r[4] or arr[i][0] < float(r[5])):
                hit = arr[i]
        if hit is None:
            out.append(r)
            continue
        n_exit += 1
        px = max(hit[1] - ticks * DB.tick_of(hit[1]), 0.0)
        out.append(r[:4] + (px, hit[0] + lag) + r[6:])
    return out, n_exit


def sec_exits():
    c, _ = ctx()
    ff = first_fill_usd(c['chain'])
    jobs, info = [], {}
    for t in (0, 1, 2):
        ch, n = mirror_exit_chain(c['chain'], ticks=t)
        info[f'exits_{t}'] = n
        for sl in (500.0, 100.0):
            jobs.append((f'mirror whale sells, exit at whale price -{t} tick | ${sl:g}', dict(chain=ch, sleeve=sl)))
    ch1, _ = mirror_exit_chain(c['chain'], ticks=1)
    ch1ff = [r[:7] + (ff.get((r[1], r[2], int(r[0])), 0.0) or 0.0,) for r in ch1]
    for sl in (500.0, 100.0):
        jobs.append((f'CONSERVATIVE + mirror exits -1 tick | ${sl:g}', dict(chain=ch1ff, sleeve=sl, version='d2_gtd',
                                                                           extra_ticks=1, settle_lag=DAY)))
        nolow = [r for r in c['chain'] if r[3] >= 0.05]
        jobs.append((f'no buys under 5c | ${sl:g}', dict(chain=nolow, sleeve=sl)))
    info['n_chain'] = len(c['chain'])
    rows = sweep(jobs, workers=5)
    json.dump(dict(info=info, rows=rows), open(OUT + '/exits.json', 'w'), indent=1, default=str)
    print(info)
    return rows


def sec_twosided():
    """skip_two_sided (live): skip a buy when the same wallet already bought another outcome of that market."""
    c, _ = ctx()
    E = entries()
    ws = {r[1] for r in c['chain']}
    E3 = E[E.wallet.isin(ws)].sort_values('ts')
    first = {}
    for w, cond, tok, ts in zip(E3.wallet, E3.condition, E3.token, E3.ts):
        first.setdefault((w, cond), {}).setdefault(tok, int(ts))
    cond_of = dict(zip(E3.token, E3.condition))
    keep = []
    for r in c['chain']:
        toks = first.get((r[1], cond_of.get(r[2])), {})
        if any(t != r[2] and t0 < r[0] for t, t0 in toks.items()):
            continue
        keep.append(r)
    jobs = [(f'skip two-sided buys | ${sl:g}', dict(chain=keep, sleeve=sl)) for sl in (500.0, 100.0)]
    rows = sweep(jobs, workers=2)
    json.dump(dict(dropped=len(c['chain']) - len(keep), rows=rows), open(OUT + '/twosided.json', 'w'), indent=1, default=str)
    print('dropped', len(c['chain']) - len(keep), 'of', len(c['chain']))
    return rows


def sec_haircut():
    """Survivorship haircut: the universe is wallets found on leaderboards in Nov 2026, so random universe wallets
    already copy at ~+4%/$ (placebo). Charging that edge back per $ (as a fee on notional) leaves R's own edge."""
    jobs = []
    for h in (0.02, 0.043):
        for sl in (500.0, 100.0):
            jobs.append((f'edge haircut {h:.1%}/$ (random-universe edge) | ${sl:g}', dict(sleeve=sl, fee_frac=h)))
            jobs.append((f'edge haircut {h:.1%}/$ + 2s GTD | ${sl:g}', dict(sleeve=sl, fee_frac=h, version='d2_gtd')))
    rows = sweep(jobs, workers=6)
    json.dump(rows, open(OUT + '/haircut.json', 'w'), indent=1, default=str)
    return rows


SECTIONS = dict(stress=sec_stress, conc=sec_conc, windows=sec_windows, start=sec_start, placebo=sec_placebo,
                hand=sec_hand, endproxy=sec_endproxy, exits=sec_exits, twosided=sec_twosided, haircut=sec_haircut)

if __name__ == '__main__':
    names = sys.argv[1:] or list(SECTIONS)
    for n in names:
        t = time.time()
        print('section', n, flush=True)
        r = SECTIONS[n]()
        print('section', n, 'done', round(time.time() - t), 's', flush=True)
        if isinstance(r, list):
            for x in r:
                print({k: (round(v, 4) if isinstance(v, float) else v) for k, v in x.items()}, flush=True)
