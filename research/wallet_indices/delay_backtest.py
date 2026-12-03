"""Walk-forward copy backtest with the bot's real delay, on real fills (analysis only; never trades).

Same selection as backtest.py: at each cutoff the R index top 15 (copytrade.r_index via backtest.selections), copied
out of sample. Three versions side by side, each copying every BUY entry of the selected wallets:
  * d0       : at the wallet's own first-fill price, no delay (the old optimistic assumption);
  * dN       : a market copy N s after the wallet's trade, at the first real ask-side fill on the token in
               [t+N, t+MAX_AGE] (an ask lifted, or the complement bought at 1-p); no fill by MAX_AGE -> skipped;
  * dN_gtd0  : as dN_gtd with the limit exactly at the wallet's price rounded up to the tick (no extra tick);
  * dN_gtd   : the bot's mirror GTD (copytrade.executor): limit = wallet price rounded up + mirror_limit_ticks, posted at
               t+N, cancelled after mirror_order_ttl_seconds. Filled only when real fills trade strictly through it
               (shadow.trade_through_shares with no queue credit), at the first ask if that ask is at/below the limit.
  Default N is 2 s (live median copy latency after the RTDS feed: ~1.8 s). 5 s and a 1 s / 3 s bot-GTD sweep stay in the table.
Every version runs on the same signals: entries whose post-trade fills could not be fetched (RPC failure) are
dropped from all versions and counted apart, so no version gets them free.
Sizing as the bot (copytrade.sizing.calculate_copy_order_size: exactly 5 shares, <= max_spend, free cash only) on the
copy sleeve BANKROLL * allocation_pct, held to resolution: cash comes back at the market end proxy
(copy_metrics.load_entries). Default book is one position per token (later buys of a token already held are skipped);
simulate(..., stack=True) copies every wallet buy and adds it to the position. Unresolved bets keep their cash locked
and are reported apart, never as wins.
Booking: one sleeve (BANKROLL * allocation_pct) chained across non-overlapping windows. At each cutoff the R top 15
are used only for buys in [cutoff, next cutoff) — 10 days, the same cadence as the refresh — and positions stay open
until resolution (a wallet leaving the next selection does not force a close). The last window is last cutoff + 10 days.
Only resolved bets count as P&L, attributed to the window they were opened in; unresolved cost is reported apart.

Prices: OrderFilled logs of the exchange contracts (copytrade.tracker) from the block of the wallet's first fill (its
interpolated from block headers), on an archive Polygon RPC. Steps: need (Mac) -> fetch <need.json> (any machine) -> run (Mac).
"""
import json, math, os, sqlite3, sys
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D
from functools import lru_cache
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..'))
from ext_kpis import WI, DAY  # noqa: E402
from copytrade import tracker  # noqa: E402

DELAY = float(os.environ.get('DL_DELAY', 2))      # live median after RTDS ~1.8 s; 2 s is the rounded base case
BANKROLL = float(os.environ.get('DL_BANKROLL', 500))
PRINTS = WI + '/delay_prints.sqlite'

def prints_path():
    """Fetch always writes PRINTS; run() may point at a read-only snapshot via DL_PRINTS."""
    return os.environ.get('DL_PRINTS', PRINTS)

def tagged(path):
    """If DL_TAG is set, insert it before the suffix so a 1y run does not overwrite earlier artifacts."""
    tag = os.environ.get('DL_TAG', '')
    if not tag:
        return path
    d, b = os.path.split(path)
    name, ext = os.path.splitext(b)
    return os.path.join(d, f'{name}_{tag}{ext}')

ARCHIVE_RPC = os.environ.get('DL_RPC', 'https://polygon.drpc.org').split(',')
CHUNK = int(os.environ.get('DL_CHUNK', 100))   # blocks per eth_getLogs call (aligned, shared between entries)
ANCHOR_STEP = 20000      # blocks between header anchors of the ts -> block clock
BLOCK_SLACK = 8          # blocks of margin around the interpolated window (residual seen: <= 4)
KEEP_S = 75              # seconds of fills kept after the wallet's trade
SEL_DAYS = 10             # days each R selection is used; matches the 10-day cutoff spacing (not OUT_DAYS=30)
HEADLINE = ('d0', 'd2', 'd2_gtd')  # printed variants: no delay, 2s market, bot GTD +1 tick


def _cfg():
    return json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'config', 'strategy.json')))


def cutoff_index():
    """Cutoff dates: DL_START/DL_END (UTC, every SEL_DAYS days) or backtest.CUTOFFS."""
    import pandas as pd
    start, end = os.environ.get('DL_START'), os.environ.get('DL_END')
    if start and end:
        return list(pd.date_range(start, end, freq=f'{SEL_DAYS}D', tz='UTC'))
    import backtest as BT
    return list(BT.CUTOFFS)


def r_picks(cuts, elig_path=None, picks_path=None):
    """R top-N per cutoff (copytrade.r_index, the live definition), skipping wallets whose trade tape does not
    cover the window. Eligibility is cached in elig_path (computed for missing cutoffs); picks go to picks_path."""
    import backtest as BT
    from copytrade import history as H
    from copytrade import r_index
    uni = BT.universe()
    df = BT.load_pos(uni)
    elig_path = elig_path or WI + f'/bt_eligibility{BT.SUFFIX}.json'
    elig = json.load(open(elig_path)) if os.path.exists(elig_path) else {}
    missing = [c for c in cuts if c.strftime('%Y-%m-%d') not in elig]
    if missing:
        conn = H.connect(BT.HIST_DB)
        for c in missing:
            key = c.strftime('%Y-%m-%d')
            elig[key] = BT.eligibility(df, conn, c.timestamp())
            print('eligibility', key, 'wallets', len(elig[key]), flush=True)
        json.dump(elig, open(elig_path, 'w'))
    # R top 15 per cutoff, but drop wallets whose trade tape does not cover the window
    # (100k page cap: newest-first, so history is incomplete before caps[wallet]).
    # R itself is scored on wallet_history positions (complete); we only skip them as copy targets
    # and fill the slot with the next ranked wallet. See delay_trade_caps.json.
    caps = json.load(open(WI + '/delay_trade_caps.json')) if os.path.exists(WI + '/delay_trade_caps.json') else {}
    picks, skipped = {}, {}
    for c in cuts:
        key, t = c.strftime('%Y-%m-%d'), c.timestamp()
        keep = [w for w, v in elig[key].items() if BT.keep_ok(v)]
        K = r_index.r_scores(df, t, 90, 30, float(BT.CFG['settled_low']), float(BT.CFG['settled_high']))
        score = K.R.to_dict() if len(K) else {}
        ranked = sorted((w for w in keep if w in score), key=lambda w: -score[w])
        usable = [w for w in ranked if caps.get(w, 0) <= t]
        dropped = [w for w in ranked[:BT.TOP_N] if caps.get(w, 0) > t]
        picks[key] = usable[:BT.TOP_N]
        skipped[key] = len(dropped)
        if dropped:
            print('cap-skip', key, len(dropped), 'filled', len(picks[key]), flush=True)
    json.dump(picks, open(picks_path or WI + '/delay_picks.json', 'w'))
    print('cutoffs', len(picks), 'windows with cap-skips', sum(v > 0 for v in skipped.values()),
          'skipped slots', sum(skipped.values()), flush=True)
    return picks


def need():
    """Mac: the R picks per cutoff, and every entry of theirs in an outcome window: (token, complement, ts, -)."""
    import pandas as pd
    import backtest as BT, copy_metrics as CM
    picks = r_picks(cutoff_index())
    E, _ = CM.load_entries(light=True)
    keys = set()
    for c, ws in picks.items():
        t = pd.Timestamp(c, tz='UTC').timestamp()
        s = E[E.wallet.isin(ws) & (E.ts >= t) & (E.ts < t + SEL_DAYS * DAY)]
        keys |= set(zip(s.wallet, s.token, s.ts.astype(int)))
    tr = sqlite3.connect(BT.TR)
    tokens = list({tok for _, tok, _ in keys})
    conds = []
    for i in range(0, len(tokens), 800):
        chunk = tokens[i:i + 800]
        conds += [r[0] for r in tr.execute(
            'select distinct condition from trades where token in (%s)' % ','.join('?' * len(chunk)), chunk)]
    conds = sorted(set(conds))
    have = {r[0] for r in tr.execute('select condition from markets')}
    todo = [c for c in conds if c not in have]
    print('needed conditions', len(conds), 'markets to fetch', len(todo), flush=True)
    if todo:
        import fetch_trades as FT
        FT.step_markets(todo)
        tr = sqlite3.connect(BT.TR)
    comp = {}
    for (payload,) in tr.execute('select payload from markets'):
        toks = json.loads(json.loads(payload).get('clobTokenIds') or '[]')
        if len(toks) == 2:
            comp[toks[0]], comp[toks[1]] = toks[1], toks[0]
    rows = sorted({(tok, comp.get(tok), ts, None) for w, tok, ts in keys}, key=lambda r: r[2])   # (token, complement, ts, -)
    json.dump(rows, open(WI + '/delay_need.json', 'w'))
    print('entries', len(keys), 'to fetch', len(rows), 'no complement', sum(1 for r in rows if not r[1]))


