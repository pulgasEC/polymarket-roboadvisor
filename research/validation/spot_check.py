"""Hand-check 20 random copies of the baseline book against the raw data (trades.sqlite + market payloads + prints),
plus global accounting invariants. Prints a table with truncated wallets. Analysis only.
  python research/validation/spot_check.py [fills_csv]
"""
import json, os, pickle, random, sqlite3, sys
import pandas as pd
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import stress_sim as SS  # noqa: E402,F401  (sets sys.path)
import delay_backtest as DB  # noqa: E402
from stress_cache import CACHE  # noqa: E402
from ext_kpis import WI, DAY  # noqa: E402


def main(path):
    F = pd.read_csv(path)
    C = pickle.load(open(CACHE, 'rb'))
    chain, cc = C['ctx']['chain'], C['ctx']['cc']
    sig = {(int(r[0]), r[1], r[2]): r for r in chain}
    tr = sqlite3.connect(f'file:{WI}/trades.sqlite?mode=ro', uri=True)
    rng = random.Random(42)
    rows = []
    for i in rng.sample(range(len(F)), 20):
        x = F.iloc[i]
        ts, w, tok = int(x.ts), x.wallet, str(x.token)
        r = sig[(ts, w, tok)]
        buys = tr.execute('select ts, price, size from trades where wallet=? and token=? and side="BUY" and ts between ? and ?',
                          (w, tok, ts - DAY, ts)).fetchall()
        prior = [b for b in buys if b[0] < ts]
        at = [b for b in buys if b[0] == ts]
        cond = tr.execute('select condition from trades where token=? limit 1', (tok,)).fetchone()[0]
        m = json.loads(tr.execute('select payload from markets where condition=?', (cond,)).fetchone()[0])
        toks = json.loads(m['clobTokenIds']); px = [float(p) for p in json.loads(m['outcomePrices'])]
        res = px[toks.index(tok)] if tok in toks else None
        lim = DB.mirror_limit(r[3], cc['mirror_limit_ticks'])
        pts = [p for p in r[6] if ts + 1 <= p[0] <= ts + 1 + cc['mirror_order_ttl_seconds']]
        rows.append(dict(wallet=w[:6] + '…' + w[-4:], q=m.get('question', '')[:38], ts=pd.Timestamp(ts, unit='s').strftime('%m-%d %H:%M:%S'),
                         p0=r[3], first_fill_px=min((b[1] for b in at), default=None), entry_ok=not prior,
                         lim=round(lim, 3), our_px=round(x.price, 4), px_le_lim=x.price <= lim + 1e-9,
                         prints_in_win=len(pts), res_payload=res, res_bt=r[4], closed=m.get('closed'),
                         sh=round(x.sh, 2), cost=round(x.cost, 3), pnl=round(x.pnl, 3) if x.pnl == x.pnl else None,
                         pnl_check=round(x.sh * res - x.cost, 3) if (res is not None and x.pnl == x.pnl) else None,
                         end_after_ts=x.end >= ts))
    D = pd.DataFrame(rows)
    pd.set_option('display.width', 250)
    print(D.to_string(index=False))
    print('all entry_ok', D.entry_ok.all(), 'px<=lim', D.px_le_lim.all(), 'res match', (D.res_payload.round(2) == D.res_bt.round(2)).all(),
          'pnl match', ((D.pnl - D.pnl_check).abs() < 1e-3).all())
    D.to_csv(WI + '/validation/spot_check.csv', index=False)
    # global invariants
    dup = F.duplicated(['ts', 'wallet', 'token']).sum()
    print('dup copies', dup, 'negative cost', (F.cost <= 0).sum(), 'price>=0.99', (F.price >= 0.99).sum(),
          'pnl > payout-impossible', ((F.pnl.fillna(0) > F.sh - F.cost + 1e-6)).sum(),
          'pnl < -cost', ((F.pnl.fillna(0) < -F.cost - 1e-6)).sum())


if __name__ == '__main__':
    main(sys.argv[1] if len(sys.argv) > 1 else WI + '/validation/fills_baseline_100.csv')
