"""Copy BUY hot path: warm caches and concurrent lookups (same decisions, less waiting)."""
import sqlite3
import threading
import time
import urllib.error
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace as N

import pytest

import store
import venue
from copytrade import executor, tracker as tracker_mod
from copytrade.models import Signal, WhaleTarget
from copytrade.runner import CopyRunner
from copytrade.tracker import CopyTradeTracker
from shadow import ShadowClient

UTC = timezone.utc
WHALE = "0x" + "ab" * 20


def _market(cond, yes, no, neg=False, event="ev1"):
    return N(condition_id=cond, state=N(neg_risk=neg, closed=False), events=(N(id=event),),
             outcomes=N(yes=N(token_id=yes, price=D("0.5")), no=N(token_id=no, price=D("0.5"))))


class Venue:
    """Gamma markets + a CLOB book, counting reads."""
    def __init__(self, markets=()):
        self.markets, self.book_reads, self.market_reads = list(markets), 0, 0

    def list_markets(self, clob_token_ids=(), **kwargs):
        self.market_reads += 1
        return [m for m in self.markets if clob_token_ids[0] in (m.outcomes.yes.token_id, m.outcomes.no.token_id)]

    def get_order_book(self, token_id=None, asset_id=None, **kwargs):
        self.book_reads += 1
        return N(asset_id=token_id or asset_id, timestamp=datetime.now(UTC), tick_size=D("0.01"), min_order_size=D("5"),
                 bids=[N(price=D("0.49"), size=D("100"))], asks=[N(price=D("0.51"), size=D("100"))])


def _sig(tok="yes1", wallet=WHALE):
    now = datetime.now(UTC)
    return Signal(whale_address=wallet, whale_name="W", side="BUY", token_id=tok, price=D("0.5"), shares=D("10"),
                  tx_hash="0xt", timestamp=now - timedelta(seconds=1), source="rtds", last_price=D("0.5"), detected_at=now)


def _counting_positions(monkeypatch, open_rows=()):
    asked = []

    def positions(address, condition_id=None, event_id=None, status="OPEN", **kw):
        asked.append((condition_id, event_id, status))
        return list(open_rows) if status == "OPEN" else []
    monkeypatch.setattr(tracker_mod, "wallet_group_positions", positions)
    return asked


