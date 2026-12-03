"""Composite profitability index R (copytrade.r_index) and the r_index selection mode."""
import sqlite3
import time
from datetime import datetime, timezone

import pandas as pd

from copytrade import r_index
from copytrade.models import WhaleTarget
from tests.test_copy_trading import _stats, _hist

DAY = 86400.0
T = 2_000_000_000.0


def _pos(wallet, pnls, closed_before=1, entered_days_ago=10, avg_price=0.5, size=10):
    return [dict(wallet=wallet, condition_id=f"{wallet}{i}", event_id=None, first_entry_at=T - entered_days_ago * DAY - i,
                 last_event_at=T - closed_before * DAY, status="CLOSED", total_pnl=p, avg_price=avg_price, total_size=size)
            for i, p in enumerate(pnls)]


def test_r_scores_rank_pnl_roi_mean_return_and_low_concentration():
    rows = (_pos("steady", [1.0] * 40) + _pos("lucky", [100.0] + [-1.0] * 39) + _pos("loser", [-1.0] * 40)
            + _pos("few", [5.0] * 10))                                        # < min_bets: not ranked
    K = r_index.r_scores(pd.DataFrame(rows), T, 90, 30)
    assert set(K.index) == {"steady", "lucky", "loser"}
    assert K.loc["steady", "top3"] < 1 and abs(K.loc["lucky", "top3"] - 1.0) < 1e-9     # all gains in one bet
    assert K.R.idxmax() == "steady" or K.R.idxmax() == "lucky"
    assert K.loc["loser", "R"] == K.R.min() and 0 <= K.R.min() <= K.R.max() <= 1
    # mean of the four percentile ranks: loser is last on pnl, roi, mean return; its top-3 share (no gains = 1.0) ties lucky's
    assert K.loc["loser", "R"] < K.loc["steady", "R"]


def test_r_scores_use_only_what_was_known_at_t():
    rows = (_pos("a", [1.0] * 40) + _pos("late", [1.0] * 40, closed_before=-5)       # closes after t: unknown then
            + _pos("old", [1.0] * 40, entered_days_ago=120)                        # entered before the window
            + [dict(r, status="OPEN") for r in _pos("open", [1.0] * 40)])
    K = r_index.r_scores(pd.DataFrame(rows), T, 90, 30)
    assert list(K.index) == ["a"]


def _open_resolved(wallet, pnls, price=0.0, end_date="2033-05-01", entered_days_ago=20, last_days_ago=15,
                   avg_price=0.5, size=10):
    """OPEN rows of resolved markets nobody sold/redeemed: price ~0 (loser) or ~1 (winner), P&L at that payout."""
    return [dict(wallet=wallet, condition_id=f"{wallet}o{i}", event_id=None, first_entry_at=T - entered_days_ago * DAY - i,
                 last_event_at=T - last_days_ago * DAY, status="OPEN", total_pnl=p, avg_price=avg_price, total_size=size,
                 current_price=price, end_date=end_date) for i, p in enumerate(pnls)]


def test_r_scores_count_unredeemed_resolved_losers_regression():
    """The bug: only CLOSED rows counted, so a wallet that sells its winners and holds its losers to zero
    (they stay OPEN at price 0, never redeemed) looked like a big winner. Real P&L here is -100k."""
    big_winner_hides_losers = (_pos("hider", [5_000.0] * 40, avg_price=0.5, size=10_000)
                               + _open_resolved("hider", [-6_000.0] * 50, avg_price=0.6, size=10_000))
    honest = _pos("honest", [100.0] * 40)
    rows = big_winner_hides_losers + honest + _pos("meh", [10.0] * 20 + [-9.0] * 20)
    K = r_index.r_scores(pd.DataFrame(rows), T, 90, 30, now_ts=T)
    assert K.loc["hider", "n_bets"] == 90
    assert K.loc["hider", "pnl"] == 40 * 5_000 - 50 * 6_000 < 0
    assert K.loc["hider", "R"] < K.loc["honest", "R"]
    assert K.loc["hider", "pnl"] == K.pnl.min()
    # unredeemed winners (price ~1) count too, at their payout
    W = r_index.r_scores(pd.DataFrame(_open_resolved("w", [5.0] * 35, price=0.999)), T, 90, 30, now_ts=T)
    assert W.loc["w", "n_bets"] == 35 and W.loc["w", "pnl"] == 175.0