def _rpc(method, params):
    import time
    last = None
    for attempt in range(8):
        try:
            return tracker.rpc_call(ARCHIVE_RPC, method, params, timeout=60)
        except Exception as e:
            last = e
            time.sleep(3 * (attempt + 1))
    raise last


def _block_clock(lo_ts, hi_ts):
    """(ts -> block) by interpolation between block headers every ANCHOR_STEP blocks (Polygon: ~1.5 s blocks, residual
    a few blocks), so no tx receipt is needed per entry; the fills are then cut by their own blockTimestamp."""
    import numpy as np
    head = int(_rpc('eth_blockNumber', []), 16)
    ts_of = lambda b: int(_rpc('eth_getBlockByNumber', [hex(b), False])['timestamp'], 16)
    hts = ts_of(head)
    lo = head - int((hts - lo_ts) / 1.5) - 2 * ANCHOR_STEP
    hi = head - max(0, int((hts - hi_ts) / 1.5) - 2 * ANCHOR_STEP)
    bs = list(range(lo, hi, ANCHOR_STEP)) + [hi]
    with ThreadPoolExecutor(2) as ex:
        tss = list(ex.map(ts_of, bs))
    assert tss[0] < lo_ts and tss[-1] > hi_ts + KEEP_S, (tss[0], tss[-1])
    tss, bs = np.array(tss, float), np.array(bs, float)
    return lambda t: int(round(float(np.interp(t, tss, bs))))


def fetch(path, workers=int(os.environ.get('DL_WORKERS', 6))):
    """Real fills on each needed token (and its complement) for KEEP_S seconds after the wallet's fill -> PRINTS."""
    rows = json.load(open(path))
    db = sqlite3.connect(PRINTS, check_same_thread=False)
    db.execute('create table if not exists prints(token, ts integer, block integer, points text, primary key (token, ts))')
    have = {(a, b) for a, b in db.execute('select token, ts from prints')}
    rows = [r for r in rows if (r[0], r[2]) not in have]
    wanted = {t for r in rows for t in r[:2] if t}
    print('to fetch', len(rows), flush=True)
    if not rows:
        return
    block_at = _block_clock(min(r[2] for r in rows), max(r[2] for r in rows))

    @lru_cache(maxsize=4096)
    def chunk(start):
        """Logs of one aligned block chunk, only those on a wanted token."""
        for attempt in range(8):
            try:
                logs = _rpc('eth_getLogs', [{'fromBlock': hex(start), 'toBlock': hex(start + CHUNK - 1),
                                              'address': list(tracker.EXCHANGE_CONTRACTS), 'topics': [tracker.ORDER_FILLED_TOPIC]}]) or []
                break
            except Exception:
                if attempt == 7:
                    raise
                import time; time.sleep(3 * (attempt + 1))
        return tuple(lg for lg in logs if len(str(lg.get('data') or '').removeprefix('0x')) >= 256 and str(tracker._word(lg['data'], 1)) in wanted)

    def job(r):
        token, comp, ts, _ = r
        b = block_at(ts)
        try:
            lo, hi = b - BLOCK_SLACK, b + int(KEEP_S / 1.5) + BLOCK_SLACK
            logs = [lg for s in range(lo - lo % CHUNK, hi + 1, CHUNK) for lg in chunk(s)]
        except Exception as e:
            return r, None, str(e)[:80]
        by_ts = {}
        for lg in logs:
            bt = int(lg['blockTimestamp'], 16)
            if ts <= bt <= ts + KEEP_S:
                by_ts.setdefault(bt, []).append(lg)
        pts = []
        for bt in sorted(by_ts):
            # resting SELL on the token = an ask lifted; resting BUY on the complement = the token bought at 1-p
            for side, p, sh in tracker.token_maker_fills(by_ts[bt], token):
                pts.append((bt, 'a' if side == 'SELL' else 'b', float(p), float(sh)))
            for side, p, sh in (tracker.token_maker_fills(by_ts[bt], comp) if comp else []):
                pts.append((bt, 'a' if side == 'BUY' else 'b', 1 - float(p), float(sh)))
        return r, (b, pts), None

    with ThreadPoolExecutor(workers) as ex:
        for i, (r, res, err) in enumerate(ex.map(job, rows)):
            if res is None:
                print('fail', r[2], err, flush=True)
                continue
            db.execute('insert or replace into prints values (?,?,?,?)', (r[0], r[2], res[0], json.dumps(res[1])))
            if i % 200 == 0:
                db.commit()
                print('fetched', i, flush=True)
    db.commit()


def tick_of(p):
    return 0.001 if p < 0.04 or p > 0.96 else 0.01


def mirror_limit(p0, ticks):
    """copytrade.executor mirror bound: the wallet level rounded up to the tick + `ticks` ticks, below 1."""
    tk = tick_of(p0)
    return min(math.ceil(round(p0 / tk, 6)) * tk + ticks * tk, 1 - tk)


# d0 plus 2 s (current median) and 5 s (previous median) market/GTD, and a 1 s / 3 s sweep of the bot GTD (+1 tick).
VERSIONS = ('d0', 'd2', 'd2_gtd0', 'd2_gtd', 'd5', 'd5_gtd0', 'd5_gtd', 'd1_gtd', 'd3_gtd')


def parse_version(version):
    """d0 | d{delay} | d{delay}_gtd0 | d{delay}_gtd -> (delay_seconds, kind)."""
    if version == 'd0':
        return 0.0, 'd0'
    body = version[1:]
    if body.endswith('_gtd0'):
        return float(body[:-5]), 'gtd0'
    if body.endswith('_gtd'):
        return float(body[:-4]), 'gtd'
    return float(body), 'mkt'


def gtd_ticks(version, cc):
    return 0 if parse_version(version)[1] == 'gtd0' else cc['mirror_limit_ticks']


def fill(version, p0, ts, pts, cc, need_shares=None):
    """(price, reason, available_shares) of our copy; price None when it does not fill."""
    from shadow import trade_through_shares
    delay, kind = parse_version(version)
    if kind == 'd0':
        return p0, 'filled', None
    t0 = ts + delay
    if kind == 'mkt':
        asks = [p for bt, k, p, _ in pts if k == 'a' and t0 <= bt <= ts + cc['max_signal_age_seconds']]
        return (asks[0], 'filled', None) if asks else (None, 'no_trade', 0.0)
    lim = mirror_limit(p0, gtd_ticks(version, cc))
    win = [x for x in pts if t0 <= x[0] <= t0 + cc['mirror_order_ttl_seconds']]
    fills = [('SELL' if k == 'a' else 'BUY', p, sh) for _, k, p, sh in win]
    avail = float(trade_through_shares(fills, lim, lim, 10 ** 9))
    need = float(cc['shares_per_trade'] if need_shares is None else need_shares)
    if avail < need:
        return None, 'expired', avail
    first = next((x for x in win if (x[1] == 'a' and x[2] <= lim) or (x[1] == 'b' and x[2] < lim)), None)
    return (first[2] if first[1] == 'a' else lim), 'filled', avail


def _cash_stress(samples, sleeve, floors=(1.0, 5.0)):
    """Intra-day cash tightness from (ts, deployed, cash) marks: days and longest stretch below a floor."""
    import pandas as pd
    out = {}
    if not samples or len(samples[0]) < 3:
        return out
    rows = [(float(t), float(c)) for t, _, c in samples]
    # collapse to last cash at each timestamp (settle+fill marks can share ts)
    by_t = {}
    for t, c in rows:
        by_t[t] = c
    seq = sorted(by_t.items())
    cashes = [c for _, c in seq]
    out['min_cash'] = min(cashes)
    out['mean_cash'] = sum(cashes) / len(cashes)
    for floor in floors:
        key = str(int(floor) if floor == int(floor) else floor)
        days = set()
        longest = 0.0
        cur_start = None
        prev_t, prev_c = seq[0]
        if prev_c < floor:
            cur_start = prev_t
            days.add(pd.Timestamp(prev_t, unit='s', tz='UTC').strftime('%Y-%m-%d'))
        for t, c in seq[1:]:
            if c < floor:
                days.add(pd.Timestamp(t, unit='s', tz='UTC').strftime('%Y-%m-%d'))
                if cur_start is None:
                    cur_start = t if prev_c >= floor else cur_start or prev_t
            else:
                if cur_start is not None:
                    longest = max(longest, t - cur_start)
                    cur_start = None
            prev_t, prev_c = t, c
        if cur_start is not None:
            longest = max(longest, seq[-1][0] - cur_start)
        out[f'days_cash_below_{key}'] = len(days)
        out[f'longest_cash_below_{key}_seconds'] = longest
        out[f'longest_cash_below_{key}_days'] = longest / 86400.0
    return out


