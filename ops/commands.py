"""Operator command ingress and execution (pause, resume, forceClose, tick)."""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
UTC = timezone.utc

ALLOWED_ACTIONS = frozenset(
    {"pause", "resume", "tick", "watchadd", "watchremove", "forceclose", "requestrca"}
)


def _ensure_ops_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ops_commands (
            command_id TEXT PRIMARY KEY,
            command_type TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            processed_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ops_snapshot (
            snapshot_id INTEGER PRIMARY KEY,
            schema_version INTEGER NOT NULL DEFAULT 2,
            payload_json TEXT NOT NULL,
            generated_at TEXT NOT NULL
        )
        """
    )


def ingest_remote_command(
    db_path: str | Path,
    cmd_id: str,
    action: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Insert audited remote command into SQLite ops_commands."""
    norm_action = action.strip().lower().replace("_", "")
    if norm_action not in ALLOWED_ACTIONS:
        return {"command_id": cmd_id, "status": "REJECTED", "error": f"Unknown action: {action}"}

    if norm_action == "forceclose":
        slug = str(payload.get("slug") or payload.get("market_slug") or payload.get("token_id") or "").strip()
        if not slug:
            return {"command_id": cmd_id, "status": "REJECTED", "error": "A market slug or token ID is required for forceClose"}

    now_iso = datetime.now(UTC).isoformat()
    p = Path(db_path).expanduser()
    conn = sqlite3.connect(p, timeout=10.0)
    try:
        _ensure_ops_tables(conn)
        with conn:
            conn.execute(
                """
                INSERT INTO ops_commands (command_id, command_type, payload_json, created_at, processed_at)
                VALUES (?, ?, ?, ?, NULL)
                ON CONFLICT(command_id) DO NOTHING
                """,
                (cmd_id, action, json.dumps(payload), now_iso),
            )
    finally:
        conn.close()

    return {"command_id": cmd_id, "status": "ACCEPTED"}


def process_operator_commands(
    db_path: str | Path,
    connection: sqlite3.Connection | None = None,
) -> list[str]:
    """Process pending commands from ops_commands: pause, resume, forceClose, tick."""
    import store

    close_after = False
    if connection is None:
        p = Path(db_path).expanduser()
        conn = sqlite3.connect(p, timeout=10.0)
        conn.row_factory = sqlite3.Row
        close_after = True
    else:
        conn = connection

    processed: list[str] = []
    try:
        _ensure_ops_tables(conn)
        cursor = conn.execute(
            """
            SELECT command_id, command_type, payload_json, created_at
            FROM ops_commands
            WHERE processed_at IS NULL
            ORDER BY created_at ASC
            """
        )
        commands = cursor.fetchall()
        if not commands:
            return []

        now_iso = datetime.now(UTC).isoformat()
        with conn:
            for row in commands:
                cmd_id = row["command_id"]
                action = row["command_type"].strip().lower().replace("_", "")
                payload = json.loads(row["payload_json"]) if row["payload_json"] else {}

                if action == "pause":
                    store.set_state(conn, "paused", "true")
                    logger.info("Operator PAUSE command executed")

                elif action == "resume":
                    store.set_state(conn, "paused", "false")
                    logger.info("Operator RESUME command executed")

                elif action == "forceclose":
                    slug = str(payload.get("slug") or payload.get("market_slug") or payload.get("token_id") or "").strip()
                    logger.warning("Operator FORCE CLOSE requested for: %s", slug)
                    store.set_state(conn, f"force_close:{slug}", "true")
                    try:
                        cursor = conn.execute(
                            "SELECT token_id FROM candidates WHERE token_id = ? OR question LIKE ? OR token_id LIKE ?",
                            (slug, f"%{slug}%", f"%{slug}%"),
                        )
                        for r in cursor.fetchall():
                            store.set_state(conn, f"force_close:{r[0]}", "true")
                        cursor = conn.execute(
                            "SELECT DISTINCT token_id FROM buy_fills WHERE token_id = ? OR token_id LIKE ?",
                            (slug, f"%{slug}%"),
                        )
                        for r in cursor.fetchall():
                            store.set_state(conn, f"force_close:{r[0]}", "true")
                    except Exception:
                        pass

                elif action == "tick":
                    logger.info("Operator TICK triggered")

                conn.execute(
                    "UPDATE ops_commands SET processed_at = ? WHERE command_id = ?",
                    (now_iso, cmd_id),
                )
                processed.append(cmd_id)
    finally:
        if close_after:
            conn.close()

    return processed


def main() -> None:
    """CLI support for MacCloudKitRelay: LocalPythonSQLiteIngress runner."""
    parser = argparse.ArgumentParser(description="Ingest operator command into SQLite ops_commands")
    parser.add_argument("--db", default="advisor.sqlite", help="Path to SQLite database")
    parser.add_argument("--external-id", required=True, help="Unique command ID from CloudKit")
    parser.add_argument("--action", required=True, help="Command action (pause, resume, forceClose, tick)")
    parser.add_argument("--payload-json", default="{}", help="Command payload arguments as JSON")
    parser.add_argument("--confirmed", action="store_true", help="Confirmation flag")
    args = parser.parse_args()

    try:
        payload = json.loads(args.payload_json) if args.payload_json else {}
    except json.JSONDecodeError as exc:
        sys.stderr.write(f"Invalid payload JSON: {exc}\n")
        sys.exit(1)

    result = ingest_remote_command(
        db_path=args.db,
        cmd_id=args.external_id,
        action=args.action,
        payload=payload,
    )
    sys.stdout.write(json.dumps(result))


if __name__ == "__main__":
    main()
