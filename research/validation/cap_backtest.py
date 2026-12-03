"""Per-market exposure cap for the live copy book: walk-forward backtest (analysis only; never trades).

Question: live copies every BUY of a tracked wallet, adds included (allow_adds), so one market can grow past half of
the account. What does a cap on our cost basis per market (both outcomes of a condition; a neg-risk event counts as
one market, as copytrade.executor._market_group) at 5..30% of equity do to P&L and risk, vs no cap?

Honest set-up, reusing the research harness and the live code (nothing re-implemented):
  * selection: R top 15 per 10-day cutoff, point in time, copytrade.r_index (CLOSED plus resolved-at-payout rows)
    via delay_backtest.r_picks; a wallet's BUYs are copied only while it is selected (out of sample), and its SELLs
    are followed only while it is selected (live tracks the current list only; close_when_whale_untracked=false).
  * one signal per wallet trade (tx, token, side), as the live detector; every BUY copied, adds included.
  * sizing: the live function, copytrade.sizing.calculate_copy_order_size (size_mode fixed: 5 shares, $1 floor,
    round_up) or calculate_prop_copy_order_size (size_mode prop, point-in-time whale NAV from
    delay_backtest.build_nav_table, x nav_mult), clipped to free cash.
  * cap: room = cap x equity (cash + open at cost) - our open cost in that market; the room is passed as the
    available cash, so a buy that would cross the cap is sized down to the room, and dropped if the room is below
    the 5-share / $1 minimum. The cap never sells.
  * fills: BUY at the mirror limit (wallet's worst level rounded up + 1 tick, delay_backtest.mirror_limit), skipped
    at >= max_copy_price; SELL at the wallet's worst level - 1 tick. Every order fills (no queue model): optimistic
    for both arms alike. Taker fee rate x p x (1-p) on every fill (stress_cache.fee_rate; unknown market: 5%).
  * exits: the live copytrade.executor._exit_shares / _min_sellable (fraction = sold / wallet position before the
    sell from its own tape; full exit at >= 95% or unknown; dust rule; a sale under $1 notional cannot be placed).
  * settle: resolved tokens pay 1/0 at the market end (+1 day if missing); unresolved ones are marked at the last
    trade price at the data end (reported apart).
Run on the Mac:  python research/validation/cap_backtest.py cache|nav|run  (nav only for CAP_SIZING=prop)
"""
import bisect, heapq, json, os, pickle, random, sqlite3, sys, time
from collections import defaultdict
from decimal import Decimal as D
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, '..', 'wallet_indices'))
sys.path.insert(0, os.path.join(HERE, '..', '..'))
import delay_backtest as DB  # noqa: E402
from ext_kpis import WI, DAY, HIST_DB  # noqa: E402
from stress_cache import fee_rate  # noqa: E402

CACHE = WI + '/cap_cache.pkl'
PICKS = WI + '/cap_picks.json'
OUT = WI + '/cap'
CAPS = (None, 0.05, 0.10, 0.15, 0.20, 0.25, 0.30)