def simulate(sig, version, cc, cash0, end_ts, stack=False, size_mode='fixed', cap_frac=0.10, nav_table=None,
             min_mode='skip', extra_ticks=0, fee_frac=0.0, compound=True, settle_lag=0.0):
    """Chronological copy book: sig = rows (ts, wallet, token, p0, res, end, pts[, buy_usd]) in time order.

    stack=False (default): skip a buy if we already hold the token. stack=True: copy every buy and add to the position.
    size_mode='fixed' uses the bot's 5 shares / max_spend. size_mode='prop' copies
    (wallet buy USD / wallet NAV just before the trade) * our equity (open positions at cost),
    clipped to cap_frac of equity and to free cash, with a venue min of 5 shares and $1.
    min_mode='skip' (default) drops a copy below that min; min_mode='roundup' raises it to the
    min (5 shares / $1) when free cash can pay it.
    Stress knobs (validate_backtest.py): extra_ticks worsens every fill by that many ticks (skipped at the price cap),
    fee_frac charges that fraction of notional on each fill, compound=False sizes prop copies on cash0 instead of
    equity (simple, non-compounded), settle_lag delays the cash/payout return after the end proxy (redeem delay).
    """
    from copytrade.sizing import calculate_copy_order_size
    cash, open_, held, out = cash0, [], set(), []
    open_cost, samples = {}, []
    max_token = 0.0
    stat = dict(signals=0, held=0, price_cap=0, no_trade=0, expired=0, no_cash=0, below_min=0,
                cap_hit=0, cap_below_min=0, rounded_over_cap=0, no_cash_cap_below_min=0,
                nav_approx=0, nav_capped=0, nav_cost_mark=0, rounded_up=0,
                book_clip=0, book_unfilled=0, over_source_10=0, over_source_100=0, over_book_10=0,
                realism=[], decisions=[])

    def mark(t):
        samples.append((float(t), sum(open_cost.values()), float(cash)))

    def settle(upto):
        nonlocal cash
        open_.sort(key=lambda x: x[0])
        while open_ and open_[0][0] <= upto:
            end, tok, back, cost = open_.pop(0)
            cash += back
            left = open_cost.get(tok, 0) - cost
            if left <= 1e-12:
                open_cost.pop(tok, None)
                held.discard(tok)
            else:
                open_cost[tok] = left
            mark(end)

    min_sh = float(cc.get('min_shares', cc.get('shares_per_trade', 5)))
    min_usd = float(cc.get('min_copy_usd', 1.0))
    for row in sig:
        ts, wallet, token, p0, res, end, pts = row[:7]
        buy_usd = float(row[7]) if len(row) > 7 and row[7] == row[7] else 0.0
        settle(ts)
        mark(ts)
        stat['signals'] += 1
        if token in held and not stack:
            stat['held'] += 1
            stat['decisions'].append((ts, 'held'))
            continue
        _delay, kind = parse_version(version)
        gtd = kind.startswith('gtd')
        bound = mirror_limit(p0, gtd_ticks(version, cc)) if gtd else p0
        if kind != 'mkt' and bound >= cc['max_copy_price']:
            stat['price_cap'] += 1
            stat['decisions'].append((ts, 'price_cap'))
            continue
        price, why, avail = fill(version, p0, ts, pts, cc)
        if price is None:
            stat[why] += 1
            stat['decisions'].append((ts, why))
            continue
        if extra_ticks:
            price = price + extra_ticks * tick_of(price)
        if price >= cc['max_copy_price']:
            stat['price_cap'] += 1
            stat['decisions'].append((ts, 'price_cap'))
            continue
        if size_mode == 'prop':
            equity = (cash + sum(open_cost.values())) if compound else min(cash0, cash + sum(open_cost.values()))
            info = (nav_table or {}).get((wallet, int(ts))) or {}
            nav = float(info.get('nav') or 0.0)
            if info.get('capped'):
                stat['nav_capped'] += 1
            if info.get('cost_mark'):
                stat['nav_cost_mark'] += 1
            if nav > 1e-9 and buy_usd > 0:
                frac = buy_usd / nav
            else:
                frac = 1.0
                stat['nav_approx'] += 1
            want = frac * equity
            cap = cap_frac * equity if cap_frac is not None else want
            if want > cap + 1e-12:
                stat['cap_hit'] += 1
                want = cap
            if price <= 0 or equity <= 0:
                stat['below_min'] += 1
                stat['decisions'].append((ts, 'below_min'))
                continue
            spend = min(want, cash)
            need_cost = max(min_usd, min_sh * price)
            if cap + 1e-12 < need_cost:
                stat['cap_below_min'] = stat.get('cap_below_min', 0) + 1
            if spend < need_cost - 1e-9:
                if min_mode == 'roundup' and cash >= need_cost - 1e-9:
                    spend = need_cost
                    stat['rounded_up'] += 1
                    if spend > cap + 1e-12:
                        stat['rounded_over_cap'] = stat.get('rounded_over_cap', 0) + 1
                else:
                    why2 = 'no_cash' if cash < need_cost - 1e-9 else 'below_min'
                    stat[why2] += 1
                    if why2 == 'no_cash' and cap + 1e-12 < need_cost:
                        stat['no_cash_cap_below_min'] = stat.get('no_cash_cap_below_min', 0) + 1
                    stat['decisions'].append((ts, why2))
                    continue
            intended_sh = spend / price
            intended_usd = spend
            book_usd = (avail * price) if avail is not None else None
            if buy_usd > 0 and intended_usd > 0.10 * buy_usd + 1e-12:
                stat['over_source_10'] += 1
            if buy_usd > 0 and intended_usd > buy_usd + 1e-12:
                stat['over_source_100'] += 1
            if book_usd is not None and intended_usd > 0.10 * book_usd + 1e-12:
                stat['over_book_10'] += 1
            sh = intended_sh
            clipped = False
            if avail is not None and sh > avail:
                clipped = True
                stat['book_clip'] += 1
                sh = avail
                if sh < min_sh - 1e-12 or sh * price < min_usd - 1e-9:
                    stat['book_unfilled'] += 1
                    stat['expired'] += 1
                    stat['decisions'].append((ts, 'expired'))
                    continue
            cost = sh * price
            if cost > cash + 1e-9:
                sh = cash / price
                cost = sh * price
                if sh < min_sh - 1e-12 or cost < min_usd - 1e-9:
                    stat['no_cash'] += 1
                    stat['decisions'].append((ts, 'no_cash'))
                    continue
            stat['realism'].append(dict(intended=intended_usd, filled=cost, buy=buy_usd,
                                        avail=book_usd, clipped=clipped))
        else:
            budget, shares, _ = calculate_copy_order_size(D(str(round(bound if gtd else price, 4))), D('0'), D(str(round(cash, 2))),
                                                          D(str(cc['max_spend_per_trade'])), D(str(cc['shares_per_trade'])))
            if budget <= 0:
                stat['no_cash'] += 1
                stat['decisions'].append((ts, 'no_cash'))
                continue
            sh = float(shares)
            cost = sh * price
        if fee_frac:
            cost += fee_frac * sh * price
            if cost > cash + 1e-9:
                stat['no_cash'] += 1
                stat['decisions'].append((ts, 'no_cash'))
                continue
        cash -= cost
        held.add(token)
        open_cost[token] = open_cost.get(token, 0) + cost
        max_token = max(max_token, open_cost[token])
        resolved = res == res   # not NaN
        end_f = float(end) + settle_lag if resolved else float('inf')
        open_.append((end_f, token, sh * res if resolved else 0.0, cost))
        mark(ts)
        stat['decisions'].append((ts, 'filled'))
        out.append(dict(ts=ts, wallet=wallet, token=token, cost=cost, slip=price - p0, resolved=resolved, end=end_f,
                        price=price, shares=sh, pnl=(sh * res - cost) if resolved else None))
    later = [x[0] for x in open_ if x[0] < float('inf')]
    last = end_ts
    if later:
        last = max(later if last is None else [last, *later])
    if last is not None:
        settle(last)
        mark(last)
    mean_dep = max_dep = 0.0
    if samples:
        max_dep = max(x[1] for x in samples)
        area = 0.0
        for i in range(len(samples) - 1):
            dt = samples[i + 1][0] - samples[i][0]
            if dt > 0:
                area += samples[i][1] * dt
        dur = samples[-1][0] - samples[0][0]
        mean_dep = area / dur if dur > 0 else samples[-1][1]
    stat['mean_deployed'] = mean_dep
    stat['max_deployed'] = max_dep
    stat['max_token_exposure'] = max_token
    stat.update(_cash_stress(samples, cash0))
    return out, stat


def summarize(out, stat, cash0):
    r = [x for x in out if x['resolved']]
    u = [x for x in out if not x['resolved']]
    tried = len(out) + stat['no_cash'] + stat['no_trade'] + stat['expired']   # orders that reached the book
    pnl = sum(x['pnl'] for x in r)
    cost = sum(x['cost'] for x in r)
    return dict(copies=len(out), resolved=len(r), pnl=pnl, roi_cost=pnl / cost if cost else None, roi_sleeve=pnl / cash0,
                hit=sum(x['pnl'] > 0 for x in r) / len(r) if r else None,
                fill_rate=(len(out) + stat['no_cash']) / tried if tried else None,
                slip=sum(x['slip'] for x in out) / len(out) if out else None,
                unresolved=len(u), unresolved_cost=sum(x['cost'] for x in u), **stat)


def cash_at(t, fills, sleeve):
    """Cash at time t: payouts already back, still-open cost still locked."""
    cash = sleeve
    for x in fills:
        if x['ts'] > t:
            continue
        cash -= x['cost']
        if x['resolved'] and x['end'] <= t:
            cash += x['cost'] + x['pnl']
    return cash


