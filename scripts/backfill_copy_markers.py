"""Give held copy positions their missing copytrade:position marker (one-off repair).

A copy BUY booked as 'expired'/'uncertain' (before the unseen-fill fix) lost its marker, so the
router's SL/TP could sell it and the wallet's exit was not mirrored. For every holding without a
marker, the newest copy BUY attempt on the token names the wallet ("[CopyTrade:<name>] ..."); the
name is resolved to an address through the tracked-wallet cache. Dry run unless --apply.

    .venv.nosync/bin/python scripts/backfill_copy_markers.py [--database advisor.sqlite] [--apply]
"""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import store  # noqa: E402

# the repair logic lives in copytrade.executor (it also runs with every venue sync)
from copytrade.executor import _label, missing_markers, resolve_wallets  # noqa: E402,F401


def main(argv=None):
    from copytrade.tracker import SELECTION_DEFAULTS, load_selection_cache
    parser = argparse.ArgumentParser()
    parser.add_argument('--database', default='advisor.sqlite')
    parser.add_argument('--whales', default=os.path.expanduser(SELECTION_DEFAULTS['cache_path']))
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    cache = load_selection_cache(Path(args.whales))
    if not cache:
        raise SystemExit(f'no tracked-wallet cache at {args.whales}')
    conn = store.connect(args.database)
    found, skipped = missing_markers(conn, resolve_wallets(cache['whales']))
    for token, meta in found:
        print(f"{'mark' if args.apply else 'would mark'} {token[:10]}… -> {meta['whale_name']} ({_label(meta['whale_address'])})")
    for token, why in skipped:
        print(f"skip {token[:10]}…: {why}")
    if args.apply and found:
        with conn:
            for token, meta in found:
                store.set_copy_position(conn, token, meta, only_if_missing=True)
    return found, skipped


if __name__ == '__main__':
    main()