def build_cache():
    import pandas as pd
    from copytrade.history import _end_ts
    t0 = time.time()
    picks = json.load(open(PICKS))
    cuts = sorted(picks)
    T = [pd.Timestamp(c, tz='UTC').timestamp() for c in cuts]
    bounds = [(c, t, (T[i + 1] if i + 1 < len(T) else t + DB.SEL_DAYS * DAY)) for i, (c, t) in enumerate(zip(cuts, T))]
    W = sorted({w for ws in picks.values() for w in ws})
    tr = sqlite3.connect(f'file:{WI}/trades.sqlite?mode=ro', uri=True, timeout=120)
    agg = {}
    q = 'select wallet, tx, side, token, condition, size, price, ts, event_slug from trades where wallet in (%s)' % ','.join('?' * len(W))
    for w, tx, side, tok, cond, size, price, ts, ev in tr.execute(q, W):
        k = (w, tx, tok, side)
        a = agg.get(k)
        size, price, ts = float(size), float(price), int(ts)
        if a is None:
            agg[k] = [ts, w, side, tok, cond, size, size * price, price, price, ev]
        else:
            a[0] = min(a[0], ts); a[5] += size; a[6] += size * price; a[7] = max(a[7], price); a[8] = min(a[8], price)
    sigs = sorted(agg.values(), key=lambda r: (r[0], r[2] != 'SELL'))
    print('signals', len(sigs), round(time.time() - t0), 's', flush=True)
    # wallet position before each SELL, from its own tape (unknown inventory before the tape: fraction capped at 1)
    pos = defaultdict(float)
    for s in sigs:
        k = (s[1], s[3])
        s.append(pos[k])            # [10] wallet shares before this trade
        pos[k] += s[5] if s[2] == 'BUY' else -s[5]
        pos[k] = max(pos[k], 0.0)
    tokens = {s[3] for s in sigs}
    conds = {s[4] for s in sigs}
    res, end, labels = {}, {}, {}
    for cond, payload in tr.execute('select condition, payload from markets'):
        if cond not in conds:
            continue
        m = json.loads(payload)
        toks = json.loads(m['clobTokenIds']) if m.get('clobTokenIds') else []
        prices = [float(x) for x in json.loads(m['outcomePrices'])] if m.get('outcomePrices') else []
        labels[cond] = [t.get('label') for t in (m.get('tags') or [])]
        try:
            e = pd.Timestamp(m['endDate']).timestamp() if m.get('endDate') else None
        except Exception:
            e = None
        for t in toks:
            if e:
                end[t] = e
        if m.get('closed') and prices and max(prices) >= 0.99 and len(toks) == len(prices):
            for t, p in zip(toks, prices):
                if p >= 0.99 or p <= 0.01:
                    res[t] = 1.0 if p >= 0.99 else 0.0
    n_mk = len(res)
    print('markets payload: resolved tokens', n_mk, round(time.time() - t0), 's', flush=True)
    # wallet_history positions (every wallet): resolved-at-payout marks, end dates and neg-risk events
    hist = sqlite3.connect(f'file:{HIST_DB.replace(" ", "%20")}?mode=ro', uri=True, timeout=120)
    lo_hi = defaultdict(lambda: [9.0, -9.0])
    neg_event = {}
    for tok, cond, status, price, end_date, neg, ev in hist.execute(
            'select token_id, condition_id, status, current_price, end_date, negative_risk, event_id from positions'):
        if cond in conds and neg and ev:
            neg_event[cond] = str(ev)
        if tok not in tokens:
            continue
        if end_date and tok not in end:
            e = _end_ts(end_date)
            if e:
                end[tok] = e
        if status != 'CLOSED' and price is not None:
            v = lo_hi[tok]
            v[0], v[1] = min(v[0], float(price)), max(v[1], float(price))
    for tok, (lo, hi) in lo_hi.items():
        if tok in res:
            continue
        if hi <= 0.005:
            res[tok] = 0.0
        elif lo >= 0.995:
            res[tok] = 1.0
    print('resolved tokens', len(res), '(markets', n_mk, ') of', len(tokens), 'neg-risk conds', len(neg_event),
          round(time.time() - t0), 's', flush=True)
    data_end = max(s[0] for s in sigs)
    at = DB.load_last_prices(WI + '/trades.sqlite')
    last_px = {t: at(t, data_end + 1) for t in tokens}
    fee = {c: fee_rate(labels[c]) if c in labels else 0.05 for c in conds}
    pickle.dump(dict(picks=picks, bounds=bounds, sigs=sigs, res=res, end=end, neg_event=neg_event, fee=fee,
                     last_px=last_px, nav={}, data_end=data_end), open(CACHE, 'wb'), protocol=4)
    print('wrote', CACHE, round(time.time() - t0), 's', flush=True)


def build_nav():
    """Point-in-time whale NAV at each copied BUY (delay_backtest.build_nav_table), for sizing='prop' only (slow)."""
    C = pickle.load(open(CACHE, 'rb'))
    starts = [a for _, a, _ in C['bounds']]
    rows = []
    for s in C['sigs']:
        i = bisect.bisect_right(starts, s[0]) - 1
        if s[2] == 'BUY' and 0 <= i and s[0] < C['bounds'][i][2] and s[1] in C['picks'][C['bounds'][i][0]]:
            rows.append((s[0], s[1]))
    caps = json.load(open(WI + '/delay_trade_caps.json')) if os.path.exists(WI + '/delay_trade_caps.json') else {}
    print('nav rows', len(rows), flush=True)
    C['nav'] = {k: v['nav'] for k, v in DB.build_nav_table(rows, caps).items()}
    pickle.dump(C, open(CACHE, 'wb'), protocol=4)
    print('wrote nav', len(C['nav']), flush=True)


