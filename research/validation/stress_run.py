"""Run the overnight stress scenarios on the cached chain (stress_cache.py) and append one row per scenario to
WI/validation/stress_results.csv as each finishes (nothing lost if interrupted). Analysis only.

  python research/validation/stress_run.py [group ...]   groups: base delay fills cash placebo combo conc
"""
import json, os, pickle, sys, time
import pandas as pd
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import stress_sim as SS  # noqa: E402
from stress_cache import CACHE  # noqa: E402
from ext_kpis import WI, DAY  # noqa: E402

OUT = WI + '/validation'
os.makedirs(OUT, exist_ok=True)
# v1 (first pass, kept for the record): REAL had slip 1 tick + 1 d redeem + event two-sided; PESS slip 2, 3 d.
REAL_V1 = dict(usd_mode='first', fee='table', taker_only=True, slip_ticks=1, liq_frac=0.5, version='d2_gtd',
               end_delay=DAY, skip_two_sided=True, gtd_reserve=True)
# v2: evidence-based. 2 s (live median ~1.8 s), point-in-time wallet USD, Nov-2026 fee table when we cross,
# fill at our limit (every live mirror fill so far did), half the trade-through volume, the bot's skip_two_sided
# in its narrow reading (same market), +6 h to get cash back, GTD cash held 45 s.
REAL = dict(usd_mode='first', fee='table', taker_only=True, at_limit=True, liq_frac=0.5, version='d2_gtd',
            end_delay=6 * 3600, skip_two_sided='cond', gtd_reserve=True)
# v3 central case: as REAL but an ask-side fill pays the print (we cross at the ask), a bid-side fill pays our
# limit (backtest rule). at_limit moves to the pessimistic side: live mirror fills so far were all bid-side at the
# limit on 0.1-1 cent markets, which does not tell us what a crossing fill would pay.
CENTRAL = dict(REAL, at_limit=False)
PESS = dict(usd_mode='first', fee='table', taker_only=False, at_limit=True, slip_ticks=1, liq_frac=0.25,
            version='d5_gtd', end_delay=DAY, skip_two_sided=True, gtd_reserve=True)
# live latency (advisor.sqlite mirror candidates, trade->submit): p50 3.1 s, p75 10 s, p90 52 s (n=64)
LIVE_MIX = [(0.5, 'd2_gtd'), (0.25, 'd5_gtd'), (0.15, 'd10_gtd'), (0.10, 'd30_gtd')]
OPT = dict(usd_mode='first', fee='table', taker_only=True, version='d2_gtd', skip_two_sided='cond')
WATERFALL = [('usd_mode', 'first'), ('version', 'd2_gtd'), ('fee', 'table'), ('at_limit', True),
             ('skip_two_sided', 'cond'), ('liq_frac', 0.5), ('end_delay', 6 * 3600), ('gtd_reserve', True)]


