"""Offline preview by default. Authenticated execution requires an explicit flag."""
import os
os.environ.setdefault('PYDANTIC_DISABLE_PLUGINS', '1')
os.environ.setdefault('OMP_NUM_THREADS', '1')
os.environ.setdefault('KMP_DUPLICATE_LIB_OK', 'True')
import argparse
import time
from datetime import datetime, timezone
from decimal import Decimal
from functools import partial
from pathlib import Path
import bart
import engine
import store
import queries


def _make_scorer(scorer_choice, bart_weights, router_weights_path):
    bart_scorer = partial(bart.predict, weights=bart_weights)
    if scorer_choice == 'bart':
        return bart_scorer
    try:
        from research.serving import RouterServing
        serving = RouterServing(weights_path=router_weights_path)
        router_scorer = serving.as_engine_scorer()
        if scorer_choice == 'router':
            return router_scorer

        def blend(b_probs, r_probs):
            blended = [(b + r) / 2.0 for b, r in zip(b_probs, r_probs)]
            tot = sum(blended)
            return [float(p / tot) for p in blended]

        def blend_scorer(market):
            return blend(bart_scorer(market), router_scorer(market))

        def blend_batch(markets):  # engine.score_markets: the router part in one model call
            out = []
            for market, r_probs in zip(markets, router_scorer.batch(markets)):
                try:
                    if isinstance(r_probs, Exception):
                        raise r_probs
                    out.append(blend(bart_scorer(market), r_probs))
                except Exception as error:
                    out.append(error)
            return out

        blend_scorer.batch = blend_batch
        return blend_scorer
    except Exception:
        return bart_scorer


def print_attempts(attempts, tag=''):
    """One log line per order attempt of an engine.tick pass (blocked SELLs are not shown)."""
    for trade in attempts or ():
        if trade.direction == 'BUY' or trade.phase != 'blocked':
            print(f"{tag}{trade.token_id} {trade.direction} {trade.phase}", flush=True)


def slow_tick_report(start, marks, threshold):
    """One log line naming where a cycle spent its time once it ran past threshold seconds, else ''.

    marks: (phase, monotonic time the phase ended), in order; start: monotonic time the cycle began.
    """
    total = (marks[-1][1] if marks else start) - start
    if threshold <= 0 or total < threshold:
        return ''
    parts, prev = [], start
    for phase, ended in marks:
        parts.append(f"{phase} {ended - prev:.0f}s")
        prev = ended
    return f"[Tick] slow cycle: {total:.0f}s ({', '.join(parts)})"


def selection_config(copy_cfg, shadow):
    """Whale-selection settings: live uses whale_selection as is; shadow applies shadow_whale_selection on top
    (its own cache file, so live's whale_selection.json is never rewritten)."""
    cfg = dict(copy_cfg.get('whale_selection') or {})
    if shadow and copy_cfg.get('shadow_whale_selection'):
        cfg.update(copy_cfg['shadow_whale_selection'])
    return cfg


