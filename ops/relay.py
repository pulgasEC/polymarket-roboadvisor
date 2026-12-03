"""macOS CloudKit relay supervisor for Polymarket Control."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger(__name__)


def spawn_cloudkit_relay(db_path: str | Path) -> subprocess.Popen | None:
    """Spawn Polymarket Control Relay process on macOS if present and enabled."""
    if sys.platform != "darwin" or os.getenv("POLYMARKET_CLOUDKIT_RELAY") == "0":
        return None

    app_candidates = [
        os.getenv("POLYMARKET_CLOUDKIT_RELAY_APP"),
        str(Path.home() / "Applications/Polymarket Control Relay.app/Contents/MacOS/Polymarket Control Relay"),
        str(Path(__file__).resolve().parents[1] / "apple/PolymarketControl/.derivedData/Build/Products/Debug/Polymarket Control Relay.app/Contents/MacOS/Polymarket Control Relay"),
        str(Path(__file__).resolve().parents[1] / "apple/PolymarketControl/.build/arm64-apple-macosx/debug/PolymarketControlRelay"),
        str(Path(__file__).resolve().parents[1] / "apple/PolymarketControl/.build/debug/PolymarketControlRelay"),
        "/Applications/Polymarket Control Relay.app/Contents/MacOS/Polymarket Control Relay",
    ]

    executable = None
    for cand in app_candidates:
        if cand and Path(cand).exists():
            executable = cand
            break

    if not executable:
        logger.info("CloudKit relay helper binary not found. Skipping relay spawn.")
        return None

    env = os.environ.copy()
    env["POLYMARKET_PYTHON"] = sys.executable
    env["POLYMARKET_DB_PATH"] = str(Path(db_path).resolve())

    try:
        log_dir = Path(__file__).resolve().parents[1] / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        relay_out = open(log_dir / "relay.out", "ab", buffering=0)
        relay_err = open(log_dir / "relay.err", "ab", buffering=0)
        proc = subprocess.Popen(
            [executable],
            env=env,
            stdout=relay_out,
            stderr=relay_err,
        )
        logger.info("Spawned CloudKit relay process (pid=%d, bin=%s)", proc.pid, executable)
        return proc
    except Exception as e:
        logger.warning("Could not spawn CloudKit relay: %s", e)
        return None
