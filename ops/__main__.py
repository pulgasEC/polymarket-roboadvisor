"""Ops process: builds snapshot v2 and processes operator commands."""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import signal
import time
from typing import Any

from ops.commands import process_operator_commands
from ops.relay import spawn_cloudkit_relay
from ops.snapshot import build_snapshot_v2, save_snapshot_v2, snapshot_age_seconds

logger = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL = 30.0
# main.py writes the snapshot every loop (~1 min); ops only fills in when that one goes stale.
DEFAULT_SNAPSHOT_STALE_AFTER = 180.0
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 3
QUIET_LOGGERS = ("httpx", "httpcore", "urllib3", "requests", "py_clob_client")


def configure_logging(log_file: str | None = None) -> None:
    """INFO for ops itself, WARNING for HTTP clients; optional size-rotated log file."""
    handlers: list[logging.Handler] | None = None
    if log_file:
        handlers = [logging.handlers.RotatingFileHandler(
            log_file, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8")]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] ops: %(message)s",
        handlers=handlers,
        force=True,
    )
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def snapshot_due(db_path: str, stale_after: float) -> bool:
    """True when no fresh snapshot exists (bot loop down or never wrote one)."""
    if stale_after <= 0:
        return True
    try:
        age = snapshot_age_seconds(db_path)
    except Exception:
        return True
    return age is None or age > stale_after


def run_ops_loop(
    db_path: str = "advisor.sqlite",
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    snapshot_stale_after: float = DEFAULT_SNAPSHOT_STALE_AFTER,
) -> None:
    logger.info("Ops process running on %s (interval=%.1fs, snapshot fallback after %.0fs)",
                db_path, poll_interval, snapshot_stale_after)
    relay_proc = spawn_cloudkit_relay(db_path)
    running = True

    client = None
    try:
        import credentials
        client = credentials.authenticated_client()
        logger.info("Ops process loaded authenticated venue client")
    except Exception as exc:
        logger.warning("Ops process running without client: %s", exc)

    def _sig(sig: int, frame: Any) -> None:
        nonlocal running
        logger.info("Ops received signal (%s), shutting down...", sig)
        running = False
        if relay_proc:
            relay_proc.terminate()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    while running:
        try:
            # 1. Process pending operator commands
            processed = process_operator_commands(db_path)
            if processed:
                logger.info("Processed %d operator commands: %s", len(processed), processed)

            # 2. Build and save snapshot v2 only when the bot loop's own snapshot is stale
            if snapshot_due(db_path, snapshot_stale_after):
                snapshot = build_snapshot_v2(db_path, client=client)
                save_snapshot_v2(db_path, snapshot)

        except Exception as e:
            logger.error("Ops loop error: %s", e)

        slept = 0.0
        while running and slept < poll_interval:
            time.sleep(0.5)
            slept += 0.5


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Ops snapshot and command processing daemon")
    parser.add_argument("--db", default="advisor.sqlite", help="Path to SQLite database")
    parser.add_argument("--interval", type=float, default=DEFAULT_POLL_INTERVAL, help="Poll interval in seconds")
    parser.add_argument("--snapshot-stale-after", type=float, default=DEFAULT_SNAPSHOT_STALE_AFTER,
                        help="Build the snapshot only when the stored one is older than this (0 = always)")
    parser.add_argument("--log-file", default=None, help="Size-rotated log file (default: stderr)")
    args = parser.parse_args()

    configure_logging(args.log_file)
    run_ops_loop(db_path=args.db, poll_interval=args.interval, snapshot_stale_after=args.snapshot_stale_after)


if __name__ == "__main__":
    main()