def test_r_scores_resolved_open_rows_are_point_in_time_and_unresolved_ones_never_count():
    end_after_t = datetime.fromtimestamp(T + 3 * DAY, timezone.utc).strftime("%Y-%m-%d")
    end_before_t = datetime.fromtimestamp(T - 10 * DAY, timezone.utc).strftime("%Y-%m-%d")
    base = _pos("a", [1.0] * 30)
    rows = (base + _open_resolved("a", [-5.0] * 10, end_date=end_after_t)        # resolved only after t: unknown at t
            + _open_resolved("a", [-5.0] * 10, price=0.3, end_date=end_before_t)  # unresolved (price in between): never
            + _open_resolved("a", [-5.0] * 4, end_date=end_before_t))             # resolved before t: counts
    now = T + 30 * DAY                                                            # prices read later (backtest)
    K = r_index.r_scores(pd.DataFrame(rows), T, 90, 30, now_ts=now)
    assert K.loc["a", "n_bets"] == 34 and K.loc["a", "pnl"] == 30.0 - 20.0
    # live (prices read at t): a row priced 0 now is settled now, whatever its end date says
    K = r_index.r_scores(pd.DataFrame(rows), T, 90, 30, now_ts=T)
    assert K.loc["a", "n_bets"] == 44 and K.loc["a", "pnl"] == 30.0 - 70.0


def test_compute_counts_unredeemed_losers_from_history_store(tmp_path):
    db = tmp_path / "hist.sqlite"
    conn = sqlite3.connect(db)
    conn.executescript("create table wallets (wallet text primary key);"
                       "create table positions (wallet, condition_id, event_id, first_entry_at, last_event_at, status,"
                       " total_pnl, avg_price, total_size, current_price, end_date);")
    rows = {"0xaa": _pos("0xaa", [1.0] * 40), "0xbb": _pos("0xbb", [3.0] * 40) + _open_resolved("0xbb", [-5.0] * 40)}
    for w, rs in rows.items():
        conn.execute("insert into wallets values (?)", (w,))
        conn.executemany("insert into positions values (:wallet,:condition_id,:event_id,:first_entry_at,:last_event_at,"
                         ":status,:total_pnl,:avg_price,:total_size,:current_price,:end_date)",
                         [{"current_price": 0.5, "end_date": "", **r} for r in rs])
    conn.commit(); conn.close()
    out = r_index.compute(str(db), T, {"r_min_bets": 30})
    assert out["0xbb"]["n_bets"] == 80 and out["0xbb"]["pnl"] == 120.0 - 200.0
    assert out["0xaa"]["R"] > out["0xbb"]["R"]


def test_compute_reads_history_store_read_only(tmp_path):
    db = tmp_path / "hist.sqlite"
    conn = sqlite3.connect(db)
    conn.executescript("create table wallets (wallet text primary key);"
                       "create table positions (wallet, condition_id, event_id, first_entry_at, last_event_at, status,"
                       " total_pnl, avg_price, total_size, current_price, end_date);")
    for w, pnls in {"0xaa": [1.0] * 40, "0xbb": [-1.0] * 40}.items():
        conn.execute("insert into wallets values (?)", (w,))
        conn.executemany("insert into positions values (:wallet,:condition_id,:event_id,:first_entry_at,:last_event_at,:status,"
                         ":total_pnl,:avg_price,:total_size,0.5,'')", _pos(w, pnls))
    conn.commit(); conn.close()
    out = r_index.compute(str(db), T, {"r_min_bets": 30})
    assert set(out) == {"0xaa", "0xbb"} and out["0xaa"]["R"] > out["0xbb"]["R"] and out["0xaa"]["n_bets"] == 40


def test_select_copy_targets_r_index_mode_ranks_eligible_by_index():
    from copytrade.tracker import select_copy_targets, describe_targets

    names = ["LowRoi", "Star", "Negative", "Hedger", "Dormant", "Unknown"]
    addr = {n: f"0x{i + 1:040x}" for i, n in enumerate(names)}
    stats = {addr["LowRoi"]: _stats(roi=0.01, net_pnl=-10.0), addr["Star"]: _stats(), addr["Negative"]: _stats(),
             addr["Hedger"]: _stats(), addr["Dormant"]: _stats(entries_7d=0), addr["Unknown"]: _stats()}
    hist = {a: _hist() for a in addr.values()}
    hist[addr["Hedger"]] = _hist(two_sided_ratio=0.9)
    index = {addr["LowRoi"]: dict(R=0.5), addr["Star"]: dict(R=0.9), addr["Negative"]: dict(R=0.1),
             addr["Hedger"]: dict(R=0.99), addr["Unknown"]: dict(R=None)}
    asked = []

    def fake_http(url):
        return {"data": [{"user_id": addr[n], "pnl": 1, "user_name": n} for n in names]}

    def fake_index(addresses):
        asked.extend(addresses)
        return {a: index.get(a, {}) for a in addresses}

    report = {}
    picked = select_copy_targets(config={"selection_mode": "r_index", "r_top_n": 2, "history_months": 15},
                                 http_json=fake_http, stats_fn=lambda a, max_pages=None: stats[a], report=report,
                                 history_fn=lambda ads: {a.lower(): hist[a] for a in ads}, maker_fn=lambda ads: {},
                                 index_fn=fake_index)
    # roi/net_pnl rules are replaced by R; activity/style rules still exclude Dormant and Hedger.
    assert [w.name for w in picked] == ["Star", "LowRoi"]
    assert all(w.source == "r_index" for w in picked)
    assert sorted(asked) == sorted(addr[n] for n in ["LowRoi", "Star", "Negative", "Unknown"])
    assert report["selection_mode"] == "r_index" and report["index"][0]["R"] == 0.9
    assert all("…" in r["wallet"] and len(r["wallet"]) < 15 for r in report["index"])
    assert "R index 2" in describe_targets(picked)


