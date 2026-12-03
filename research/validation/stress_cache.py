"""Build one cached input for the overnight stress tests of the prop/every/round-up copy backtest (analysis only).

Reuses research/wallet_indices/delay_backtest.load_chain + build_nav_table (no logic copied) and adds, per signal:
  * usd_first : the wallet's USD bought in the first second of the entry (point-in-time; the backtest's `usd` is the
                whole 24h-chained entry, i.e. includes later buys);
  * fee_rate  : Polymarket taker fee rate of the market (fee table in force since 2026-11-20, by tags);
  * two_sided : the wallet bought another outcome of the same market/event in the 7 days before (bot skip_two_sided);
  * cat, cond, event.
Writes WI/stress_cache.pkl. Run on the Mac:  python research/validation/stress_cache.py [extra]
(two_sided_cond: only another outcome of the same market, the narrow reading of the bot rule.)
"""
import json, os, pickle, sqlite3, sys, time
from collections import defaultdict
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'wallet_indices'))
sys.path.insert(0, os.path.join(HERE, '..', '..'))
import delay_backtest as DB  # noqa: E402
from ext_kpis import WI, DAY  # noqa: E402

CACHE = WI + '/stress_cache.pkl'


def fee_rate(labels, slug=''):
    s = set(labels)
    if 'Geopolitics' in s:
        return 0.0
    if 'Crypto' in s or 'Crypto Prices' in s or 'Bitcoin' in s:
        short = ('5M' in s or '15M' in s) and ('Up or Down' in s)
        return 0.05 if (short and 'Bitcoin' in s) else 0.01
    if s & {'Sports', 'Esports', 'Games'}:
        return 0.05
    if s & {'Finance', 'Stocks', 'Equities', 'Tech'}:
        return 0.05
    if 'Politics' in s or 'Elections' in s:
        return 0.05 if (s & {'Elections', 'Midterms', 'US Election', 'Global Elections', 'House Elections'}) else 0.01
    if s & {'Economics', 'Economy', 'Culture', 'Weather', 'Mentions', 'Pop Culture'}:
        return 0.01
    return 0.05


def main(refresh_extra=False):
    """refresh_extra: keep the cached chain and NAV table (slow) and only recompute the per-signal extras."""
    t0 = time.time()
    if refresh_extra:
        old = pickle.load(open(CACHE, 'rb'))
        ctx, nav = old['ctx'], old['nav']
    else:
        ctx = DB.load_chain(bankroll=100)
    chain = ctx['chain']
    print('chain', len(chain), 'load', round(time.time() - t0), 's', flush=True)
    caps = json.load(open(WI + '/delay_trade_caps.json')) if os.path.exists(WI + '/delay_trade_caps.json') else {}
    if not refresh_extra:
        nav = DB.build_nav_table(chain, caps)
    print('nav rows', len(nav), round(time.time() - t0), 's', flush=True)
    tr = sqlite3.connect(f'file:{WI}/trades.sqlite?mode=ro', uri=True, timeout=120)
    wallets = sorted({r[1] for r in chain})
    first_usd, buys = defaultdict(float), defaultdict(list)
    tok_cond, tok_event = {}, {}
    q = 'select wallet, token, condition, event_slug, size, price, ts from trades where side="BUY" and wallet in (%s)' % ','.join('?' * len(wallets))
    for w, tok, cond, ev, size, price, ts in tr.execute(q, wallets):
        first_usd[(w, tok, int(ts))] += float(size) * float(price)
        tok_cond[tok], tok_event[tok] = cond, ev
        buys[w].append((int(ts), tok, cond, ev))
    for w in buys:
        buys[w].sort()
    labels = {}
    for cond, payload in tr.execute('select condition, payload from markets'):
        m = json.loads(payload)
        labels[cond] = [t.get('label') for t in (m.get('tags') or [])]
    import bisect
    extra = {}
    for row in chain:
        ts, w, tok = int(row[0]), row[1], row[2]
        cond, ev = tok_cond.get(tok), tok_event.get(tok)
        arr = buys.get(w, [])
        lo = bisect.bisect_left(arr, (ts - 7 * DAY,))
        hi = bisect.bisect_left(arr, (ts,))
        two = any(x[1] != tok and (x[2] == cond or (ev and x[3] == ev)) for x in arr[lo:hi])
        two_cond = any(x[1] != tok and x[2] == cond for x in arr[lo:hi])
        lab = labels.get(cond, [])
        extra[(ts, w, tok)] = dict(usd_first=first_usd.get((w, tok, ts), 0.0), fee_rate=fee_rate(lab),
                                   two_sided=two, two_sided_cond=two_cond, cond=cond, event=ev,
                                   cat='Sports' if set(lab) & {'Sports', 'Esports', 'Games'} else (lab[0] if lab else 'NA'))
    pickle.dump(dict(ctx=ctx, nav=nav, extra=extra), open(CACHE, 'wb'), protocol=4)
    print('wrote', CACHE, round(time.time() - t0), 's', flush=True)


if __name__ == '__main__':
    main(refresh_extra='extra' in sys.argv[1:])
