"""Research data pull (analysis only): recent trades of the wallet_history wallets, plus per-token minute prices
and market metadata for the trades the copy studies need. Writes <WI_DIR>/trades.sqlite; resumable."""
import json, os, sqlite3, sys, time, random, urllib.error
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..'))
from copytrade.tracker import _get_json
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from copy_sim import fetch_trades  # noqa: E402
from ext_kpis import WI  # noqa: E402

OUT = WI + '/trades.sqlite'
HIST = os.path.expanduser('~/Library/Application Support/polymarket-roboadvisor/wallet_history.sqlite')
SINCE = time.time() - float(os.environ.get('WI_SINCE_DAYS', 150)) * 86400
MAX_PAGES = int(os.environ.get('WI_MAX_PAGES', 40))


def db():
    c = sqlite3.connect(OUT, timeout=300)
    c.executescript("""
    pragma journal_mode=wal;
    create table if not exists trades(wallet, tx, side, token, condition, size real, price real, ts integer, title, slug, event_slug, outcome,
        primary key (wallet, tx, token, side, ts, size, price));
    create table if not exists wallet_done(wallet primary key, n integer, oldest integer);
    create table if not exists prices(token, t0 integer, points text, primary key (token, t0));
    create table if not exists markets(condition primary key, payload text);""")
    return c


def pull_wallet(w):
    trades, _ = fetch_trades(w, SINCE, MAX_PAGES, _get_json)
    return [(w, t['tx'], t['side'], t['token'], t['condition'], t['size'], t['price'], t['ts'], t['title'], t['slug'], t['event_slug'], t['outcome'])
            for t in trades]


def step_trades_since(wallets, since, workers=4):
    """Add trades newer than `since` for the given wallets (no wallet_done bookkeeping: tops up an existing pull)."""
    c = db()
    def job(w):
        try:
            return w, fetch_trades(w, since, MAX_PAGES, _get_json)[0], None
        except Exception as e:
            return w, [], e
    with ThreadPoolExecutor(workers) as ex:
        for i, (w, tr, err) in enumerate(ex.map(job, wallets)):
            if err:
                print('fail', w[:6], err, flush=True); continue
            c.executemany('insert or ignore into trades values (?,?,?,?,?,?,?,?,?,?,?,?)',
                          [(w, t['tx'], t['side'], t['token'], t['condition'], t['size'], t['price'], t['ts'], t['title'], t['slug'], t['event_slug'], t['outcome']) for t in tr])
            c.commit()
            print(i, w[:6], len(tr), flush=True)


def step_trades():
    c = db()
    wallets = [r[0] for r in sqlite3.connect(f'file:{HIST}?mode=ro', uri=True).execute('select wallet from wallets')]
    done = {r[0] for r in c.execute('select wallet from wallet_done')}
    todo = [w for w in wallets if w not in done]
    print('wallets', len(wallets), 'todo', len(todo), flush=True)
    def job(w):
        try:
            return w, pull_wallet(w), None
        except Exception as e:
            return w, [], e
    with ThreadPoolExecutor(4) as ex:
        for i, (w, rows, err) in enumerate(ex.map(job, todo)):
            if err:
                print('fail', w[:6], err, flush=True); continue
            c.executemany('insert or ignore into trades values (?,?,?,?,?,?,?,?,?,?,?,?)', rows)
            c.execute('insert or replace into wallet_done values (?,?,?)', (w, len(rows), min((r[7] for r in rows), default=None)))
            c.commit()
            if i % 10 == 0:
                print(i, w[:6], len(rows), flush=True)


OFFSETS = (30, 120, 600, 3600, 86400)


def _points_at(pts, t0, offsets=OFFSETS):
    """From sorted (t, p) minute points: the point before t0 and the first point at/after t0+offset."""
    before = [p for t, p in pts if t <= t0]
    out = {'pre': before[-1] if before else None}
    for off in offsets:
        nxt = [p for t, p in pts if t0 + off <= t <= t0 + off + 6 * 3600]
        out[str(off)] = nxt[0] if nxt else None
    return out


def _history(token, start, end):
    h = _get_json(f"https://clob.polymarket.com/prices-history?market={token}&startTs={start}&endTs={end}&fidelity=1").get('history', [])
    return sorted((int(x['t']), float(x['p'])) for x in h)


def price_points(token, t0, offsets=OFFSETS):
    """Minute prices from t0-10min to t0+24h; kept: first point at/after t0+offset for each offset, and the point before t0."""
    return _points_at(_history(token, t0 - 600, t0 + 86400 + 120), t0, offsets)