def test_shadow_bootstrap_tracks_shared_selection_until_own_cache_exists(tmp_path, monkeypatch):
    from copytrade import tracker as T_

    shared = tmp_path / "whale_selection.json"
    w = WhaleTarget("0x" + "cd" * 20, "Shared", source="pnl", roi=0.1, win_rate=0.5, top3_share=0.2, high_price_share=0.0)
    T_.save_selection_cache(shared, [w], {}, time.time(), "x")
    started = []
    monkeypatch.setattr(T_.threading, "Thread", lambda target, daemon, name: type("Th", (), {
        "start": lambda self: started.append(name), "is_alive": lambda self: False})())
    tracker = T_.CopyTradeTracker(whales=[])
    cfg = {"cache_path": str(tmp_path / "whale_selection.shadow.json"), "bootstrap_cache_path": str(shared),
           "selection_mode": "r_index"}
    assert tracker.refresh_whales([], cfg) is True and started == ["copytrade-whales"]
    assert [x.name for x in tracker.whales] == ["Shared"]
    assert T_.selection_fingerprint(cfg) == T_.selection_fingerprint({**cfg, "bootstrap_cache_path": "elsewhere"})


def test_shadow_selection_overrides_never_reach_live():
    import json
    from main import selection_config
    from copytrade.tracker import selection_fingerprint
    copy_cfg = json.load(open("config/strategy.json"))["copy_trading"]
    live, shadow = selection_config(copy_cfg, False), selection_config(copy_cfg, True)
    assert live == copy_cfg["whale_selection"]
    assert live["selection_mode"] == "r_index" and live["r_top_n"] == 15 and live["refresh_hours"] == 12
    assert live["cache_path"].endswith("whale_selection.json")
    assert "bootstrap_cache_path" not in live
    assert shadow["selection_mode"] == "r_index" and shadow["r_top_n"] == 15
    assert shadow["cache_path"].endswith("whale_selection.shadow.json")
    assert shadow["min_roi"] == live["min_roi"]                      # everything else inherited
    assert live["cache_path"] != shadow["cache_path"]
    assert selection_fingerprint(live) == selection_fingerprint(shadow)  # same rules; only the cache file differs


def test_r_scores_settle_the_same_positions_as_the_30_day_rules():
    """Guard: R and tracker.stats_from_positions (the 30-day rules, history.monthly_stats) share one definition of a
    settled bet. If one of them stops counting a kind of row (as R once ignored resolved OPEN rows), this fails."""
    from copytrade.tracker import SELECTION_DEFAULTS, stats_from_positions
    rows = (_pos("w", [4.0, -2.0, 7.0] * 10, entered_days_ago=12)
            + _open_resolved("w", [-5.0] * 8, price=0.001, entered_days_ago=20, last_days_ago=18, end_date="2033-05-01")
            + _open_resolved("w", [5.0] * 3, price=0.998, entered_days_ago=20, last_days_ago=18, end_date="2033-05-01")
            + _open_resolved("w", [1.5] * 6, price=0.42))                             # unresolved: neither counts
    K = r_index.r_scores(pd.DataFrame(rows), T, 30, 1, now_ts=T)
    closed = [dict(r, realized_pnl=r["total_pnl"]) for r in rows if r["status"] == "CLOSED"]
    opened = [r for r in rows if r["status"] != "CLOSED"]
    s = stats_from_positions(closed, opened, SELECTION_DEFAULTS, T)
    assert K.loc["w", "n_bets"] == s["settled"] == 41
    assert abs(K.loc["w", "pnl"] - s["settled_pnl"]) < 1e-9 and abs(K.loc["w", "roi"] - s["roi"]) < 1e-9