def window_fill(decisions, a, b, n_fills):
    """Fill rate of orders that reached the book in [a, b)."""
    dec = [w for ts, w in decisions if a <= ts < b]
    no_cash = sum(w == 'no_cash' for w in dec)
    tried = n_fills + no_cash + sum(w in ('no_trade', 'expired') for w in dec)
    return (n_fills + no_cash) / tried if tried else None



def daily_series(fills, sleeve, start_ts, end_ts=None, as_of=None):
    """Realized P&L booked on the UTC calendar day each resolved bet ends.

    Equity is sleeve + cumulative realized P&L (open positions marked at cost). There is no mark-to-market:
    research prices only cover ~24 h after each entry, not the hold through resolution.
    `end` in the fills is the market's scheduled endDate (the backtest's cash-return proxy), not a
    resolution timestamp — the Gamma payload has none. Already-resolved bets whose endDate is after
    `as_of` (the snapshot when we already saw them closed) are booked on `as_of`. The series runs
    from the first cutoff through the later of `end_ts` and the last booked resolution, capped at as_of.
    """
    import pandas as pd
    resolved = [x for x in fills if x['resolved']]

    def booked(x):
        e = x['end']
        if as_of is not None and e > as_of:
            return float(as_of), True
        return float(e), False

    ends = [booked(x) for x in resolved]
    n_capped = sum(c for _, c in ends)
    last = end_ts
    if ends:
        last = max(last or 0, max(e for e, _ in ends))
    if last is None:
        last = start_ts
    idx = pd.date_range(pd.Timestamp(start_ts, unit='s', tz='UTC').normalize(),
                        pd.Timestamp(last, unit='s', tz='UTC').normalize(), freq='D', tz='UTC')
    pnl = pd.Series(0.0, index=idx)
    n = pd.Series(0, index=idx, dtype=int)
    for x, (e, _) in zip(resolved, ends):
        d = pd.Timestamp(e, unit='s', tz='UTC').normalize()
        if d in pnl.index:
            pnl[d] += x['pnl']
            n[d] += 1
    equity = sleeve + pnl.cumsum()
    cash = [cash_at(d.timestamp() + DAY - 1, fills, sleeve) for d in idx]
    out = pd.DataFrame({'date': idx.strftime('%Y-%m-%d'), 'pnl': pnl.to_numpy(), 'equity': equity.to_numpy(),
                        'cash': cash, 'n_resolved': n.to_numpy()})
    out.attrs['n_capped'] = n_capped
    return out


def daily_stats(df):
    """Mean, vol, extremes, max drawdown and a 365-day Sharpe-like ratio of the daily realized series."""
    p, eq = df['pnl'], df['equity']
    peak = eq.cummax()
    dd = eq - peak
    dd_pct = dd / peak.replace(0, float('nan'))
    mean, std = float(p.mean()), float(p.std(ddof=1)) if len(p) > 1 else 0.0
    i_best, i_worst, i_dd = int(p.idxmax()), int(p.idxmin()), int(dd.idxmin())
    return dict(
        n_days=int(len(df)),
        start=str(df['date'].iloc[0]),
        end=str(df['date'].iloc[-1]),
        total_pnl=float(p.sum()),
        end_equity=float(eq.iloc[-1]),
        mean_daily_pnl=mean,
        daily_std=std,
        best_day=float(p.max()),
        best_date=str(df.loc[i_best, 'date']),
        worst_day=float(p.min()),
        worst_date=str(df.loc[i_worst, 'date']),
        max_drawdown=float(dd.min()),
        max_drawdown_pct=float(dd_pct.min()) if dd_pct.notna().any() else None,
        max_drawdown_date=str(df.loc[i_dd, 'date']),
        pct_days_positive=float((p > 0).mean()),
        sharpe_ann=(mean / std * (365 ** 0.5)) if std else None,
        n_capped=int(getattr(df, 'attrs', {}).get('n_capped', 0)),
    )


def write_chart(df, path, title, subtitle=None, sleeve=BANKROLL):
    """Bar chart of daily realized P&L (left) and cumulative equity (right).

    Equity `sleeve` is aligned exactly to P&L 0. Both axes are symmetric about that
    origin; the scale ratio is max|equity-sleeve| / max|P&L| so each series fills the
    panel. Mathtext is off so a '$' in a label is a dollar sign, not TeX.
    """
    import matplotlib
    matplotlib.use('Agg')
    matplotlib.rcParams['text.parse_math'] = False
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt
    import numpy as np
    import pandas as pd
    try:
        import locale
        locale.setlocale(locale.LC_TIME, 'es_ES.UTF-8')
    except Exception:
        pass
    dates = pd.to_datetime(df['date'])
    pnl = df['pnl'].to_numpy(dtype=float)
    eq = df['equity'].to_numpy(dtype=float)
    fig, ax = plt.subplots(figsize=(13.5, 6.5), dpi=150)
    colors = ['#1a7f37' if v >= 0 else '#c62828' for v in pnl]
    ax.bar(dates, pnl, color=colors, width=0.85, alpha=0.88, label='P&L diario')
    ax.axhline(0, color='#222', linewidth=0.6)
    ax.set_ylabel('P&L diario (USD)')
    ax2 = ax.twinx()
    ax2.plot(dates, eq, color='#1a365d', linewidth=1.8, label='Equity acumulado')
    ax2.set_ylabel('Equity (USD)')
    lim_p = max(float(np.max(np.abs(pnl))) if len(pnl) else 0.0, 1e-6)
    lim_e = max(float(np.max(np.abs(eq - sleeve))) if len(eq) else 0.0, 1e-6)
    pad = 1.08
    ax.set_ylim(-lim_p * pad, lim_p * pad)
    ax2.set_ylim(sleeve - lim_e * pad, sleeve + lim_e * pad)
    ax.set_title(title, loc='left', fontsize=13, pad=18)
    if subtitle:
        ax.text(0, 1.015, subtitle, transform=ax.transAxes, fontsize=8.2, color='#555', va='bottom')
    span = (dates.iloc[-1] - dates.iloc[0]).days if len(dates) else 0
    ax.xaxis.set_major_formatter(mdates.DateFormatter('%d %b'))
    ax.xaxis.set_major_locator(mdates.WeekdayLocator(byweekday=mdates.MO, interval=2 if span <= 200 else 4))
    fig.autofmt_xdate()
    h1, l1 = ax.get_legend_handles_labels()
    h2, l2 = ax2.get_legend_handles_labels()
    ax.legend(h1 + h2, l1 + l2, loc='upper left', frameon=False)
    ax.spines['top'].set_visible(False)
    ax2.spines['top'].set_visible(False)
    ax.grid(axis='y', linestyle=':', alpha=0.4)
    fig.tight_layout()
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fig.savefig(path, bbox_inches='tight', facecolor='white')
    plt.close(fig)



def load_last_prices(path):
    """token -> sorted (ts, price) of every fill in trades.sqlite (no future prices when bisected at t)."""
    import bisect
    from collections import defaultdict
    series = defaultdict(list)
    db = sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=120)
    for token, ts, price in db.execute('select token, ts, price from trades where price > 0 and ts is not null'):
        series[token].append((int(ts), float(price)))
    for token in series:
        series[token].sort()
    def at(token, t):
        arr = series.get(token)
        if not arr:
            return None
        i = bisect.bisect_left(arr, (int(t), -1.0)) - 1
        return arr[i][1] if i >= 0 else None
    return at


def _apply_whale_trade(state, tr):
    """Implied-cash inventory: deposits are inferred when a buy exceeds cash; no lookahead."""
    sh, px = float(tr['size']), float(tr['price'])
    usd, tok = sh * px, tr['token']
    side = str(tr['side']).upper()
    pos = state['pos']
    if side == 'BUY':
        if state['cash'] < usd:
            state['cash'] = 0.0
        else:
            state['cash'] -= usd
        cur = pos.get(tok, [0.0, 0.0])
        cur[0] += sh
        cur[1] += usd
        pos[tok] = cur
        return
    cur = pos.get(tok, [0.0, 0.0])
    have = cur[0]
    sell = min(sh, have) if have > 0 else 0.0
    if sell > 0:
        avg = cur[1] / cur[0]
        cur[0] -= sell
        cur[1] -= avg * sell
        if cur[0] <= 1e-12:
            pos.pop(tok, None)
        else:
            pos[tok] = cur
        state['cash'] += sell * px
        if sh > sell:
            state['cash'] += (sh - sell) * px
    else:
        state['cash'] += usd