def token_points(token, t0s):
    """One history request covering several entry times of the same token (span <= ~6 days); points per t0."""
    pts = _history(token, min(t0s) - 600, max(t0s) + 86400 + 120)
    return {t0: _points_at(pts, t0) for t0 in t0s}


def step_prices(pairs, workers=8):
    c = db()
    have = {(r[0], r[1]) for r in c.execute('select token, t0 from prices')}
    todo = [p for p in pairs if p not in have]
    print('price requests', len(todo), flush=True)
    def job(p):
        for attempt in range(3):
            try:
                return p, price_points(*p)
            except Exception as e:
                time.sleep(1 + attempt)
        return p, None
    with ThreadPoolExecutor(workers) as ex:
        for i, (p, pts) in enumerate(ex.map(job, todo)):
            if pts is not None:
                c.execute('insert or replace into prices values (?,?,?)', (p[0], p[1], json.dumps(pts)))
            if i % 50 == 0:
                c.commit()
            if i % 200 == 0:
                print('prices', i, flush=True)
    c.commit()


def step_token_prices(tok_t0s, workers=8):
    """tok_t0s: {token: [t0, ...]}; groups each token's t0s into chunks spanning <= 5 days, one request per chunk."""
    c = db()
    have = {(r[0], r[1]) for r in c.execute('select token, t0 from prices')}
    jobs = []
    for tok, t0s in tok_t0s.items():
        t0s = sorted({int(t) for t in t0s if (tok, int(t)) not in have})
        chunk = []
        for t in t0s:
            if chunk and t - chunk[0] > 5 * 86400:
                jobs.append((tok, chunk)); chunk = []
            chunk.append(t)
        if chunk:
            jobs.append((tok, chunk))
    print('token price requests', len(jobs), 'points', sum(len(j[1]) for j in jobs), flush=True)
    def job(j):
        for attempt in range(3):
            try:
                return j, token_points(*j)
            except Exception:
                time.sleep(1 + 2 * attempt)
        return j, None
    with ThreadPoolExecutor(workers) as ex:
        for i, (j, res) in enumerate(ex.map(job, jobs)):
            if res is not None:
                c.executemany('insert or replace into prices values (?,?,?)', [(j[0], t0, json.dumps(v)) for t0, v in res.items()])
            if i % 50 == 0:
                c.commit()
            if i % 500 == 0:
                print('token prices', i, flush=True)
    c.commit()


def step_markets(conditions, batch=40, workers=4, refresh_open=False):
    """refresh_open: markets stored while still open are looked up again (they may have resolved since)."""
    c = db()
    have = {r[0] for r in c.execute('select condition, payload from markets') if not refresh_open or json.loads(r[1]).get('closed')}
    todo = [x for x in conditions if x not in have]
    print('market lookups', len(todo), flush=True)
    def job(chunk):
        q = '&'.join(f'condition_ids={x}' for x in chunk); got = []
        for closed in ('true', 'false'):
            try:
                rows = _get_json(f'https://gamma-api.polymarket.com/markets?{q}&closed={closed}&limit={batch}&include_tag=true')
            except Exception as e:
                print('market fail', e, flush=True); continue
            got += rows if isinstance(rows, list) else rows.get('data', [])
        return got
    chunks = [todo[i:i + batch] for i in range(0, len(todo), batch)]
    with ThreadPoolExecutor(workers) as ex:
        for i, rows in enumerate(ex.map(job, chunks)):
            for m in rows:
                keep = {k: m.get(k) for k in ('conditionId', 'question', 'closed', 'outcomes', 'outcomePrices', 'clobTokenIds', 'category', 'tags', 'endDate', 'umaResolutionStatus', 'events')}
                if keep.get('events'):
                    keep['events'] = [{k: e.get(k) for k in ('slug', 'title', 'category', 'tags')} for e in keep['events']]
                c.execute('insert or replace into markets values (?,?)', (m.get('conditionId'), json.dumps(keep)))
            c.commit()
            if i % 25 == 0:
                print('markets', i * batch, flush=True)


if __name__ == '__main__':
    step = sys.argv[1]
    if step == 'trades':
        step_trades()
    elif step == 'token_prices':
        step_token_prices(json.load(open(sys.argv[2])), int(os.environ.get('WI_WORKERS', 8)))
    elif step == 'trades_since':
        step_trades_since(json.load(open(sys.argv[2])), float(sys.argv[3]))
    elif step == 'markets_refresh':
        step_markets(json.load(open(sys.argv[2])), refresh_open=True)
    elif step in ('prices', 'markets'):
        pairs = json.load(open(sys.argv[2]))
        step_prices([tuple(p) for p in pairs]) if step == 'prices' else step_markets(pairs)