def scenarios(groups):
    S = []
    if 'base' in groups:
        S += [('baseline', {})]
    if 'delay' in groups:
        S += [(f'delay_{v}', dict(version=v)) for v in ('d2_gtd', 'd5_gtd', 'd10_gtd', 'd30_gtd', 'd2', 'd5')]
    if 'fills' in groups:
        S += [('usd_first_fill', dict(usd_mode='first')), ('fee_table_taker', dict(fee='table')),
              ('fee_table_all', dict(fee='table', taker_only=False)), ('fee_flat05_all', dict(fee='flat05', taker_only=False)),
              ('slip_1tick', dict(slip_ticks=1)), ('slip_2tick', dict(slip_ticks=2)),
              ('liq_50pct', dict(liq_frac=0.5)), ('liq_25pct', dict(liq_frac=0.25)), ('liq_10pct', dict(liq_frac=0.10))]
    if 'cash' in groups:
        S += [('redeem_1d', dict(end_delay=DAY)), ('redeem_3d', dict(end_delay=3 * DAY)),
              ('no_compound', dict(compound=False)), ('nav_x0.5', dict(nav_mult=0.5)), ('nav_x2', dict(nav_mult=2.0)),
              ('skip_two_sided', dict(skip_two_sided=True)), ('gtd_reserve_45s', dict(gtd_reserve=True)),
              ('cap_5pct', dict(cap_frac=0.05))]
    if 'placebo' in groups:
        S += [(f'placebo_fair_s{s}', dict(outcome='fair', seed=s)) for s in (1, 2, 3)]
        S += [('placebo_invert', dict(outcome='invert'))]
    if 'combo' in groups:
        S += [('REALISTA_v1', REAL_V1), ('REALISTA', REAL), ('REALISTA_no_compound', dict(REAL, compound=False)),
              ('PESIMISTA', PESS), ('OPTIMISTA_honesto', OPT), ('at_limit', dict(at_limit=True)),
              ('skip_two_sided_cond', dict(skip_two_sided='cond')), ('redeem_6h', dict(end_delay=6 * 3600)),
              ('latency_live_mix', dict(version_mix=LIVE_MIX)), ('REALISTA_latencia_live', dict(REAL, version_mix=LIVE_MIX)),
              ('OPTIMISTA_latencia_live', dict(OPT, version_mix=LIVE_MIX))]
    if 'central' in groups:
        S += [('CENTRAL', CENTRAL), ('CENTRAL_latencia_live', dict(CENTRAL, version_mix=LIVE_MIX)),
              ('CENTRAL_no_compound', dict(CENTRAL, compound=False))]
        import random
        for s in range(1, 21):
            rnd = random.Random(s)
            drop = {i for i in range(60000) if rnd.random() < 0.05}
            S += [(f'noise_CENTRAL_s{s}', dict(CENTRAL, keep=lambda r, e, d=drop: (hash((int(r[0]), r[1], str(r[2]))) % 60000) not in d))]
            S += [(f'noise_CENTRAL_live_s{s}', dict(CENTRAL, version_mix=LIVE_MIX, seed=s))]
    if 'navlive' in groups:
        # nav_compare.py: live NAV source (Data API value + USDC) is ~1/100 of the backtest implied NAV (median of 13)
        for m in (0.01, 0.03, 0.1):
            S += [(f'navlive_x{m}', dict(nav_mult=m)), (f'navlive_x{m}_CENTRAL', dict(CENTRAL, nav_mult=m)),
                  (f'navlive_x{m}_CENTRAL_latlive', dict(CENTRAL, nav_mult=m, version_mix=LIVE_MIX))]
    if 'navlive_noise' in groups:
        import random
        for s in range(1, 21):
            rnd = random.Random(s)
            drop = {i for i in range(60000) if rnd.random() < 0.05}
            S += [(f'noise_navlive_CENTRAL_s{s}', dict(CENTRAL, nav_mult=0.01, keep=lambda r, e, d=drop: (hash((int(r[0]), r[1], str(r[2]))) % 60000) not in d))]
    if 'waterfall' in groups:
        kw = {}
        for i, (k, v) in enumerate(WATERFALL):
            kw = dict(kw, **{k: v})
            S += [(f'wf{i + 1}_{k}', dict(kw))]
    if 'conc' in groups:
        S += [(n, dict(keep=f)) for n, f in CONC]
    if 'noise' in groups:
        # path dependence: the same book with a random 5% of signals missing (seeded), 20 draws each
        import random
        for base_name, base in (('baseline', {}), ('REALISTA', REAL)):
            for s in range(1, 21):
                rnd = random.Random(s)
                drop = {i for i in range(60000) if rnd.random() < 0.05}
                S += [(f'noise_{base_name}_s{s}', dict(base, keep=lambda r, e, d=drop: (hash((int(r[0]), r[1], str(r[2]))) % 60000) not in d))]
    return S


EDGE = [('edge_base', {}), ('edge_d2', dict(version='d2_gtd')), ('edge_d5', dict(version='d5_gtd')),
        ('edge_d10', dict(version='d10_gtd')), ('edge_d30', dict(version='d30_gtd')),
        ('edge_fee_table', dict(fee='table')), ('edge_fee_table_all', dict(fee='table', taker_only=False)),
        ('edge_slip1', dict(slip_ticks=1)), ('edge_slip2', dict(slip_ticks=2)), ('edge_liq25', dict(liq_frac=0.25)),
        ('edge_two_sided_event', dict(skip_two_sided=True)), ('edge_two_sided_cond', dict(skip_two_sided='cond')),
        ('edge_placebo_fair', dict(outcome='fair', seed=1)), ('edge_placebo_invert', dict(outcome='invert')),
        ('edge_REAL', dict(version='d2_gtd', fee='table', skip_two_sided='cond', liq_frac=0.5)),
        ('edge_REAL_slip1', dict(version='d2_gtd', fee='table', skip_two_sided='cond', liq_frac=0.5, slip_ticks=1)),
        ('edge_live_mix', dict(version_mix=LIVE_MIX)), ('edge_at_limit', dict(at_limit=True)),
        ('edge_usd_first', dict(usd_mode='first')),
        ('edge_REAL_v2', dict(version='d2_gtd', fee='table', skip_two_sided='cond', liq_frac=0.5, at_limit=True)),
        ('edge_REAL_v2_livemix', dict(version_mix=LIVE_MIX, fee='table', skip_two_sided='cond', liq_frac=0.5, at_limit=True)),
        ('edge_CENTRAL', dict(version='d2_gtd', fee='table', skip_two_sided='cond', liq_frac=0.5)),
        ('edge_CENTRAL_livemix', dict(version_mix=LIVE_MIX, fee='table', skip_two_sided='cond', liq_frac=0.5)),
        ('edge_PESS', dict(version='d5_gtd', fee='flat05', taker_only=False, skip_two_sided=True, liq_frac=0.25, slip_ticks=2))]