def build_nav_table(chain, caps=None):
    """Point-in-time NAV of each source wallet just before each copy signal. No lookahead.

    NAV = implied cash + open inventory marked at the last trade price of that token
    strictly before t (any wallet in trades.sqlite). If no trade price, the wallet's
    remaining cost basis is used (counted as cost_mark). Implied cash starts at 0 and
    treats a buy larger than cash as an unobserved deposit. Capped tapes (100k page
    cap) are flagged: inventory from before the first observed trade is unknown.
    """
    from collections import defaultdict
    caps = caps or {}
    at = load_last_prices(WI + '/trades.sqlite')
    need = defaultdict(set)
    for row in chain:
        need[row[1]].add(int(row[0]))
    wallets = list(need)
    db = sqlite3.connect(f'file:{WI}/trades.sqlite?mode=ro', uri=True, timeout=120)
    q = 'select wallet, side, token, size, price, ts from trades where wallet in ({}) order by ts, rowid'.format(
        ','.join('?' * len(wallets))) if wallets else None
    by_w = defaultdict(list)
    if q:
        for w, side, token, size, price, ts in db.execute(q, wallets):
            by_w[w].append(dict(side=side, token=token, size=size, price=price, ts=int(ts)))
    table = {}
    for w, stamps in need.items():
        state = dict(cash=0.0, pos={})
        trades = by_w.get(w, [])
        i, n = 0, len(trades)
        first_ts = trades[0]['ts'] if trades else None
        capped = w in caps
        for t in sorted(stamps):
            while i < n and trades[i]['ts'] < t:
                _apply_whale_trade(state, trades[i])
                i += 1
            mtm = 0.0
            cost_mark = 0
            for tok, (sh, cost) in list(state['pos'].items()):
                if abs(sh) < 1e-12:
                    continue
                px = at(tok, t)
                if px is None:
                    px = (cost / sh) if sh else 0.0
                    cost_mark += 1
                mtm += sh * px
            nav = state['cash'] + mtm
            table[(w, t)] = dict(nav=float(max(nav, 0.0)), cash=float(state['cash']), mtm=float(mtm),
                                 capped=capped, cost_mark=cost_mark,
                                 cold=(first_ts is None or t - first_ts < 7 * DAY),
                                 approx=(nav <= 1e-9 or first_ts is None))
    return table


def load_chain(bankroll=None):
    """Shared loader for run() / run_prop(): picks, prints, entries, chain rows with buy USD."""
    import pandas as pd
    import copy_metrics as CM
    cc = {**_cfg()['copy_trading']}
    bankroll = float(bankroll if bankroll is not None else os.environ.get('DL_BANKROLL', BANKROLL))
    sleeve = bankroll * float(cc['allocation_pct'])
    picks = json.load(open(WI + '/delay_picks.json'))
    E, _ = CM.load_entries(light=True)
    src = prints_path()
    P = {(t, int(s)): json.loads(p) for t, s, p in sqlite3.connect(f'file:{src}?mode=ro', uri=True, timeout=60).execute(
        'select token, ts, points from prints')}
    print('prints', src, 'rows', len(P), flush=True)
    cuts = sorted(picks)
    T = [pd.Timestamp(c, tz='UTC').timestamp() for c in cuts]
    bounds = [(c, t, (T[i + 1] if i + 1 < len(T) else t + SEL_DAYS * DAY)) for i, (c, t) in enumerate(zip(cuts, T))]
    chain_end = bounds[-1][2]

    def signals(ws, a, b):
        s = E[E.wallet.isin(ws) & (E.ts >= a) & (E.ts < b)].sort_values('ts')
        rows = []
        for r in s.itertuples():
            usd = float(r.usd) if getattr(r, 'usd', None) == getattr(r, 'usd', None) else 0.0
            rows.append((int(r.ts), r.wallet, r.token, float(r.p0), r.res, r.end,
                         P.get((r.token, int(r.ts))), usd))
        return rows

    raw, chain, missing, empty = [], [], 0, 0
    for c, a, b in bounds:
        sig = signals(picks[c], a, b)
        missing += sum(1 for x in sig if x[6] is None)
        empty += sum(1 for x in sig if x[6] == [])
        raw.append(sig)
        chain += [x for x in sig if x[6] is not None]
    data_end = float(E.ts.max())
    last_buy = max((x[0] for x in chain), default=None)
    coverage = dict(
        last_window=(bounds[-1][0], pd.Timestamp(bounds[-1][2], unit='s', tz='UTC').strftime('%Y-%m-%d')),
        last_window_end=bounds[-1][2],
        entries_max_ts=data_end,
        entries_cover_last_window=bool(data_end >= chain_end - 1),
        chain_last_buy=last_buy,
        prints_missing=missing,
        empty_windows=empty,
        last_window_raw=len(raw[-1]) if raw else 0,
        last_window_resolved=sum(x[4] == x[4] for x in raw[-1]) if raw else 0,
        last_window_unresolved=sum(x[4] != x[4] for x in raw[-1]) if raw else 0,
    )
    return dict(cc=cc, bankroll=bankroll, sleeve=sleeve, picks=picks, cuts=cuts, T=T, bounds=bounds, chain_end=chain_end,
                raw=raw, chain=chain, missing=missing, empty=empty, data_end=data_end, coverage=coverage)


def _print_month_coverage(raw, missing, empty):
    import collections, pandas as pd
    sigs = [x for sig in raw for x in sig]
    by_m = collections.OrderedDict()
    for x in sigs:
        m = pd.Timestamp(x[0], unit='s', tz='UTC').strftime('%Y-%m')
        row = by_m.setdefault(m, dict(month=m, entries=0, simulated=0, skipped=0, share=None))
        row['entries'] += 1
        if x[6] is None:
            row['skipped'] += 1
        else:
            row['simulated'] += 1
    for row in by_m.values():
        row['share'] = row['simulated'] / row['entries'] if row['entries'] else None
    return sigs, list(by_m.values())


