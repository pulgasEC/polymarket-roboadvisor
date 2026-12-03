"""Real-time detector: RTDS trade stream filtered by tracked wallet, aggregated like the block poller,
deduplicated with it by signal id, and waking the copy lane at once."""
import asyncio
import json
import threading
import time
from decimal import Decimal as D

from copytrade import tracker as tracker_mod
from copytrade.models import WhaleTarget
from copytrade.runner import CopyRunner
from copytrade.tracker import CopyTradeTracker

WHALE = "0x" + "ab" * 20
OTHER = "0x" + "cd" * 20
TX = "0x" + "12" * 32


def _tracker():
    t = CopyTradeTracker(whales=[WhaleTarget(address=WHALE.upper().replace("0X", "0x"), name="W", enabled=True)])
    t._stream_cfg["stream_aggregate_seconds"] = 0.25
    return t


def _msg(wallet=WHALE, price="0.50", size="10", side="BUY", tx=TX, asset="111", ts=None):
    return {"topic": "activity", "type": "trades", "payload": {
        "proxyWallet": wallet, "asset": asset, "side": side, "price": price, "size": size,
        "transactionHash": tx, "timestamp": ts or int(time.time()), "title": "M", "outcome": "Yes"}}


def test_untracked_wallets_and_other_topics_are_ignored():
    t = _tracker()
    assert not t.handle_stream_message(_msg(wallet=OTHER))
    assert not t.handle_stream_message({"topic": "crypto_prices", "payload": {}})
    assert t.flush_stream(force=True) == 0 and not t.signal_ready.is_set()


def test_fills_of_one_order_become_one_signal_with_average_and_worst_level():
    t = _tracker()
    t.handle_stream_message(_msg(price="0.50", size="10"), now=100.0)
    t.handle_stream_message(_msg(price="0.54", size="30"), now=100.1)
    assert t.flush_stream(now=100.1) == 0          # still inside the aggregation window
    assert t.flush_stream(now=100.3) == 1
    assert t.signal_ready.is_set()
    [sig] = t.poll_new_signals(include_data_api=False, max_signal_age=60)
    assert sig.source == "rtds" and sig.side == "BUY" and sig.token_id == "111"
    assert sig.shares == D("40") and sig.price == D("0.5300") and sig.last_price == D("0.5400")
    assert sig.signal_id == f"{TX.lower()}:111:BUY"


def test_sell_worst_level_is_the_lowest():
    t = _tracker()
    t.handle_stream_message(_msg(side="SELL", price="0.40"), now=1.0)
    t.handle_stream_message(_msg(side="SELL", price="0.37"), now=1.0)
    t.flush_stream(now=2.0)
    [sig] = t.poll_new_signals(include_data_api=False, max_signal_age=60)
    assert sig.last_price == D("0.3700")


def test_stream_and_block_poller_share_ids_so_a_trade_is_copied_once():
    t = _tracker()
    t.handle_stream_message(_msg(), now=1.0)
    t.flush_stream(now=2.0)
    first = t.poll_new_signals(include_data_api=False, max_signal_age=60)
    t.seen_signal_ids.update(s.signal_id for s in first)       # what CopyRunner.step does
    chain_dup = tracker_mod.replace(first[0], source="chain")
    t._queue_signals([chain_dup])
    assert len(first) == 1 and t.poll_new_signals(include_data_api=False, max_signal_age=60) == []


def test_stale_stream_buys_are_not_copied():
    t = _tracker()
    t.handle_stream_message(_msg(ts=int(time.time()) - 600), now=1.0)
    t.flush_stream(force=True)
    assert t.poll_new_signals(include_data_api=False, max_signal_age=60) == []


def test_signal_ready_wakes_the_copy_lane_before_fast_loop_seconds(tmp_path):
    t = _tracker()
    passes = []
    runner = CopyRunner(tmp_path / "db.sqlite", client=None, tracker=t, config={"fast_loop_seconds": 30})
    runner._signal_pass = lambda conn: passes.append(time.time())
    th = threading.Thread(target=runner._run, daemon=True)
    th.start()
    time.sleep(0.3)
    woke = time.time()
    t.signal_ready.set()
    time.sleep(0.3)
    runner._stop.set(); t.signal_ready.set(); th.join(2)
    assert len(passes) >= 2 and passes[1] - woke < 0.25


class FakeWS:
    """One session: delivers the queued frames, then goes silent (the tracker must reconnect)."""
    def __init__(self, frames):
        self.frames, self.sent = list(frames), []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, data):
        self.sent.append(data)

    async def recv(self):
        if self.frames:
            return self.frames.pop(0)
        await asyncio.sleep(10)


def test_stream_subscribes_detects_and_reconnects_after_silence(monkeypatch):
    import websockets
    sessions = []

    def connect(url, **kwargs):
        ws = FakeWS([json.dumps(_msg()), "PONG"] if not sessions else [])
        sessions.append(ws)
        return ws

    monkeypatch.setattr(websockets, "connect", connect)
    t = _tracker()
    t.start_stream({"stream_silence_seconds": 0.3, "stream_aggregate_seconds": 0.05})
    assert t.signal_ready.wait(2)
    deadline = time.time() + 5
    while len(sessions) < 2 and time.time() < deadline:
        time.sleep(0.05)
    t._stop_event.set()
    t._stream_thread.join(3)
    assert len(sessions) >= 2 and t.stream_reconnects >= 1
    assert json.loads(sessions[0].sent[0])["subscriptions"] == [{"topic": "activity", "type": "trades"}]
    [sig] = t.poll_new_signals(include_data_api=False, max_signal_age=60)
    assert sig.source == "rtds"


def test_detector_race_counts_who_saw_a_fill_first():
    t = _tracker()
    t.handle_stream_message(_msg(), now=1.0)
    t.flush_stream(now=2.0)
    [sig] = t.poll_new_signals(include_data_api=False, max_signal_age=60)
    t.seen_signal_ids.add(sig.signal_id)
    later = tracker_mod.replace(sig, source="chain", detected_at=sig.detected_at + tracker_mod_timedelta(0.8))
    t._queue_signals([later, later])
    assert t.poll_new_signals(include_data_api=False, max_signal_age=60) == []
    assert t.race_wins == {"rtds": 1} and t.race_leads == [0.8]
    assert "1 stream / 0 blocks" in t.race_status()


def tracker_mod_timedelta(seconds):
    from datetime import timedelta
    return timedelta(seconds=seconds)
