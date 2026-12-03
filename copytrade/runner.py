"""Copy lane: whale signals handled in their own thread and SQLite connection.

One pass every fast_loop_seconds (default 1.5s), or at once when a detector queues a signal
(tracker.signal_ready), independent of the slow router loop
(discovery + engine.tick). Each pass expires or fills resting copy orders first (so reserved
cash is free before new signals size a BUY), then sends every new signal straight to the
venue. Nothing is queued behind other orders: the only shared guard is engine.submit's
one-attempt-per-token check (a few ms). The mirror reconcile (one Data API call per open
copy position) runs on a second thread with its own connection, so it never delays a copy.
WAL + busy_timeout let the connections interleave short write transactions.
"""
import logging
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from typing import List, Optional

import queries
import store
from copytrade.executor import is_mirror, keep_warm, manage_copy_orders, prefetch_buy, process_copy_signals, reconcile_copy_positions, retry_unfilled_exits
from copytrade.executor import GUARD_SKIPS, exit_notes as executor_notes

logger = logging.getLogger(__name__)


class CopyRunner:
    def __init__(self, db_path, client, tracker, config: dict):
        self.db_path = str(db_path)
        self.client = client
        self.tracker = tracker
        self.config = config or {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._reconcile_thread: Optional[threading.Thread] = None
        self._last_data_api = 0.0
        self._last_reconcile = 0.0
        self._last_status = 0.0
        self.passes = 0
        self.errors = 0
        self.last_pass_at = 0.0
        self._last_warm = 0.0

    def step(self, connection, now: Optional[datetime] = None, reconcile: bool = True) -> List:
        """One copy pass: expire/fill resting orders, then follow new signals (and reconcile when due)."""
        cfg = self.config
        now = now or datetime.now(timezone.utc)
        clock = time.time()
        due_api = clock - self._last_data_api >= float(cfg.get("data_api_poll_seconds", 30))
        if due_api:
            self._last_data_api = clock
        max_age = cfg.get("max_signal_age_seconds", 60)
        since = {a: w.tracked_since for a, w in getattr(self.tracker, "_whale_map", {}).items()}
        # Hot path first: stream/block signals go out before any slower venue or Data API read.
        # Only orders due for cancellation are handled before them (released cash is sized).
        signals = self.tracker.poll_new_signals(include_data_api=False, max_signal_age=max_age)
        trades = manage_copy_orders(connection, self.client, now, expired_only=True)
        if signals:
            trades += process_copy_signals(connection, self.client, signals, cfg, now, tracked_since=since)
            self.tracker.seen_signal_ids.update(s.signal_id for s in signals)
        trades += retry_unfilled_exits(connection, self.client, now)  # a killed exit goes out again within seconds
        trades += manage_copy_orders(connection, self.client, now)
        if due_api:  # Data API fallback: whatever the fast detectors missed (same signal ids, deduped)
            late = self.tracker.poll_new_signals(include_data_api=True, max_signal_age=max_age)
            if late:
                trades += process_copy_signals(connection, self.client, late, cfg, now, tracked_since=since)
                self.tracker.seen_signal_ids.update(s.signal_id for s in late)
        self._print(trades)
        if reconcile:
            trades += self.reconcile(connection, now)
        if clock - self._last_status >= float(cfg.get("status_log_seconds", 300)):
            self._last_status = clock
            print(f"[CopyTrade] lane: {self.passes} passes, {self.errors} errors, "
                  f"BUYs skipped: {getattr(self.tracker, 'pre_entry_skipped', 0)} pre-entry, "
                  f"{getattr(self.tracker, 'stale_skipped', 0)} older than max age, "
                  f"{GUARD_SKIPS['two_sided']} two-sided, {GUARD_SKIPS['max_price']} at/above max price, {GUARD_SKIPS['market_cap']} market cap | detector "
                  f"{self.tracker.detector_status()}", flush=True)
        return trades

    def reconcile(self, connection, now: Optional[datetime] = None) -> List:
        """Mirror mode, every reconcile_interval_seconds: close copies whose whale has exited."""
        cfg = self.config
        clock = time.time()
        if not is_mirror(cfg) or clock - self._last_reconcile < float(cfg.get("reconcile_interval_seconds", 120)):
            return []
        self._last_reconcile = clock
        closed = reconcile_copy_positions(connection, self.client, self.tracker.whales, cfg,
                                          now or datetime.now(timezone.utc))
        open_copy = len(queries.copy_position_tokens(connection))
        done = sum(ct.phase in ("confirmed", "recorded") for ct in closed)
        settled = sum("Market resolved" in (ct.reason or "") for ct in closed)
        waiting = Counter(why.split(" (")[0] for why in executor_notes().values())
        print(f"[CopyTrade] Mirror reconcile: {open_copy} copy positions checked, {done} closed "
              f"({settled} settled as resolved), {len(closed) - done} exit attempts pending/blocked, "
              f"exits waiting: {dict(waiting) or 0}", flush=True)
        self._print(closed)
        return closed

    @staticmethod
    def _print(trades) -> None:
        for ct in trades:
            print(f"[CopyTrade] {ct.token_id} {ct.direction} {ct.phase} ({ct.reason})", flush=True)

    def _loop(self, work, pause: float, wake: Optional[threading.Event] = None) -> None:
        """Run work(connection) every `pause` seconds (or as soon as `wake` is set) on this thread's own connection."""
        connection = store.connect(self.db_path)
        try:
            while not self._stop.is_set():
                started = time.time()
                if wake is not None:
                    wake.clear()  # before the pass: a signal queued during it triggers the next pass at once
                try:
                    work(connection)
                except Exception as e:  # never let one bad pass kill the lane
                    self.errors += 1
                    print(f"[CopyTrade] Copy lane error: {e}", flush=True)
                remaining = max(0.1, pause - (time.time() - started))
                if wake is not None:
                    wake.wait(remaining)
                else:
                    self._stop.wait(remaining)
        finally:
            connection.close()

    def _signal_pass(self, connection) -> None:
        self.step(connection, reconcile=False)
        self.passes += 1
        self.last_pass_at = time.time()
        if self.last_pass_at - self._last_warm >= float(self.config.get("keep_warm_seconds", 15)):
            self._last_warm = self.last_pass_at
            keep_warm(self.client)  # on the hot-path pool: never delays this lane

    def _run(self) -> None:
        self._loop(self._signal_pass, float(self.config.get("fast_loop_seconds", 1.5)),
                   getattr(self.tracker, "signal_ready", None))

    def _run_reconcile(self) -> None:
        self._loop(self.reconcile, 5.0)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        if hasattr(self.tracker, "on_buy_seen"):  # warm a BUY's lookups during stream aggregation
            book = is_mirror(self.config)  # the ask gates guarded-mode BUYs: read it at decision time there
            self.tracker.on_buy_seen = lambda sig, cond=None: prefetch_buy(self.client, sig.whale_address, sig.token_id,
                                                                           cond, book=book)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="copytrade-lane")
        self._thread.start()
        if str(self.config.get("size_mode", "fixed")).lower() == "prop":
            from copytrade.wallet_nav import start_nav_cache
            start_nav_cache(
                lambda: [w.address for w in (getattr(self.tracker, "whales", None) or [])],
                self.config,
                self._stop,
            )
        if is_mirror(self.config):
            self._reconcile_thread = threading.Thread(target=self._run_reconcile, daemon=True,
                                                      name="copytrade-reconcile")
            self._reconcile_thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        for thread in (self._thread, self._reconcile_thread):
            if thread and thread.is_alive():
                thread.join(timeout=timeout)