def _load_config(path):
    p = Path(path)
    if not p.is_file():
        return {}
    if p.suffix == '.json':
        import json
        for _ in range(5):
            try:
                with open(p, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except OSError:
                time.sleep(0.5)
        try:
            return json.loads(p.read_text(encoding='utf-8'))
        except Exception:
            return {}
    res = {}
    curr = None
    for line in p.read_text(encoding='utf-8').splitlines():
        line = line.split('#', 1)[0].rstrip()
        if not line:
            continue
        if not line.startswith(' ') and ':' in line:
            curr = line.split(':', 1)[0].strip()
            res[curr] = {}
        elif line.startswith('  ') and ':' in line and curr:
            k, v = line.strip().split(':', 1)
            res[curr][k.strip()] = v.strip().strip('"').strip("'")
    return res


def main(argv=None):
    parser=argparse.ArgumentParser(description='Minimal V3 outcome advisor')
    parser.add_argument('--config',default='config/strategy.json',help='Path to strategy config')
    parser.add_argument('--amount-per-buy',type=Decimal,default=None)
    parser.add_argument('--weekly-loss-limit',type=Decimal,default=None)
    parser.add_argument('--database',default='advisor.sqlite')
    parser.add_argument('--once',action='store_true',help='Perform one execution cycle and exit')
    parser.add_argument('--execute',action='store_true',help='Submit authenticated FAK attempts; default only previews')
    parser.add_argument('--shadow',action='store_true',help='Paper-trade a simulated bankroll against live Polymarket books; never sends live orders')
    parser.add_argument('--shadow-bankroll',type=Decimal,default=None,help='Starting shadow cash (default: 500)')
    parser.add_argument('--scorer',choices=['bart','router','blend'],default='blend',help='Scoring strategy (default: blend)')
    parser.add_argument('--router-weights',default='weights/hierarchical_router.joblib',help='Path to router weights')
    parser.add_argument('--stage',choices=['all','ops','extract','model','clob'],default='all',help='Stage to run (default: all)')
    args=parser.parse_args(argv)
    if args.shadow and args.execute:
        parser.error('Use --shadow or --execute, not both')
    if args.stage == 'ops':
        from ops.__main__ import run_ops_loop
        run_ops_loop(db_path=args.database)
        return 0
    cfg = _load_config(args.config)
    import faulthandler, signal
    try:  # `kill -USR1 <pid>` prints every thread's stack to stderr (diagnosing a slow cycle, no root needed)
        faulthandler.register(signal.SIGUSR1, all_threads=True)
    except (AttributeError, ValueError, OSError):  # no SIGUSR1, or stderr without a file descriptor (captured)
        pass
    slow_tick = float(cfg.get('runtime', {}).get('slow_tick_seconds', 300))
    bankroll_cfg = cfg.get('bankroll', {})
    engine.configure_exits(cfg.get('exits', {}))
    amount_per_buy = args.amount_per_buy if args.amount_per_buy is not None else Decimal(str(bankroll_cfg.get('amount_per_buy', '10.0')))
    if args.weekly_loss_limit is not None:
        weekly_raw = args.weekly_loss_limit
    else:
        weekly_raw = bankroll_cfg.get('weekly_loss_limit', 0)
    if weekly_raw is None or (isinstance(weekly_raw, str) and weekly_raw.strip().lower() in ('', 'null', 'none', 'disabled')):
        weekly_loss_limit = Decimal('0')
    else:
        weekly_loss_limit = weekly_raw if isinstance(weekly_raw, Decimal) else Decimal(str(weekly_raw))
    if args.shadow and args.database == 'advisor.sqlite':
        from shadow import DEFAULT_DB as SHADOW_DB
        args.database = SHADOW_DB
    if not amount_per_buy.is_finite() or amount_per_buy <= 0:
        parser.error('Settings must be positive finite values')
    if not weekly_loss_limit.is_finite() or weekly_loss_limit < 0:
        parser.error('Weekly loss limit must be a non-negative finite value (0 disables the cap)')
    weights=bart.load_weights(Path(__file__).parent/'weights/multinomial_bart.json')
    scorer_fn = _make_scorer(args.scorer, weights, args.router_weights)
    conn=store.connect(args.database)
    store.set_state(conn,'amount_per_buy',amount_per_buy)
    store.set_state(conn,'weekly_loss_limit',weekly_loss_limit)
    copy_cfg = cfg.get('copy_trading', {})
    copy_alloc = float(copy_cfg.get('allocation_pct', 0.50 if copy_cfg.get('enabled') else 0.0))
    copy_active = copy_alloc > 0.0
    store.set_state(conn, 'copy_trading_allocation_pct', str(copy_alloc))
    # Router sleeve: router.allocation_pct of capital (default: whatever copy trading leaves), never past 100% together.
    router_raw = cfg.get('router', {}).get('allocation_pct')
    router_room = round(max(0.0, 1.0 - copy_alloc), 9)  # 1 - 0.8 is 0.19999999999999996 in floats
    router_alloc = router_room if router_raw is None else min(float(router_raw), router_room)
    if router_raw is not None and router_alloc < float(router_raw):
        print(f"[Capital] router.allocation_pct {float(router_raw):.0%} + copy {copy_alloc:.0%} exceeds 100%; router capped at {router_alloc:.0%}", flush=True)
    store.set_state(conn, 'router_allocation_pct', str(router_alloc))
    print(f"[Capital] split of capital (cash + open position cost): copy trading {copy_alloc:.0%} / router {router_alloc:.0%}", flush=True)
    store.set_state(conn, 'copy_trading_enabled', copy_active)
    copy_mode = str(copy_cfg.get('mode', 'guarded')).lower()
    store.set_state(conn, 'copy_trading_mode', copy_mode)
    copy_runner = None
    if copy_active:
        from copytrade.tracker import CopyTradeTracker, WhaleTarget
        from copytrade.runner import CopyRunner
        whales = [
            WhaleTarget(address=w['address'], name=w['name'], enabled=w.get('enabled', True))
            for w in copy_cfg.get('whales', [])
        ] if 'whales' in copy_cfg else None
        seed_whales = whales or []
        copy_tracker = CopyTradeTracker(whales=[])  # filled by the first background selection
        copy_tracker.load_seen_from_db(conn)
    else:
        copy_tracker = None

    if not args.execute and not args.shadow:
        print('Offline check passed; model and storage loaded. No credentials or orders requested.')
        return 0
    import discovery
    if args.shadow:
        from shadow import ShadowClient, public_market_client, STARTING_CASH, seed_bankroll
        starting = args.shadow_bankroll if args.shadow_bankroll is not None else STARTING_CASH
        if not starting.is_finite() or starting <= 0:
            parser.error('Shadow bankroll must be a positive finite value')
        seed_bankroll(conn, starting)
        client = ShadowClient(public_market_client(), connection=conn, starting_cash=starting, fill_cfg=copy_cfg,
                              market_factory=public_market_client)  # copy lane gets its own HTTP client
        print(f"[SHADOW] Paper book at ${client.cash} in {args.database}; live market data only, no real orders.", flush=True)
    else:
        import credentials
        client=credentials.authenticated_client()
    selection_cfg = selection_config(copy_cfg, args.shadow)
    if copy_active and copy_tracker:
        print(f"[CopyTrade] mode={copy_mode} | whales from shared cache or background refresh (fallback seeds: {len(seed_whales)})", flush=True)
        print(f"[CopyTrade] sizing size_mode={copy_cfg.get('size_mode', 'fixed')} allow_adds={copy_cfg.get('allow_adds', False)} "
              f"min_order_mode={copy_cfg.get('min_order_mode', 'skip')} size_cap_frac={copy_cfg.get('size_cap_frac', 0.10)} market_cap_frac={copy_cfg.get('market_cap_frac')} "
              f"min_shares={copy_cfg.get('min_shares', 5)} min_copy_usd={copy_cfg.get('min_copy_usd', 1)}", flush=True)
        copy_tracker.refresh_whales(seed_whales, selection_cfg)
        detector = str(copy_cfg.get('detector', 'block_poll')).lower()
        if detector == 'block_poll':
            copy_tracker.start_detector(copy_cfg)
        stream = str(copy_cfg.get('stream', 'rtds')).lower()
        if stream == 'rtds':
            copy_tracker.start_stream(copy_cfg)
        print(f"[CopyTrade] stream={stream}, detector={detector} (Data API fallback every {copy_cfg.get('data_api_poll_seconds', 30)}s), "
              f"copy lane every {copy_cfg.get('fast_loop_seconds', 1.5)}s", flush=True)
        copy_runner = CopyRunner(args.database, client, copy_tracker, copy_cfg)
        if not args.once:
            copy_runner.start()  # own thread + own SQLite connection
    while True:
        now=datetime.now(timezone.utc)
        started, marks = time.monotonic(), []
        # Process inbound operator commands (pause, resume, forceClose)
        try:
            from ops.commands import process_operator_commands
            process_operator_commands(args.database, connection=conn)
        except Exception:
            pass
        # Copy signals run in their own fast lane (copytrade.runner); here only the whale set and health.
        if copy_active and copy_tracker:
            try:
                copy_tracker.refresh_whales(seed_whales, selection_cfg)
                state = 'healthy' if copy_tracker.detector_healthy else 'waiting for blocks'
                if getattr(copy_tracker, '_last_logged_state', None) != state:
                    print(f"[CopyTrade] detector {state}: {copy_tracker.detector_status()}", flush=True)
                    copy_tracker._last_logged_state = state
                if args.once:
                    copy_runner.step(conn, now)
            except Exception as e:
                print(f"[CopyTrade] Signal processing error: {e}", flush=True)
        marks.append(('commands+whales', time.monotonic()))
        # Recovery never depends on discovery being available. Its exits are logged like the rest.
        tag = '[SHADOW] ' if args.shadow else ''
        print_attempts(engine.tick(conn,client,scorer_fn,[],amount_per_buy,weekly_loss_limit,now), tag)
        marks.append(('recovery', time.monotonic()))
        try:
            markets=discovery.discover(client,now=now,holding_tokens=[h['token_id'] for h in queries.holdings(conn)])
        except Exception as e:
            markets=[]
            print(f'Market discovery unavailable ({type(e).__name__}: {str(e)[:120]}); pending attempts remain under observation.')
        marks.append(('discovery', time.monotonic()))
        attempts=engine.tick(conn,client,scorer_fn,markets,amount_per_buy,weekly_loss_limit,now)
        marks.append(('screen+trade', time.monotonic()))
        print(f"{tag}[{datetime.now(timezone.utc).strftime('%H:%M:%S')}] Screened {len(markets)} markets ({sum(len(m.get('outcomes', [])) for m in markets)} candidates) | Total pool in DB: {conn.execute('SELECT count(*) FROM candidates').fetchone()[0]}", flush=True)
        port = None
        if args.shadow:
            try:
                port = client.get_portfolio_value()
                print(f"[SHADOW] equity=${port.value} cash=${port.cash} holdings=${port.holdings_value}", flush=True)
            except Exception:
                print(f"[SHADOW] cash=${client.cash}", flush=True)
            marks.append(('equity', time.monotonic()))
        print_attempts(attempts, tag)
        # Update ops snapshot for CloudKit relay
        try:
            from ops.snapshot import build_snapshot_v2, save_snapshot_v2
            snap = build_snapshot_v2(args.database, client=client, now=now, portfolio=port)
            save_snapshot_v2(args.database, snap)
        except Exception:
            pass
        marks.append(('snapshot', time.monotonic()))
        report = slow_tick_report(started, marks, slow_tick)
        if report:
            print(report, flush=True)
        if args.once:
            break
        time.sleep(5)
    return 0

if __name__=='__main__':
    raise SystemExit(main())
