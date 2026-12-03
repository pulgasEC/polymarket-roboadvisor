"""Backtest whale NAV (implied cash + inventory, delay_backtest.build_nav_table) vs the live bot's NAV source
(copytrade.wallet_nav.fetch_wallet_nav: Data API position value + on-chain USDC) for the wallets of the last
cutoff, at each wallet's latest signal. A ratio live/backtest far from 1 means the backtest sized copies
differently from what the bot does. Read-only API calls. Prints truncated wallets only.
"""
import os, pickle, sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import stress_sim  # noqa: E402,F401
from stress_cache import CACHE  # noqa: E402
from copytrade import wallet_nav  # noqa: E402


def main():
    C = pickle.load(open(CACHE, 'rb'))
    picks = C['ctx']['picks']
    last = sorted(c for c in picks if picks[c])[-3:]
    ws = sorted({w for c in last for w in picks[c]})
    latest = {}
    for (w, t), v in C['nav'].items():
        if w in ws and (w not in latest or t > latest[w][0]):
            latest[w] = (t, v['nav'])
    import statistics
    ratios = []
    for w in ws:
        if w not in latest:
            continue
        try:
            got = wallet_nav.fetch_wallet_nav(w)
            live = float(got['nav']) if got else None
        except Exception as e:  # noqa: BLE001
            print('nav fetch failed', w[:6], type(e).__name__)
            live = None
        bt = latest[w][1]
        r = live / bt if (live and bt > 0) else None
        if r:
            ratios.append(r)
        print(w[:6] + '…' + w[-4:], 'backtest_nav', round(bt, 0), 'live_nav_now', None if live is None else round(live, 0),
              'ratio', None if r is None else round(r, 2), flush=True)
    if ratios:
        print('median live/backtest NAV ratio', round(statistics.median(ratios), 2), 'n', len(ratios))


if __name__ == '__main__':
    main()
