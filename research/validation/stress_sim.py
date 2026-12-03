"""Stress simulator for the prop / every-entry / round-up copy book (analysis only; never trades).

Same book as delay_backtest.simulate(size_mode='prop', stack=True, min_mode='roundup'); the fill model is the
backtest's own (delay_backtest.fill / mirror_limit / tick_of are imported, not copied). With no stress knob set it
must reproduce the backtest's headline (checked by stress_run.py 'baseline'). Knobs (all default off):
  slip_ticks   pay k extra ticks on every fill
  fee          'none' | 'table' (Nov-2026 taker fee table per market) | 'flat05' (0.05 on every market)
  taker_only   fee only when the first print in our window is an ask at/below our limit (we cross); else all fills
  liq_frac     we may take only this share of the shares that trade through our limit in the TTL window
  usd_mode     'entry' (backtest: whole 24h-chained entry USD, includes later buys = look-ahead) | 'first' (first second)
  end_delay    seconds added to every cash return (redeem / resolution lag)
  compound     False: size on the starting bankroll and never deploy more than it (profits swept out)
  nav_mult     scale the whale NAV (stale / different NAV source)
  skip_two_sided  True/'event': skip if the wallet bought another outcome of the same market or event (7 d);
               'cond': only another outcome of the same market (narrow reading of the bot rule)
  at_limit     a filled GTD pays its limit (wallet price rounded up + 1 tick), as every live mirror fill so far
  version_mix  [(prob, version), ...]: per-signal latency drawn from a mix (e.g. the live latency histogram)
  fixed_usd    edge mode: every fillable copy is fixed_usd (or the venue min), no cash limit, so the per-dollar
               return does not depend on which trades the cash happened to allow
  gtd_reserve  an order that does not fill still locks its cash for the TTL (45 s)
  outcome      'real' | 'fair' (res ~ Bernoulli(p0), placebo) | 'invert' (buy the other side at 1-p0+tick, res=1-res)
  keep         predicate(row, extra) -> bool to drop signals (concentration tests)
"""
import heapq, math, os, random, sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'wallet_indices'))
sys.path.insert(0, os.path.join(HERE, '..', '..'))
import delay_backtest as DB  # noqa: E402


def _first_is_ask(p0, ts, pts, cc, version):
    """True when the first print that fills our GTD in the backtest's fill() is an ask at/below the limit (taker)."""
    delay, kind = DB.parse_version(version)
    if kind == 'mkt':
        return True
    lim = DB.mirror_limit(p0, DB.gtd_ticks(version, cc))
    t0 = ts + delay
    for x in pts:
        if t0 <= x[0] <= t0 + cc['mirror_order_ttl_seconds']:
            if x[1] == 'a' and x[2] <= lim:
                return True
            if x[1] == 'b' and x[2] < lim:
                return False
    return True