def test_load_attempts_uses_the_phase_index_and_falls_back_without_it(tmp_path):
    conn = store.connect(tmp_path / "a.sqlite")
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert store._ATTEMPT_PHASE_INDEX in names
    conn.execute("INSERT INTO runtime_state VALUES ('attempt:1', '{\"phase\": \"pending\", \"token_id\": \"t\"}')")
    conn.execute("INSERT INTO runtime_state VALUES ('attempt:2', '{\"phase\": \"expired\", \"token_id\": \"u\"}')")
    conn.commit()
    assert [a["token_id"] for a in store.load_attempts(conn)] == ["t"]
    plain = sqlite3.connect(tmp_path / "b.sqlite")  # not opened by store.connect: no index
    plain.execute("CREATE TABLE runtime_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    plain.execute("INSERT INTO runtime_state VALUES ('attempt:1', '{\"phase\": \"pending\", \"token_id\": \"t\"}')")
    assert [a["token_id"] for a in store.load_attempts(plain)] == ["t"]


def test_http_json_reuses_one_pool_and_keeps_http_error_semantics(monkeypatch):
    calls = []

    class Resp:
        def __init__(self, code):
            self.status_code, self.reason_phrase, self.headers = code, "x", {"Retry-After": "0"}

        def json(self):
            return {"ok": True}

    class Pool:
        def get(self, url, timeout=None):
            calls.append(url)
            return Resp(429 if "busy" in url else 200)
    monkeypatch.setattr(tracker_mod, "_http_client", lambda: Pool())
    assert tracker_mod._http_json("https://x/ok") == {"ok": True}
    with pytest.raises(urllib.error.HTTPError) as err:
        tracker_mod._http_json("https://x/busy")
    assert err.value.code == 429
    assert tracker_mod._get_ssl_context() is tracker_mod._get_ssl_context()


def test_prefetched_positions_are_used_by_the_two_sided_guard_once(monkeypatch):
    asked = _counting_positions(monkeypatch, open_rows=[{"token_id": "no1", "current_size": 3}])
    client = Venue([_market("c1", "yes1", "no1")])
    assert executor.prefetch_buy(client, WHALE, "yes1", "c1")
    assert not executor.prefetch_buy(client, WHALE, "yes1", "c1")  # one prefetch per wallet/token
    executor._PREFETCH[(WHALE, "yes1")][1].result(timeout=5)
    assert sorted(asked) == [("c1", None, "CLOSED"), ("c1", None, "OPEN")]  # market-scoped, started early
    assert "holds another outcome" in executor.two_sided_conflict(client, _sig(), None)
    assert len(asked) == 2  # served from the prefetch
    assert "holds another outcome" in executor.two_sided_conflict(client, _sig(), None)
    assert len(asked) == 4  # consumed: a later decision reads again


def test_prefetch_reads_neg_risk_events_by_event_not_by_the_early_condition(monkeypatch):
    asked = _counting_positions(monkeypatch)
    client = Venue([_market("c-a", "a-yes", "a-no", neg=True, event="elect")])
    executor.prefetch_buy(client, WHALE, "a-yes", "c-a")
    found = executor._PREFETCH[(WHALE, "a-yes")][1].result(timeout=5)
    assert found[0]["event_id"] == "elect"
    assert (None, "elect", "OPEN") in asked and (None, "elect", "CLOSED") in asked
    assert executor.two_sided_conflict(client, _sig("a-yes"), None) is None


def test_stale_prefetch_is_ignored(monkeypatch):
    asked = _counting_positions(monkeypatch)
    client = Venue([_market("c1", "yes1", "no1")])
    executor.prefetch_buy(client, WHALE, "yes1", "c1")
    started, future = executor._PREFETCH[(WHALE, "yes1")]
    future.result(timeout=5)
    executor._PREFETCH[(WHALE, "yes1")] = (started - executor.PREFETCH_TTL_SECONDS - 1, future)
    executor.two_sided_conflict(client, _sig(), None)
    assert len(asked) == 4


def _mirror_cfg():
    return {"mode": "mirror", "allocation_pct": 1.0, "shares_per_trade": 5.0, "max_spend_per_trade": 5.0,
            "mirror_limit_ticks": 1, "mirror_order_ttl_seconds": 45, "skip_live_events": False}


def test_mirror_buy_uses_the_prefetched_book_and_logs_the_stage_timings(tmp_path, monkeypatch, capsys):
    _counting_positions(monkeypatch)
    market = Venue([_market("c1", "yes1", "no1")])
    conn = store.connect(tmp_path / "m.sqlite")
    client = ShadowClient(market, connection=conn, starting_cash=D("100"))
    executor.prefetch_buy(client, WHALE, "yes1", "c1", book=True)
    executor._PREFETCH_QUOTES["yes1"][1].result(timeout=5)
    assert market.book_reads == 1
    trade = executor.execute_copy_buy(conn, client, _sig(), _mirror_cfg(), datetime.now(UTC))
    assert trade.phase in ("pending", "recorded")  # limit 0.51 meets the 0.51 ask
    assert market.book_reads == 2  # the decision reused the prefetched book; the paper venue read one at post
    out = capsys.readouterr().out
    assert "[CopyTrade] latency rtds" in out and "detect→POST" in out and " post " in out


def test_prefetched_book_too_old_or_failed_is_read_again(tmp_path, monkeypatch):
    _counting_positions(monkeypatch)
    market = Venue([_market("c1", "yes1", "no1")])
    conn = store.connect(tmp_path / "m.sqlite")
    client = ShadowClient(market, connection=conn, starting_cash=D("100"))
    executor.prefetch_buy(client, WHALE, "yes1", "c1", book=True)
    started, future = executor._PREFETCH_QUOTES["yes1"]
    future.result(timeout=5)
    executor._PREFETCH_QUOTES["yes1"] = (started - executor.PREFETCH_QUOTE_MAX_AGE_SECONDS - 1, future)
    executor.execute_copy_buy(conn, client, _sig(), _mirror_cfg(), datetime.now(UTC))
    assert market.book_reads == 3  # prefetch + a fresh decision read + paper post


def test_stream_hook_fires_once_per_tracked_copyable_buy_with_its_condition():
    t = CopyTradeTracker(whales=[WhaleTarget(address=WHALE, name="W", enabled=True)])
    seen = []
    t.on_buy_seen = lambda sig, cond=None: seen.append((sig.token_id, cond))
    msg = lambda side="BUY", wallet=WHALE, ts=None: {"topic": "activity", "type": "trades", "payload": {
        "proxyWallet": wallet, "asset": "111", "conditionId": "0xc", "side": side, "price": "0.5", "size": "10",
        "transactionHash": "0x" + "12" * 32, "timestamp": ts or int(time.time()), "title": "M", "outcome": "Yes"}}
    t.handle_stream_message(msg())
    t.handle_stream_message(msg())  # second fill of the same order
    t.handle_stream_message(msg(side="SELL"))
    t.handle_stream_message(msg(wallet="0x" + "cd" * 20))
    assert seen == [("111", "0xc")]
    t.on_buy_seen = lambda sig, cond=None: (_ for _ in ()).throw(RuntimeError("boom"))
    t._stream_buffer.clear()
    assert t.handle_stream_message(msg())  # a failing hook never drops the fill


def test_runner_sends_stream_signals_before_the_data_api_poll_and_keeps_connections_warm(tmp_path, monkeypatch):
    conn = store.connect(tmp_path / "r.sqlite")
    order = []
    tracker = N(seen_signal_ids=set(), whales=[], detector_status=lambda: "ok",
                poll_new_signals=lambda include_data_api=True, max_signal_age=None:
                (order.append(("poll", include_data_api)), [])[1])
    monkeypatch.setattr("copytrade.runner.process_copy_signals", lambda *a, **k: [])
    warmed = []
    monkeypatch.setattr("copytrade.runner.keep_warm", lambda client: warmed.append(client))
    runner = CopyRunner(tmp_path / "r.sqlite", object(), tracker, {"data_api_poll_seconds": 0, "keep_warm_seconds": 0,
                                                                    "status_log_seconds": 10_000})
    runner._signal_pass(conn)
    assert order == [("poll", False), ("poll", True)]
    assert len(warmed) == 1


def test_warm_order_metadata_and_keep_warm_touch_the_sdk_caches_only_when_present():
    resolved = []
    ctx = N(order_metadata=N(resolve_market=lambda c, token_id: resolved.append(token_id)))
    assert venue.warm_order_metadata(N(_ctx=ctx), 123) and resolved == ["123"]
    assert venue.warm_order_metadata(ShadowClient(Venue()), "1") is False
    calls = []
    client = N(get_order_book=lambda token_id: calls.append(("book", token_id)), get_closed_only_mode=lambda: calls.append("auth"))
    venue._WARM_TOKEN = None
    assert venue.keep_warm(client) == ["auth"]  # no known token yet: no book read
    venue.quote(Venue(), "tok")
    assert venue.keep_warm(client) == ["book", "auth"] and ("book", "tok") in calls


def test_copy_lane_and_hot_pool_threads_share_one_paper_market_client():
    made = []
    client = ShadowClient(Venue(), market_factory=lambda: made.append(1) or Venue())
    got = {}

    def grab(name):
        got[name] = client._market
    threads = [threading.Thread(target=grab, args=(n,), name=n) for n in ("copytrade-lane", "copy-hot_0", "other")]
    for th in threads:
        th.start(); th.join()
    assert got["copytrade-lane"] is got["copy-hot_0"] and got["other"] is not got["copytrade-lane"]
    assert len(made) == 2