def run():
    import pandas as pd
    ctx = load_chain()
    cc, sleeve, picks, cuts, T, bounds, chain_end = (ctx[k] for k in
        ('cc', 'sleeve', 'picks', 'cuts', 'T', 'bounds', 'chain_end'))
    raw, chain, missing, empty, data_end, coverage = (ctx[k] for k in
        ('raw', 'chain', 'missing', 'empty', 'data_end', 'coverage'))
    # Per calendar month of the wallet's entry: missing prints are skipped (not filled), not guessed.
    import collections
    sigs = [x for sig in raw for x in sig]
    by_m = collections.OrderedDict()
    for x in sigs:
        m = pd.Timestamp(x[0], unit='s', tz='UTC').strftime('%Y-%m')
        row = by_m.setdefault(m, dict(month=m, entries=0, simulated=0, skipped=0, share=None))
        row['entries'] += 1
        if x[6] is None:
            row['skipped'] += 1
        else:
            row['simulated'] += 1
    for row in by_m.values():
        row['share'] = row['simulated'] / row['entries'] if row['entries'] else None
    coverage['print_months'] = list(by_m.values())
    coverage['print_entries'] = len(sigs)
    coverage['print_simulated'] = sum(r['simulated'] for r in by_m.values())
    coverage['print_skipped'] = missing

    def book(stack):
        """One chained sleeve for every version; stack copies repeat buys of a held token."""
        kind = 'every' if stack else 'once'
        rows, segs = [], []
        for v in VERSIONS:
            out, stat = simulate(chain, v, cc, sleeve, chain_end, stack=stack)
            decisions = stat.pop('decisions', [])
            rows.append(dict(book=kind, mode='chain', cutoff=f'{cuts[0]}..', version=v, **summarize(out, stat, sleeve)))
            for c, a, b in bounds:
                seg = [x for x in out if a <= x['ts'] < b]
                n = len(seg)
                segs.append(dict(
                    book=kind, version=v, cutoff=c,
                    start=pd.Timestamp(a, unit='s', tz='UTC').strftime('%Y-%m-%d'),
                    end=pd.Timestamp(b, unit='s', tz='UTC').strftime('%Y-%m-%d'),
                    copies=n,
                    fill_rate=window_fill(decisions, a, b, n),
                    pnl=sum(x['pnl'] for x in seg if x['resolved']),
                    unresolved=sum(not x['resolved'] for x in seg),
                    unresolved_cost=sum(x['cost'] for x in seg if not x['resolved']),
                    cash_end=cash_at(b, out, sleeve),
                ))
        return rows, segs

    rows, segs = [], []
    for stack in (False, True):
        r, s = book(stack)
        rows += r
        segs += s

    R = pd.DataFrame(rows)
    S = pd.DataFrame(segs)
    R.to_csv(tagged(WI + '/delay_rows.csv'), index=False)
    S.to_csv(tagged(WI + '/delay_windows.csv'), index=False)

    tot_rows = []
    for (kind, v), g in R.groupby(['book', 'version'], sort=False):
        sv = S[(S.book == kind) & (S.version == v)]
        tried = float((g['copies'] + g['no_cash'] + g['no_trade'] + g['expired']).sum())
        n = int(g['copies'].sum())
        pnl = float(g['pnl'].sum())
        worst = sv.loc[sv['pnl'].idxmin()] if len(sv) else None
        tot_rows.append(dict(
            book=kind, version=v, pnl=pnl, roi_sleeve=pnl / sleeve if sleeve else None, copies=n,
            fill_rate=float((g['copies'] + g['no_cash']).sum() / tried) if tried else None,
            slip=float((g['slip'] * g['copies']).sum() / n) if n else None,
            unresolved=int(g['unresolved'].sum()),
            unresolved_cost=float(g['unresolved_cost'].sum()),
            cuts_won=int((sv['pnl'] > 0).sum()),
            mean_deployed=float(g['mean_deployed'].mean()),
            max_deployed=float(g['max_deployed'].max()),
            max_token_exposure=float(g['max_token_exposure'].max()),
            deploy_frac=float(g['mean_deployed'].mean()) / sleeve if sleeve else None,
            no_cash=int(g['no_cash'].sum()),
            held=int(g['held'].sum()),
            cash_end=float(sv['cash_end'].iloc[-1]) if len(sv) else None,
            worst_window=f"{worst['start']}..{worst['end']}" if worst is not None else None,
            worst_pnl=float(worst['pnl']) if worst is not None else None,
        ))
    tot = pd.DataFrame(tot_rows).set_index(['book', 'version'])

    payload = dict(delay=DELAY, versions=list(VERSIONS), headline=list(HEADLINE),
                   bankroll=BANKROLL, sleeve=sleeve, sel_days=SEL_DAYS,
                   cutoffs=cuts, windows=[(c, pd.Timestamp(b, unit='s', tz='UTC').strftime('%Y-%m-%d')) for c, _, b in bounds],
                   coverage=coverage, rows=R.to_dict('records'), windows_rows=S.to_dict('records'),
                   totals=tot.reset_index().to_dict('records'))
    json.dump(payload, open(tagged(WI + '/summary_delay_backtest.json'), 'w'), indent=1,
              default=lambda o: None if (isinstance(o, float) and o != o) else (float(o) if hasattr(o, '__float__') else str(o)))
    pd.set_option('display.width', 240)
    print('booking: one $%.0f sleeve, non-overlapping %dd windows, hold to resolution' % (sleeve, SEL_DAYS))
    print('missing prints', missing, 'empty windows', empty, 'bankroll', BANKROLL, 'sleeve', sleeve,
          'allocation_pct', cc['allocation_pct'])
    print('print coverage (skipped = no print in the snapshot; not filled)')
    print(pd.DataFrame(coverage['print_months']).to_string(index=False))
    print('simulated', coverage['print_simulated'], 'of', coverage['print_entries'],
          'share', round(coverage['print_simulated'] / coverage['print_entries'], 4) if coverage['print_entries'] else None)
    print('data buys through', pd.Timestamp(data_end, unit='s', tz='UTC'),
          '| last window ends', pd.Timestamp(chain_end, unit='s', tz='UTC'),
          '| covers last cutoff+%dd:' % SEL_DAYS, data_end >= chain_end - 1)
    print('last window raw entries', coverage['last_window_raw'],
          'resolved', coverage['last_window_resolved'],
          'unresolved', coverage['last_window_unresolved'])
    cmp = tot.xs('d2_gtd', level='version')
    cols = ['pnl', 'roi_sleeve', 'copies', 'fill_rate', 'cuts_won', 'mean_deployed', 'max_deployed',
            'max_token_exposure', 'no_cash', 'held', 'unresolved', 'unresolved_cost', 'worst_window', 'worst_pnl']
    print('d2_gtd once (one position per token) vs every (copy every wallet buy)')
    print(cmp[cols].round(3).to_string())
    ev = S[(S.book == 'every') & (S.version == 'd2_gtd')][['start', 'end', 'copies', 'fill_rate', 'pnl', 'cash_end', 'unresolved', 'unresolved_cost']]
    print('every-buy d2_gtd per window')
    print(ev.round(3).to_string(index=False))
    onc = S[(S.book == 'once') & (S.version == 'd2_gtd')][['start', 'end', 'copies', 'fill_rate', 'pnl', 'cash_end', 'unresolved', 'unresolved_cost']]
    print('once d2_gtd per window (headline)')
    print(onc.round(3).to_string(index=False))
    print('once d2_gtd windows won', int((onc.pnl > 0).sum()), 'lost', int((onc.pnl < 0).sum()), 'flat', int((onc.pnl == 0).sum()))

    # Daily realized P&L for the bot GTD at 1 s and 2 s (once, 500 USD sleeve). Same prints: they start at
    # the wallet fill and cover KEEP_S=75 s, which contains both [t+1, t+1+ttl] and [t+2, t+2+ttl].
    start_ts = next((a for c, a, b in bounds if picks[c]), T[0])
    n_sig, n_skip = coverage['print_entries'], coverage['print_skipped']
    share = coverage['print_simulated'] / n_sig if n_sig else 0
    daily_by, stats_by, fills_by = {}, {}, {}
    chart_for = {'d2_gtd': os.environ.get('DL_CHART', tagged(WI + '/daily_pnl.png')),
                 'd1_gtd': os.environ.get('DL_CHART_D1', tagged(WI + '/daily_pnl_d1.png'))}
    delay_lbl = {'d2_gtd': '2 s', 'd1_gtd': '1 s'}
    for ver in ('d1_gtd', 'd2_gtd'):
        out_v, _ = simulate(chain, ver, cc, sleeve, chain_end, stack=False)
        daily_v = daily_series(out_v, sleeve, start_ts, chain_end, as_of=data_end)
        stem = '' if ver == 'd2_gtd' else '_d1'
        daily_v.to_csv(tagged(WI + f'/delay_daily{stem}.csv'), index=False)
        st_v = daily_stats(daily_v)
        json.dump(st_v, open(tagged(WI + f'/delay_daily_stats{stem}.json'), 'w'), indent=1)
        daily_by[ver], stats_by[ver], fills_by[ver] = daily_v, st_v, out_v
        chart = chart_for[ver]
        write_chart(daily_v, chart, sleeve=sleeve,
                    title=f'Copia con {delay_lbl[ver]} de retraso (orden limite del bot) · una posicion por mercado',
                    subtitle=('P&L realizado el dia en que se resuelve cada apuesta  ·  equity = 500 USD + P&L acumulado  ·  '
                              f"{st_v['start']} – {st_v['end']} UTC  ·  prints {share:.0%} ({n_skip} entradas sin print, omitidas)  ·  "
                              'sin mark-to-market'))
        print('daily chart', ver, chart)
        print('daily stats', ver, {k: (round(v, 4) if isinstance(v, float) else v) for k, v in st_v.items()})

    def monthly(df):
        g = df.copy()
        g['ym'] = g['date'].str[:7]
        return g.groupby('ym', sort=True)['pnl'].sum()

    def won_lost(version):
        w = S[(S.book == 'once') & (S.version == version)]
        filled = w[w['copies'] > 0]
        return dict(won=int((filled.pnl > 0).sum()), lost=int((filled.pnl < 0).sum()),
                    flat=int((filled.pnl == 0).sum()), empty=int((w.copies == 0).sum()),
                    unresolved=int(w['unresolved'].sum()), unresolved_cost=float(w['unresolved_cost'].sum()))

    print('once d1_gtd vs d2_gtd (full chain from first selection, 500 USD)')
    rows = []
    for ver in ('d1_gtd', 'd2_gtd'):
        st, wl = stats_by[ver], won_lost(ver)
        rows.append(dict(version=ver, pnl=st['total_pnl'], roi=st['total_pnl'] / sleeve,
                         won=wl['won'], lost=wl['lost'], flat_filled=wl['flat'], empty=wl['empty'],
                         max_dd=st['max_drawdown'], max_dd_pct=st['max_drawdown_pct'],
                         mean=st['mean_daily_pnl'], std=st['daily_std'],
                         pct_pos=st['pct_days_positive'], unresolved=wl['unresolved'],
                         unresolved_cost=wl['unresolved_cost']))
    print(pd.DataFrame(rows).round(3).to_string(index=False))
    m1, m2 = monthly(daily_by['d1_gtd']), monthly(daily_by['d2_gtd'])
    mon = pd.DataFrame({'d1_gtd': m1, 'd2_gtd': m2, 'd1_minus_d2': m1.subtract(m2, fill_value=0)})
    print('monthly realized P&L (resolution date)')
    print(mon.round(2).to_string())

    # Fresh 500 USD from 2026-07-29 (first 1y cutoff in the old Jul-Nov window) to compare with the earlier +320 at 2 s.
    t_late = pd.Timestamp('2026-07-29', tz='UTC').timestamp()
    chain_late = [x for x in chain if x[0] >= t_late]
    print('fresh 500 USD from 2026-07-29 (same 1y grid and prints, new sleeve; signals', len(chain_late), ')')
    late_rows = []
    for ver in ('d1_gtd', 'd2_gtd'):
        out_l, _ = simulate(chain_late, ver, cc, sleeve, chain_end, stack=False)
        d_l = daily_series(out_l, sleeve, t_late, chain_end, as_of=data_end)
        st_l = daily_stats(d_l)
        late_rows.append(dict(version=ver, pnl=st_l['total_pnl'], roi=st_l['total_pnl'] / sleeve,
                              max_dd=st_l['max_drawdown'], mean=st_l['mean_daily_pnl'], std=st_l['daily_std'],
                              copies=sum(1 for x in out_l), unresolved=sum(not x['resolved'] for x in out_l)))
        print(ver, 'fresh Jul29', {k: (round(v, 3) if isinstance(v, float) else v) for k, v in late_rows[-1].items()})
        # Aug-Nov slice of the FULL chain daily (capital already compounded)
        d_full = daily_by[ver]
        aug_nov = d_full[d_full['date'] >= '2026-08-01']['pnl'].sum()
        print(ver, 'Aug-Nov P&L inside full chain (resolution date)', round(float(aug_nov), 2))

    payload['daily'] = stats_by['d2_gtd']
    payload['daily_d1'] = stats_by['d1_gtd']
    payload['compare_d1_d2'] = rows
    payload['fresh_jul29'] = late_rows
    json.dump(payload, open(tagged(WI + '/summary_delay_backtest.json'), 'w'), indent=1,
              default=lambda o: None if (isinstance(o, float) and o != o) else (float(o) if hasattr(o, '__float__') else str(o)))
    onc1 = S[(S.book == 'once') & (S.version == 'd1_gtd')][['start', 'end', 'copies', 'fill_rate', 'pnl', 'cash_end', 'unresolved', 'unresolved_cost']]
    print('once d1_gtd per window')
    print(onc1.round(3).to_string(index=False))
    filled1 = onc1[onc1.copies > 0]
    print('once d1_gtd windows won', int((filled1.pnl > 0).sum()), 'lost', int((filled1.pnl < 0).sum()),
          'flat', int((filled1.pnl == 0).sum()), 'empty', int((onc1.copies == 0).sum()))