def sim(chain, nav_table, extra, cc, sleeve, version='d1_gtd', slip_ticks=0, fee='none', taker_only=True,
        liq_frac=1.0, usd_mode='entry', end_delay=0.0, compound=True, nav_mult=1.0, skip_two_sided=False,
        gtd_reserve=False, outcome='real', keep=None, seed=0, cap_frac=None, min_mode='roundup', fixed_usd=None, at_limit=False, version_mix=None):
    rng = random.Random(seed)
    cap_frac = float(cc.get('size_cap_frac', 0.10)) if cap_frac is None else cap_frac
    min_sh = float(cc.get('min_shares', 5)); min_usd = float(cc.get('min_copy_usd', 1.0))
    maxp = float(cc['max_copy_price']); ttl = float(cc['mirror_order_ttl_seconds'])
    cash, open_, open_cost, out, reserved = float(sleeve), [], 0.0, [], []
    st = dict(signals=0, skipped_two_sided=0, price_cap=0, unfilled=0, no_cash=0, rounded_up=0, book_clip=0,
              dropped=0, fees=0.0, min_cash=float(sleeve), neg_cash=0)
    delay, kind = DB.parse_version(version)
    gtd = kind.startswith('gtd')
    for row in chain:
        ts, wallet, token, p0, res, end, pts = row[:7]
        ex = extra.get((int(ts), wallet, token), {})
        buy_usd = ex.get('usd_first', 0.0) if usd_mode == 'first' else (float(row[7]) if len(row) > 7 and row[7] == row[7] else 0.0)
        # settle cash returns up to ts
        while open_ and open_[0][0] <= ts:
            e, _i, back, cost = heapq.heappop(open_)
            cash += back; open_cost -= cost
        reserved = [r for r in reserved if r[0] > ts]
        st['signals'] += 1
        if keep is not None and not keep(row, ex):
            st['dropped'] += 1; continue
        if skip_two_sided and ex.get('two_sided_cond' if skip_two_sided == 'cond' else 'two_sided'):
            st['skipped_two_sided'] += 1; continue
        if version_mix:
            u, acc = rng.random(), 0.0
            for pr, v in version_mix:
                acc += pr
                if u <= acc:
                    break
            version = v
            delay, kind = DB.parse_version(version)
            gtd = kind.startswith('gtd')
        resolved = res == res
        if outcome == 'fair' and resolved:
            res = 1.0 if rng.random() < p0 else 0.0
        if outcome == 'invert':
            # buy the complement right at the wallet's (complement) price + 1 tick, no book check; lose the edge
            p_c = 1.0 - p0
            price = p_c + DB.tick_of(p_c)
            if price >= maxp or price <= 0:
                st['price_cap'] += 1; continue
            avail, taker = None, True
            res = (1.0 - res) if resolved else res
        else:
            bound = DB.mirror_limit(p0, DB.gtd_ticks(version, cc)) if gtd else p0
            if kind != 'mkt' and bound >= maxp:
                st['price_cap'] += 1; continue
            price, why, avail = DB.fill(version, p0, ts, pts, cc)
            if price is None:
                st['unfilled'] += 1
                if gtd_reserve:
                    # it would have locked about the same spend for the TTL
                    reserved.append((ts + delay + ttl, max(min_usd, min_sh * bound, 0.0)))
                continue
            taker = _first_is_ask(p0, ts, pts, cc, version) if taker_only else True
            if at_limit and gtd:
                price = bound
            if slip_ticks:
                price = price + slip_ticks * DB.tick_of(price)
            if price >= maxp:
                st['price_cap'] += 1; continue
            if avail is not None:
                avail = avail * liq_frac
        free = cash - sum(r[1] for r in reserved)
        equity = cash + open_cost
        if not compound:
            free = min(free, max(0.0, sleeve - open_cost))
            equity = float(sleeve)
        info = (nav_table or {}).get((wallet, int(ts))) or {}
        nav = float(info.get('nav') or 0.0) * nav_mult
        frac = buy_usd / nav if (nav > 1e-9 and buy_usd > 0) else 1.0
        want = min(frac * equity, cap_frac * equity)
        spend = min(want, free)
        need = max(min_usd, min_sh * price)
        if fixed_usd:
            spend, free = max(float(fixed_usd), need), float('inf')
        elif spend < need - 1e-9:
            if min_mode == 'roundup' and free >= need - 1e-9:
                spend = need; st['rounded_up'] += 1
            else:
                st['no_cash'] += 1; continue
        sh = spend / price
        if avail is not None and sh > avail:
            st['book_clip'] += 1
            sh = avail
            if sh < min_sh - 1e-12 or sh * price < min_usd - 1e-9:
                st['unfilled'] += 1; continue
        rate = 0.0
        if fee != 'none' and taker:
            rate = 0.05 if fee == 'flat05' else float(ex.get('fee_rate', 0.05))
        f = sh * rate * price * (1 - price)
        cost = sh * price + f
        if cost > free + 1e-9:
            sh = free / (price + rate * price * (1 - price)); cost = free
            if sh < min_sh - 1e-12 or sh * price < min_usd - 1e-9:
                st['no_cash'] += 1; continue
            f = sh * rate * price * (1 - price)
        cash -= cost; open_cost += cost; st['fees'] += f
        st['min_cash'] = min(st['min_cash'], cash)
        if cash < -1e-6:
            st['neg_cash'] += 1
        end_f = (float(end) + end_delay) if resolved else float('inf')
        back = sh * res if resolved else 0.0
        heapq.heappush(open_, (end_f, len(out), back, cost))
        out.append(dict(ts=ts, wallet=wallet, token=token, cond=ex.get('cond'), cat=ex.get('cat'), p0=p0, price=price,
                        sh=sh, cost=cost, fee=f, resolved=resolved, end=end_f,
                        pnl=(back - cost) if resolved else None))
    st['open_cost_end'] = open_cost
    st['cash_end'] = cash
    return out, st


def stats(out, st, sleeve, start_ts, chain_end, data_end):
    """Headline numbers; drawdown from the backtest's own daily_series/daily_stats (realized, no MTM)."""
    r = [x for x in out if x['resolved']]
    pnl = sum(x['pnl'] for x in r); cost = sum(x['cost'] for x in r)
    daily = DB.daily_series(out, sleeve, start_ts, chain_end, as_of=data_end)
    ds = DB.daily_stats(daily)
    return dict(pnl=pnl, ret=pnl / sleeve, roi_cost=pnl / cost if cost else None, copies=len(out),
                hit=sum(x['pnl'] > 0 for x in r) / len(r) if r else None, max_dd_pct=ds['max_drawdown_pct'],
                max_dd=ds['max_drawdown'], fees=st['fees'], unresolved=len(out) - len(r),
                unresolved_cost=sum(x['cost'] for x in out if not x['resolved']), no_cash=st['no_cash'],
                min_cash=st['min_cash'], neg_cash=st['neg_cash']), daily