def edge(chain, nav, extra, cc, start_ts, ctx):
    """Per-dollar edge with no cash limit: $5 (or the venue min) on every copy that the fill model fills."""
    path = OUT + '/edge_results.csv'
    for name, kw in EDGE:
        out, st = SS.sim(chain, nav, extra, cc, 1e9, fixed_usd=5.0, **kw)
        r = [x for x in out if x['resolved']]
        pnl = sum(x['pnl'] for x in r); cost = sum(x['cost'] for x in r)
        hold = sorted(x['end'] - x['ts'] for x in r)
        row = dict(scenario=name, copies=len(out), resolved=len(r), pnl_per_5usd_book=round(pnl, 2), roi_cost=round(pnl / cost, 4) if cost else None,
                   hit=round(sum(x['pnl'] > 0 for x in r) / len(r), 4) if r else None,
                   fees=round(st['fees'], 2), hold_med_h=round(hold[len(hold) // 2] / 3600, 1) if hold else None,
                   hold_p90_h=round(hold[int(len(hold) * .9)] / 3600, 1) if hold else None,
                   fallback_1d=sum(abs(x['end'] - x['ts'] - DAY) < 1 for x in r), knobs=json.dumps(kw))
        pd.DataFrame([row]).to_csv(path, mode='a', header=not os.path.exists(path), index=False)
        if name in ('edge_base', 'edge_REAL'):
            pd.DataFrame(out).to_csv(OUT + f'/fills_{name}.csv', index=False)
        print(row, flush=True)


CONC = []


def build_conc():
    """Drop the best wallets / markets / trades of the baseline $500 book (post-hoc: a deliberately harsh test)."""
    F = pd.read_csv(OUT + '/fills_baseline_500.csv')
    R = F[F.resolved == True]  # noqa: E712
    w = R.groupby('wallet').pnl.sum().sort_values(ascending=False).index.tolist()
    m = R.groupby('cond').pnl.sum().sort_values(ascending=False).index.tolist()
    top = R.sort_values('pnl', ascending=False)
    t10 = set(zip(top.ts.head(10).astype(int), top.wallet.head(10), top.token.head(10).astype(str)))
    t50 = set(zip(top.ts.head(50).astype(int), top.wallet.head(50), top.token.head(50).astype(str)))
    CONC[:] = [('drop_top1_wallet', lambda r, e, s={w[0]}: r[1] not in s),
               ('drop_top3_wallets', lambda r, e, s=set(w[:3]): r[1] not in s),
               ('drop_top10_markets', lambda r, e, s=set(m[:10]): e.get('cond') not in s),
               ('drop_top10_trades', lambda r, e, s=t10: (int(r[0]), r[1], str(r[2])) not in s),
               ('drop_top50_trades', lambda r, e, s=t50: (int(r[0]), r[1], str(r[2])) not in s),
               ('drop_price_le_0.05', lambda r, e: r[3] > 0.05)]


def main(groups):
    t0 = time.time()
    if 'conc' in groups:
        build_conc()
    C = pickle.load(open(CACHE, 'rb'))
    ctx, nav, extra = C['ctx'], C['nav'], C['extra']
    chain, cc = ctx['chain'], ctx['cc']
    start_ts = next((a for c, a, b in ctx['bounds'] if ctx['picks'][c]), ctx['T'][0])
    print('loaded', len(chain), round(time.time() - t0), 's', flush=True)
    if 'edge' in groups:
        edge(chain, nav, extra, cc, start_ts, ctx)
    path = OUT + '/stress_results.csv'
    for name, kw in scenarios(groups):
        for bank in (100.0, 500.0):
            t1 = time.time()
            out, st = SS.sim(chain, nav, extra, cc, bank, **kw)
            s, daily = SS.stats(out, st, bank, start_ts, ctx['chain_end'], ctx['data_end'])
            row = dict(scenario=name, bankroll=bank, **{k: (round(v, 4) if isinstance(v, float) else v) for k, v in s.items()},
                       knobs=json.dumps({k: v for k, v in kw.items()}, default=lambda o: 'fn'))
            pd.DataFrame([row]).to_csv(path, mode='a', header=not os.path.exists(path), index=False)
            daily.to_csv(OUT + f'/daily_{name}_{int(bank)}.csv', index=False)
            if name in ('navlive_x0.01', 'navlive_x0.01_CENTRAL', 'baseline', 'CENTRAL', 'CENTRAL_latencia_live', 'REALISTA', 'PESIMISTA', 'OPTIMISTA_honesto', 'usd_first_fill', 'REALISTA_no_compound'):
                pd.DataFrame(out).to_csv(OUT + f'/fills_{name}_{int(bank)}.csv', index=False)
            print(name, int(bank), 'pnl', round(s['pnl'], 1), 'ret', round(s['ret'], 3), 'dd', round(s['max_dd_pct'], 3),
                  'copies', s['copies'], 'roi_cost', round(s['roi_cost'] or 0, 4), round(time.time() - t1), 's', flush=True)


if __name__ == '__main__':
    main(sys.argv[1:] or ['base', 'fills', 'delay', 'cash', 'placebo', 'combo', 'waterfall', 'conc'])