def sim(C, cap=None, sizing='fixed', nav_mult=0.01, bankroll=100.0, group='market', cc=None, two_sided=True,
        drop=0.0, seed=0):
    """One chronological book. Returns totals, P&L per market, the market's first window, a daily equity series.
    drop/seed: leave out that share of wallet trades (same ones for every cap of a seed), to measure path noise."""
    from copytrade.sizing import calculate_copy_order_size, calculate_prop_copy_order_size
    from copytrade.executor import _exit_shares, _min_sellable
    cc = cc or DB._cfg()['copy_trading']
    maxp, ticks = float(cc['max_copy_price']), int(cc.get('mirror_limit_ticks', 1))
    bounds, picks, res, end, fee, neg = C['bounds'], C['picks'], C['res'], C['end'], C['fee'], C['neg_event']
    starts = [a for _, a, _ in bounds]
    sel = [set(picks[c]) for c, _, _ in bounds]

    def window(ts):
        i = bisect.bisect_right(starts, ts) - 1
        return i if 0 <= i and ts < bounds[i][2] else None

    def grp(cond):
        if group == 'cond':
            return cond
        return 'e:' + neg[cond] if cond in neg else cond

    cash, open_cost = float(bankroll), 0.0
    pos = {}                      # token -> [shares, cost, group, followers]
    gcost, gpnl, gwin = defaultdict(float), defaultdict(float), {}
    heap = []
    two_buys = defaultdict(list)  # (wallet, group) -> [(ts, token)]
    st = defaultdict(float)
    daily, day = [], None
    nav = C['nav']

    def settle_until(t):
        nonlocal cash, open_cost
        while heap and heap[0][0] <= t:
            _, tok = heapq.heappop(heap)
            p = pos.pop(tok, None)
            if not p:
                continue
            back = p[0] * res[tok]
            cash += back; open_cost -= p[1]; gcost[p[2]] -= p[1]; gpnl[p[2]] += back - p[1]
            st['settled'] += 1

    rng = random.Random(seed)
    for s in C['sigs']:
        ts, w, side, tok, cond, sh_w, usd, hi, lo, ev, w_before = s
        settle_until(ts)
        if drop and rng.random() < drop:
            continue
        d = int(ts // DAY)
        if d != day:
            if day is not None:
                daily.append((day, cash + open_cost))
            day = d
        i = window(ts)
        if i is None or w not in sel[i]:
            continue
        g = grp(cond)
        rate = fee.get(cond, 0.05)
        if side == 'BUY':
            st['buy_signals'] += 1
            if two_sided:
                arr = two_buys[(w, g)]
                clash = any(t2 != tok and ts - t1 <= 7 * DAY for t1, t2 in arr)
                arr.append((ts, tok))
                if clash:
                    st['two_sided'] += 1
                    continue
            if not 0 < hi < 1:
                continue
            pb = DB.mirror_limit(hi, ticks)
            if pb >= maxp or pb <= 0:
                st['max_price'] += 1
                continue
            held = tok in pos and pos[tok][0] > 0
            equity = cash + open_cost
            avail = cash
            room = None
            if cap is not None:
                room = cap * equity - gcost[g]
                avail = max(0.0, min(cash, room))

            def size(av):
                av = D(str(round(av, 2)))
                if sizing == 'prop':
                    n = nav.get((w, ts))
                    n = D(str(n * nav_mult)) if n else None
                    b, sh, _ = calculate_prop_copy_order_size(
                        price_bound=D(str(pb)), min_order_size=D(5), available_cash=av, equity=D(str(round(equity, 2))),
                        buy_usd=D(str(round(usd, 6))), nav=n, cap_frac=D(str(cc.get('size_cap_frac', 0.10))),
                        min_shares=D(5), min_usd=D(1), fallback_shares=D(5), fallback_max_spend=D(5),
                        min_order_mode='round_up')
                else:
                    b, sh, _ = calculate_copy_order_size(
                        price_bound=D(str(pb)), min_order_size=D(5), available_bankroll=av, max_spend=D(5),
                        fixed_shares=D(5), min_usd=D(1), min_order_mode='round_up')
                return float(b), float(sh)

            budget, shares = size(avail)
            if cap is not None and avail < cash - 1e-9:
                free_b, _ = size(cash)
                if budget <= 0 and free_b > 0:
                    st['cap_skip_add' if held else 'cap_skip_new'] += 1
                    continue
                if 0 < budget < free_b - 1e-9:
                    st['cap_sized_down'] += 1
            if budget <= 0 or shares <= 0:
                st['no_cash'] += 1
                continue
            f = shares * rate * pb * (1 - pb)
            cost = budget + f
            if cost > cash + 1e-9:
                st['no_cash'] += 1
                continue
            cash -= cost; open_cost += cost; gcost[g] += cost; st['fees'] += f
            st['adds' if held else 'entries'] += 1
            gwin.setdefault(g, i)
            if tok not in pos:
                pos[tok] = [0.0, 0.0, g, set()]
                if tok in res:
                    heapq.heappush(heap, (max(end.get(tok, ts + DAY), ts + 60), tok))
            p = pos[tok]
            p[0] += shares; p[1] += cost; p[3].add(w)
            st['max_group_frac'] = max(st['max_group_frac'], gcost[g] / max(cash + open_cost, 1e-9))
        else:
            p = pos.get(tok)
            if not p or p[0] <= 0 or w not in p[3]:
                continue
            st['exit_signals'] += 1
            frac = min(1.0, sh_w / w_before) if w_before > 1e-9 else None
            bid = lo - DB.tick_of(lo)
            if bid <= 0:
                continue
            floor = _min_sellable(D(str(round(bid, 4))), D(5))
            sell = float(_exit_shares(D(str(round(p[0], 2))), None if frac is None else D(str(frac)), floor))
            sell = min(sell, p[0])
            if sell <= 0 or sell * bid < 1.0 - 1e-9:
                st['exit_dust'] += 1
                continue
            f = sell * rate * bid * (1 - bid)
            proceeds = sell * bid - f
            out_cost = p[1] * sell / p[0]
            cash += proceeds; open_cost -= out_cost; gcost[g] -= out_cost; gpnl[g] += proceeds - out_cost
            st['fees'] += f; st['exits'] += 1
            p[0] -= sell; p[1] -= out_cost
            if p[0] <= 1e-9:
                pos.pop(tok)
    settle_until(float('inf'))
    if day is not None:
        daily.append((day, cash + open_cost))
    # unresolved at the data end: marked at the last trade price
    upnl, ucost = 0.0, 0.0
    for tok, p in pos.items():
        px = C['last_px'].get(tok) or 0.0
        upnl += p[0] * px - p[1]; ucost += p[1]; gpnl[p[2]] += p[0] * px - p[1]
    pnl = cash + open_cost - bankroll + upnl
    peak, mdd, mdd_pct = -1e18, 0.0, 0.0
    for _, eq in daily:
        peak = max(peak, eq)
        mdd = max(mdd, peak - eq)
        mdd_pct = max(mdd_pct, (peak - eq) / peak if peak > 0 else 0.0)
    return dict(pnl=pnl, ret=pnl / bankroll, upnl=upnl, unresolved_cost=ucost, max_dd=mdd, max_dd_pct=mdd_pct,
                worst_market=min(gpnl.values()) if gpnl else 0.0, st=dict(st)), dict(gpnl), gwin, daily


def boot_ci(diff_by_g, n=5000, seed=7, lo=5, hi=95):
    keys = list(diff_by_g)
    if not keys:
        return (0.0, 0.0)
    rng = random.Random(seed)
    vals = [diff_by_g[k] for k in keys]
    m = len(vals)
    sums = sorted(sum(vals[rng.randrange(m)] for _ in range(m)) for _ in range(n))
    return sums[int(n * lo / 100)], sums[int(n * hi / 100) - 1]


def run(sizing='fixed', nav_mult=0.01, bankroll=100.0, group='market', tag=''):
    C = pickle.load(open(CACHE, 'rb'))
    os.makedirs(OUT, exist_ok=True)
    bounds = C['bounds']
    data_end = C['data_end']
    last30 = {i for i, (_, a, _) in enumerate(bounds) if a >= data_end - 30 * DAY}
    runs = {}
    for cap in CAPS:
        t0 = time.time()
        runs[cap] = sim(C, cap=cap, sizing=sizing, nav_mult=nav_mult, bankroll=bankroll, group=group)
        r = runs[cap][0]
        print(f'cap {cap} pnl {r["pnl"]:.2f} dd {r["max_dd"]:.2f} worst {r["worst_market"]:.2f} '
              f'{ {k: round(v, 2) for k, v in r["st"].items()} } {time.time() - t0:.0f}s', flush=True)
    base, bg, bw, _ = runs[None]
    rows = []
    for cap in CAPS:
        r, gp, gw, daily = runs[cap]
        keys = set(gp) | set(bg)
        diff = {k: gp.get(k, 0.0) - bg.get(k, 0.0) for k in keys}
        win = {k: gw.get(k, bw.get(k)) for k in keys}
        lo, hi = boot_ci(diff)
        folds = defaultdict(float)
        for k, v in diff.items():
            folds[win[k]] += v
        d30 = {k: v for k, v in diff.items() if win[k] in last30}
        lo30, hi30 = boot_ci(d30)
        p30 = sum(v for k, v in gp.items() if (gw.get(k) in last30))
        fold_vals = [folds.get(i, 0.0) for i in range(len(bounds))]
        rows.append(dict(cap=cap, pnl=r['pnl'], ret=r['ret'], max_dd=r['max_dd'], max_dd_pct=r['max_dd_pct'],
                         worst_market=r['worst_market'], skipped_adds=int(r['st'].get('cap_skip_add', 0)),
                         skipped_new=int(r['st'].get('cap_skip_new', 0)), sized_down=int(r['st'].get('cap_sized_down', 0)),
                         diff=sum(diff.values()), ci90=(lo, hi), pnl_30d=p30, diff_30d=sum(d30.values()), ci90_30d=(lo30, hi30),
                         folds_better=sum(v > 1e-9 for v in fold_vals), folds_worse=sum(v < -1e-9 for v in fold_vals),
                         worst_fold_diff=min(fold_vals), best_fold_diff=max(fold_vals),
                         top_market_diff=max(diff.values(), key=abs) if diff else 0.0,
                         diff_ex_top3=sum(sorted(diff.values(), key=abs)[:-3]) if len(diff) > 3 else 0.0,
                         upnl=r['upnl'], unresolved_cost=r['unresolved_cost'], max_group_frac=r['st'].get('max_group_frac'),
                         fees=r['st'].get('fees'), entries=int(r['st'].get('entries', 0)), adds=int(r['st'].get('adds', 0)),
                         exits=int(r['st'].get('exits', 0)), no_cash=int(r['st'].get('no_cash', 0))))
    name = f'{OUT}/cap_{sizing}_nav{nav_mult}_b{int(bankroll)}_{group}{tag}.json'
    json.dump(dict(rows=rows, windows=[(c, a, b) for c, a, b in bounds], last30=sorted(last30),
                   data_end=data_end, sizing=sizing, nav_mult=nav_mult, bankroll=bankroll, group=group),
              open(name, 'w'), indent=1, default=str)
    for x in rows:
        print(json.dumps({k: (round(v, 3) if isinstance(v, float) else v) for k, v in x.items()}, default=str), flush=True)
    print('wrote', name)


def mc(sizing='fixed', nav_mult=0.01, bankroll=100.0, group='market', seeds=40, drop=0.10):
    """Path noise: the same book on `seeds` random 90% subsets of the wallet trades (paired across caps).
    Per cap: P&L spread, the paired difference vs no cap (5-95% over seeds) and the share of seeds it wins."""
    import statistics as S
    C = pickle.load(open(CACHE, 'rb'))
    bounds, data_end = C['bounds'], C['data_end']
    last30 = {i for i, (_, a, _) in enumerate(bounds) if a >= data_end - 30 * DAY}
    res = defaultdict(list)
    for sd in range(seeds):
        base = None
        for cap in CAPS:
            r, gp, gw, _ = sim(C, cap=cap, sizing=sizing, nav_mult=nav_mult, bankroll=bankroll, group=group,
                               drop=drop, seed=1000 + sd)
            p30 = sum(v for k, v in gp.items() if gw.get(k) in last30)
            folds = defaultdict(float)
            for k, v in gp.items():
                folds[gw.get(k)] += v
            row = dict(pnl=r['pnl'], dd=r['max_dd'], dd_pct=r['max_dd_pct'], worst=r['worst_market'],
                       skipped=r['st'].get('cap_skip_add', 0), p30=p30, folds=folds)
            if cap is None:
                base = row
            row['diff'] = row['pnl'] - base['pnl']
            row['diff30'] = p30 - base['p30']
            row['fold_wins'] = sum(row['folds'].get(i, 0) > base['folds'].get(i, 0) + 1e-9 for i in range(len(bounds)))
            row['fold_losses'] = sum(row['folds'].get(i, 0) < base['folds'].get(i, 0) - 1e-9 for i in range(len(bounds)))
            res[cap].append(row)
        print('seed', sd, ' '.join(f"{c}:{res[c][-1]['pnl']:.0f}" for c in CAPS), flush=True)

    def q(xs, p):
        xs = sorted(xs)
        return xs[min(len(xs) - 1, max(0, int(round(p * (len(xs) - 1)))))]
    rows = []
    for cap in CAPS:
        R = res[cap]
        d = [x['diff'] for x in R]
        d30 = [x['diff30'] for x in R]
        rows.append(dict(cap=cap, pnl_med=S.median(x['pnl'] for x in R), pnl_p5=q([x['pnl'] for x in R], .05),
                         pnl_p95=q([x['pnl'] for x in R], .95), ret_med=S.median(x['pnl'] for x in R) / bankroll,
                         dd_med=S.median(x['dd'] for x in R), dd_pct_med=S.median(x['dd_pct'] for x in R),
                         worst_med=S.median(x['worst'] for x in R), worst_min=min(x['worst'] for x in R),
                         skipped_med=S.median(x['skipped'] for x in R),
                         diff_mean=S.mean(d), diff_med=S.median(d), diff_p5=q(d, .05), diff_p95=q(d, .95),
                         win_share=sum(x > 1e-9 for x in d) / len(d),
                         p30_med=S.median(x['p30'] for x in R), diff30_med=S.median(d30), diff30_p5=q(d30, .05),
                         diff30_p95=q(d30, .95),
                         fold_wins_med=S.median(x['fold_wins'] for x in R), fold_losses_med=S.median(x['fold_losses'] for x in R)))
    os.makedirs(OUT, exist_ok=True)
    name = f'{OUT}/mc_{sizing}_nav{nav_mult}_b{int(bankroll)}_{group}_s{seeds}.json'
    json.dump(dict(rows=rows, seeds=seeds, drop=drop), open(name, 'w'), indent=1, default=str)
    for x in rows:
        print(json.dumps({k: (round(v, 3) if isinstance(v, float) else v) for k, v in x.items()}), flush=True)
    print('wrote', name)


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'run'
    if cmd == 'cache':
        build_cache()
    elif cmd == 'nav':
        build_nav()
    elif cmd == 'mc':
        mc(sizing=os.environ.get('CAP_SIZING', 'fixed'), nav_mult=float(os.environ.get('CAP_NAV_MULT', 0.01)),
           bankroll=float(os.environ.get('CAP_BANKROLL', 100)), group=os.environ.get('CAP_GROUP', 'market'),
           seeds=int(os.environ.get('CAP_SEEDS', 40)))
    else:
        run(sizing=os.environ.get('CAP_SIZING', 'fixed'), nav_mult=float(os.environ.get('CAP_NAV_MULT', 0.01)),
            bankroll=float(os.environ.get('CAP_BANKROLL', 100)), group=os.environ.get('CAP_GROUP', 'market'))