def mark_open_fills(fills, p0_of=None):
    """Mark unresolved fills to live CLOB mid (else last trade, else Gamma). Returns a summary dict."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from copytrade.tracker import _get_json

    def live_price(token):
        mid = last = gamma = None
        closed = False
        try:
            r = _get_json(f'https://clob.polymarket.com/midpoint?token_id={token}')
            if r and r.get('mid') is not None:
                mid = float(r['mid'])
        except Exception:
            pass
        try:
            r = _get_json(f'https://clob.polymarket.com/last-trade-price?token_id={token}')
            if r and r.get('price') is not None:
                last = float(r['price'])
        except Exception:
            pass
        try:
            g = _get_json(f'https://gamma-api.polymarket.com/markets?clob_token_ids={token}&limit=5')
            if isinstance(g, list) and g:
                m = g[0]
                closed = str(m.get('closed')).lower() in ('true', '1')
                toks, prices = m.get('clobTokenIds'), m.get('outcomePrices')
                if isinstance(toks, str):
                    toks = json.loads(toks or '[]')
                if isinstance(prices, str):
                    prices = json.loads(prices or '[]')
                if toks and prices and token in toks:
                    gamma = float(prices[toks.index(token)])
        except Exception:
            pass
        if mid is not None and 0 < mid < 1:
            return mid, 'clob_mid', closed
        if last is not None and 0 <= last <= 1:
            return last, 'last_trade', closed
        if gamma is not None and 0 <= gamma <= 1:
            return gamma, 'gamma', closed
        return None, None, closed

    open_ = []
    for x in fills:
        if x['resolved']:
            continue
        p0 = (p0_of or {}).get((int(x['ts']), x['token']))
        fill_px = (p0 + x['slip']) if p0 is not None else None
        sh = (x['cost'] / fill_px) if fill_px and fill_px > 0 else None
        open_.append((x, sh))
    tokens = {x['token'] for x, _ in open_}
    px = {}
    with ThreadPoolExecutor(8) as ex:
        futs = {ex.submit(live_price, t): t for t in tokens}
        for fut in as_completed(futs):
            tok = futs[fut]
            try:
                px[tok] = fut.result()
            except Exception:
                px[tok] = (None, None, False)
    cost = value = 0.0
    priced = unpriced = win = lose = closed_n = 0
    sources = {}
    for x, sh in open_:
        p, src, closed = px.get(x['token'], (None, None, False))
        if closed:
            closed_n += 1
        if p is None or sh is None:
            unpriced += 1
            continue
        priced += 1
        sources[src or '?'] = sources.get(src or '?', 0) + 1
        cost += x['cost']
        value += sh * p
        if p >= 0.95:
            win += 1
        if p <= 0.05:
            lose += 1
    return dict(n=len(open_), priced=priced, unpriced=unpriced, closed_unresolved=closed_n,
                cost=cost, value=value, upnl=value - cost, winners_ge95=win, losers_le05=lose,
                unpriced_cost=sum(x['cost'] for x, sh in open_) - cost, sources=sources)


def _realism_summary(stat, fills):
    """How often intended size (after cap and cash, before book clip) exceeds source buy or book."""
    rows = stat.pop('realism', []) or []
    n = len(rows)
    def pct(xs):
        if not xs:
            return None
        s = sorted(xs)
        pick = lambda q: s[min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))]
        return dict(p50=pick(0.5), p90=pick(0.9), p99=pick(0.99), max=s[-1], n=len(s))
    vs_buy = [r['intended'] / r['buy'] for r in rows if r.get('buy') and r['buy'] > 0]
    vs_book = [r['intended'] / r['avail'] for r in rows if r.get('avail') and r['avail'] > 0]
    vs_buy_f = [r['filled'] / r['buy'] for r in rows if r.get('buy') and r['buy'] > 0]
    return dict(
        n=n,
        over_source_10=int(stat.get('over_source_10') or 0),
        over_source_100=int(stat.get('over_source_100') or 0),
        over_book_10=int(stat.get('over_book_10') or 0),
        book_clip=int(stat.get('book_clip') or 0),
        book_unfilled=int(stat.get('book_unfilled') or 0),
        rounded_up=int(stat.get('rounded_up') or 0),
        intended_vs_source_buy=pct(vs_buy),
        filled_vs_source_buy=pct(vs_buy_f),
        intended_vs_book=pct(vs_book),
        note='book = shares that trade through our GTD limit in the 45s print window (not a full order book)',
    )


def run_prop(cap_frac=None):
    """Long backtest with proportional sizing at d1_gtd: once and every, vs fixed 5-share d1_gtd.

    Optional DL_PROP_JOBS=every:100000:skip,every:500:roundup runs only those books (load chain/NAV once).
    min_mode skip drops copies below 5 shares / $1; roundup raises them to the min when cash allows.
    """
    import pandas as pd
    ctx = load_chain()
    cc, picks, cuts, T, bounds, chain_end = (ctx[k] for k in
        ('cc', 'picks', 'cuts', 'T', 'bounds', 'chain_end'))
    if os.environ.get('DL_PROP_CAP'):
        cap_frac = float(os.environ['DL_PROP_CAP'])
    elif cap_frac is None:
        cap_frac = float(cc.get('size_cap_frac', 0.10))
    raw, chain, missing, empty, data_end, coverage = (ctx[k] for k in
        ('raw', 'chain', 'missing', 'empty', 'data_end', 'coverage'))
    default_sleeve = float(ctx['sleeve'])
    sigs, months = _print_month_coverage(raw, missing, empty)
    coverage['print_months'] = months
    coverage['print_entries'] = len(sigs)
    coverage['print_simulated'] = sum(r['simulated'] for r in months)
    coverage['print_skipped'] = missing
    print('print coverage simulated', coverage['print_simulated'], 'of', coverage['print_entries'],
          'missing', missing, flush=True)

    caps = json.load(open(WI + '/delay_trade_caps.json')) if os.path.exists(WI + '/delay_trade_caps.json') else {}
    print('building point-in-time whale NAVs', flush=True)
    nav_table = build_nav_table(chain, caps)
    n_zero = sum(1 for v in nav_table.values() if v['approx'])
    n_cap = sum(1 for v in nav_table.values() if v['capped'])
    n_cm = sum(1 for v in nav_table.values() if v['cost_mark'])
    n_cold = sum(1 for v in nav_table.values() if v['cold'])
    print('nav rows', len(nav_table), 'nav_zero_or_missing', n_zero, 'capped_tape', n_cap,
          'any_cost_mark', n_cm, 'within_7d_of_first_trade', n_cold, flush=True)

    p0_of = {(int(r[0]), r[2]): float(r[3]) for r in chain}
    start_ts = next((a for c, a, b in bounds if picks[c]), T[0])
    jobs_env = os.environ.get('DL_PROP_JOBS', '').strip()
    if jobs_env:
        variants = []
        for raw_job in jobs_env.split(','):
            book, bank, mode = raw_job.strip().split(':')
            book, mode = book.strip().lower(), mode.strip().lower()
            bank = float(bank)
            stack = book == 'every'
            name = f"d1_gtd_prop_{book}_{int(bank) if bank == int(bank) else bank}_{mode}"
            variants.append((name, 'd1_gtd', stack, 'prop', bank, mode))
    else:
        variants = [
            ('d1_gtd_fixed', 'd1_gtd', False, 'fixed', default_sleeve, 'skip'),
            ('d1_gtd_prop_once', 'd1_gtd', False, 'prop', default_sleeve, 'skip'),
            ('d1_gtd_prop_every', 'd1_gtd', True, 'prop', default_sleeve, 'skip'),
        ]
    books, stats, dailies, fills, marks, realism = {}, {}, {}, {}, {}, {}
    rows, segs = [], []
    for name, ver, stack, mode, sleeve, min_mode in variants:
        print('simulate', name, 'sleeve', sleeve, 'min_mode', min_mode, flush=True)
        out, stat = simulate(chain, ver, cc, sleeve, chain_end, stack=stack,
                             size_mode=mode, cap_frac=cap_frac, nav_table=nav_table, min_mode=min_mode)
        decisions = stat.pop('decisions', [])
        realism[name] = _realism_summary(stat, out)
        books[name] = stat
        fills[name] = out
        kind = 'every' if stack else 'once'
        rows.append(dict(book=kind, mode=mode, min_mode=min_mode, sleeve=sleeve,
                         cutoff=f'{cuts[0]}..', version=name, **summarize(out, stat, sleeve)))
        for c, a, b in bounds:
            seg = [x for x in out if a <= x['ts'] < b]
            n = len(seg)
            segs.append(dict(
                book=kind, version=name, cutoff=c,
                start=pd.Timestamp(a, unit='s', tz='UTC').strftime('%Y-%m-%d'),
                end=pd.Timestamp(b, unit='s', tz='UTC').strftime('%Y-%m-%d'),
                copies=n, fill_rate=window_fill(decisions, a, b, n),
                pnl=sum(x['pnl'] for x in seg if x['resolved']),
                unresolved=sum(not x['resolved'] for x in seg),
                unresolved_cost=sum(x['cost'] for x in seg if not x['resolved']),
                cash_end=cash_at(b, out, sleeve),
            ))
        daily = daily_series(out, sleeve, start_ts, chain_end, as_of=data_end)
        dailies[name] = daily
        stats[name] = daily_stats(daily)
        n_open = sum(not x['resolved'] for x in out)
        do_mark = os.environ.get('DL_PROP_MARK', 'auto')
        if do_mark == '0' or (do_mark == 'auto' and n_open > 400):
            print('skip marking open', name, 'unresolved', n_open, flush=True)
            marks[name] = dict(n=n_open, priced=0, unpriced=n_open, upnl=None, skipped=True)
        else:
            print('marking open', name, 'unresolved', n_open, flush=True)
            marks[name] = mark_open_fills(out, p0_of)
            marks[name]['equity_mtm'] = sleeve + stats[name]['total_pnl'] + marks[name]['upnl']

    R, S = pd.DataFrame(rows), pd.DataFrame(segs)
    R.to_csv(tagged(WI + '/delay_prop_rows.csv'), index=False)
    S.to_csv(tagged(WI + '/delay_prop_windows.csv'), index=False)
    for name, daily in dailies.items():
        daily.to_csv(tagged(WI + f'/delay_daily_{name}.csv'), index=False)
        json.dump(stats[name], open(tagged(WI + f'/delay_daily_stats_{name}.json'), 'w'), indent=1)

    def won_lost(name):
        w = S[S.version == name]
        filled = w[w['copies'] > 0]
        return dict(won=int((filled.pnl > 0).sum()), lost=int((filled.pnl < 0).sum()),
                    flat=int((filled.pnl == 0).sum()), empty=int((w.copies == 0).sum()))

    def monthly(df):
        g = df.copy()
        g['ym'] = g['date'].str[:7]
        return g.groupby('ym', sort=True)['pnl'].sum()

    print('proportional sizing: copy USD = (wallet buy / wallet NAV before trade) * our equity '
          f'(open at cost), clipped to {cap_frac:.0%} of equity and to free cash; min 5 shares and $1')
    cmp_rows = []
    for name, _, _, mode, sleeve, min_mode in variants:
        st, sm, wl, mk = stats[name], books[name], won_lost(name), marks[name]
        cmp_rows.append(dict(
            variant=name, sleeve=sleeve, min_mode=min_mode, pnl=st['total_pnl'], roi=st['total_pnl'] / sleeve,
            won=wl['won'], lost=wl['lost'], empty=wl['empty'],
            max_dd=st['max_drawdown'], max_dd_pct=st['max_drawdown_pct'],
            mean=st['mean_daily_pnl'], std=st['daily_std'], pct_pos=st['pct_days_positive'],
            copies=len(fills[name]),
            no_cash=int(sm.get('no_cash') or 0),
            no_cash_pct=(int(sm.get('no_cash') or 0) / sm['signals']) if sm.get('signals') else None,
            signals=int(sm.get('signals') or 0),
            below_min=int(sm.get('below_min') or 0),
            rounded_up=int(sm.get('rounded_up') or 0),
            cap_hit=int(sm.get('cap_hit') or 0),
            cap_below_min=int(sm.get('cap_below_min') or 0),
            rounded_over_cap=int(sm.get('rounded_over_cap') or 0),
            no_cash_cap_below_min=int(sm.get('no_cash_cap_below_min') or 0),
            min_cash=sm.get('min_cash'), mean_cash=sm.get('mean_cash'),
            days_cash_below_1=sm.get('days_cash_below_1'),
            days_cash_below_5=sm.get('days_cash_below_5'),
            longest_cash_below_1_days=sm.get('longest_cash_below_1_days'),
            longest_cash_below_5_days=sm.get('longest_cash_below_5_days'),
            held=int(sm.get('held') or 0),
            mean_deployed=sm.get('mean_deployed'), max_deployed=sm.get('max_deployed'),
            max_token=sm.get('max_token_exposure'),
            nav_approx=int(sm.get('nav_approx') or 0), nav_capped=int(sm.get('nav_capped') or 0),
            nav_cost_mark=int(sm.get('nav_cost_mark') or 0),
            unresolved=int(sum(not x['resolved'] for x in fills[name])),
            unresolved_cost=float(sum(x['cost'] for x in fills[name] if not x['resolved'])),
            over_source_10=realism[name]['over_source_10'],
            over_source_100=realism[name]['over_source_100'],
            over_book_10=realism[name]['over_book_10'],
            book_clip=realism[name]['book_clip'],
            book_unfilled=realism[name]['book_unfilled'],
            upnl=mk.get('upnl'), equity_mtm=mk.get('equity_mtm'),
            priced=mk.get('priced'), unpriced=mk.get('unpriced'),
        ))
    C = pd.DataFrame(cmp_rows)
    print(C.round(3).to_string(index=False))
    mon = pd.DataFrame({name: monthly(dailies[name]) for name, *_ in variants})
    print('monthly realized P&L (resolution date)')
    print(mon.round(2).to_string())
    for name, *_ in variants:
        ev = S[S.version == name][['start', 'end', 'copies', 'fill_rate', 'pnl', 'cash_end', 'unresolved', 'unresolved_cost']]
        print(name, 'per window')
        print(ev.round(3).to_string(index=False))
        print(name, 'realism', realism[name])

    # Only write the canonical 1y charts when this is the default 500 once/every run.
    if not jobs_env and 'd1_gtd_prop_once' in dailies and 'd1_gtd_prop_every' in dailies:
        headline = 'd1_gtd_prop_once'
        chart = os.environ.get('DL_CHART', WI + '/daily_pnl_1y_prop.png')
        chart_e = os.environ.get('DL_CHART_EVERY', WI + '/daily_pnl_1y_prop_every.png')
        st = stats[headline]
        write_chart(dailies[headline], chart, sleeve=default_sleeve,
                    title='Copia proporcional a 1 s (orden limite del bot) · una posicion por mercado',
                    subtitle=('P&L realizado el dia en que se resuelve cada apuesta  ·  equity = '
                              f"{default_sleeve:g} USD + P&L acumulado  ·  "
                              f"{st['start']} – {st['end']} UTC  ·  sizing = fraccion de la wallet * nuestra equity  ·  "
                              f"tope {cap_frac:.0%}  ·  sin mark-to-market en la curva"))
        st_e = stats['d1_gtd_prop_every']
        write_chart(dailies['d1_gtd_prop_every'], chart_e, sleeve=default_sleeve,
                    title='Copia proporcional a 1 s (orden limite del bot) · cada compra (apila)',
                    subtitle=('P&L realizado el dia en que se resuelve cada apuesta  ·  equity = '
                              f"{default_sleeve:g} USD + P&L acumulado  ·  "
                              f"{st_e['start']} – {st_e['end']} UTC  ·  sizing = fraccion de la wallet * nuestra equity  ·  "
                              f"tope {cap_frac:.0%}  ·  sin mark-to-market en la curva"))
        print('daily chart', chart)
        print('daily chart every', chart_e)
        print('daily stats', headline, {k: (round(v, 4) if isinstance(v, float) else v) for k, v in st.items()})

    payload = dict(cap_frac=cap_frac, sizing='prop: (buy_usd / whale_nav_before) * our_equity, clip cash and cap',
                   nav='implied-cash + inventory at last trade price strictly before t',
                   coverage=coverage, compare=C.to_dict('records'),
                   monthly=mon.reset_index().to_dict('records'),
                   windows=S.to_dict('records'), rows=R.to_dict('records'),
                   daily={name: stats[name] for name, *_ in variants},
                   marks=marks, realism=realism, nav_rows=len(nav_table),
                   nav_diagnostics=dict(rows=len(nav_table), nav_zero_or_missing=n_zero, capped_tape=n_cap,
                                        any_cost_mark=n_cm, within_7d_of_first_trade=n_cold))
    json.dump(payload, open(tagged(WI + '/summary_delay_prop.json'), 'w'), indent=1,
              default=lambda o: None if (isinstance(o, float) and o != o) else (float(o) if hasattr(o, '__float__') else str(o)))



if __name__ == '__main__':
    step = sys.argv[1]
    if step == 'fetch':
        fetch(sys.argv[2])
    else:
        {'need': need, 'run': run, 'prop': run_prop}[step]()
