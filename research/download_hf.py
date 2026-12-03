#!/usr/bin/env python3
"""Fetch pinned cleaned Polymarket fills one file at a time and retain compact aggregates."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import resource
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

HF_REPOSITORY = "TimeSeventeen/Polymarket-v1"
HF_COMMIT = "5aa1b9d52316a8b2e789e81c8ae42c7ed532e8aa"
HF_ROOT = f"https://huggingface.co/datasets/{HF_REPOSITORY}"
DATASETS = ("daily_aligned", "daily_aligned_multi")
FREE_FLOOR = 8 * 1024**3
PILOT_DAYS = ("2024_01_15", "2025_01_15", "2026_03_15")


def curl(url: str, *, output: Path | None = None, headers_path: Path | None = None) -> bytes:
    command = ["curl", "--fail", "--silent", "--show-error", "--location", "--max-time", "900"]
    if headers_path is not None:
        command.extend(["--dump-header", str(headers_path)])
    if output is not None:
        command.extend(["--output", str(output)])
        subprocess.run(command + [url], check=True, stdout=subprocess.DEVNULL)
        return b""
    return subprocess.run(command + [url], check=True, stdout=subprocess.PIPE).stdout


def lfs_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch_listing(dataset: str) -> list[dict]:
    url = f"https://huggingface.co/api/datasets/{HF_REPOSITORY}/tree/{HF_COMMIT}/{dataset}?expand=false&recursive=false&limit=1000"
    entries: list[dict] = []
    while url:
        with tempfile.NamedTemporaryFile() as headers:
            page = json.loads(curl(url, headers_path=Path(headers.name)))
            header_text = Path(headers.name).read_text(errors="replace")
        if not isinstance(page, list):
            raise RuntimeError(f"unexpected Hugging Face tree response for {dataset}")
        for entry in page:
            if entry.get("type") != "file" or not entry.get("path", "").startswith(dataset + "/"):
                raise RuntimeError(f"unexpected path in HF tree: {entry!r}")
            lfs = entry.get("lfs") or {}
            if not isinstance(lfs.get("oid"), str) or len(lfs["oid"]) != 64:
                raise RuntimeError(f"file does not include a SHA-256 LFS identity: {entry.get('path')}")
            if entry.get("size") != lfs.get("size"):
                raise RuntimeError(f"file size and LFS size differ: {entry.get('path')}")
            entries.append({"path": entry["path"], "size_bytes": entry["size"], "sha256": lfs["oid"]})
        next_link = None
        for line in header_text.splitlines():
            if line.lower().startswith("link:"):
                for part in line.split(","):
                    if 'rel="next"' in part:
                        next_link = part[part.find("<") + 1:part.find(">")]
                        break
        url = next_link
    return sorted(entries, key=lambda x: x["path"])


def utc_day(timestamp: int) -> str:
    return datetime.fromtimestamp(int(timestamp), tz=timezone.utc).date().isoformat()


def compact_parquet(source: Path, source_path: str, output_root: Path) -> dict:
    try:
        import pandas as pd
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise RuntimeError("HF compaction requires the project research environment with pandas and pyarrow") from exc

    table_name = source_path.split("/", 1)[0]
    required = {"block_timestamp", "maker", "taker", "usdc_amount", "fee_usdc", "condition_id", "p_event", "D"}
    available = set(pq.ParquetFile(source).schema_arrow.names)
    missing = required - available
    if missing:
        raise RuntimeError(f"missing expected columns in {source_path}: {sorted(missing)}")
    frame = pq.read_table(source, columns=sorted(required)).to_pandas()
    frame["day"] = frame["block_timestamp"].map(utc_day)
    frame = frame.sort_values(["block_timestamp"], kind="stable")
    group = ["condition_id", "day"]
    grouped = frame.groupby(group, sort=True, dropna=False)
    markets = grouped.agg(
        first_timestamp=("block_timestamp", "first"),
        last_timestamp=("block_timestamp", "last"),
        p_event_open=("p_event", "first"),
        p_event_high=("p_event", "max"),
        p_event_low=("p_event", "min"),
        p_event_close=("p_event", "last"),
        trade_count=("p_event", "size"),
        usdc_notional=("usdc_amount", "sum"),
        event_signed_taker_flow=("D", lambda values: float((values * frame.loc[values.index, "usdc_amount"]).sum())),
        fees_usdc=("fee_usdc", "sum"),
        maker_count=("maker", "nunique"),
        taker_count=("taker", "nunique"),
    ).reset_index()
    markets["table_name"] = table_name
    source_path_output = source_path.replace("/", "__").replace(".parquet", ".parquet")

    flow_rows = []
    for role, wallet_col, sign in (("taker", "taker", 1), ("maker", "maker", -1)):
        flows = frame[["condition_id", "day", "block_timestamp", wallet_col, "D", "usdc_amount"]].rename(columns={wallet_col: "wallet"})
        flows = flows.dropna(subset=["wallet"])
        flows["role"] = role
        flows["signed_event_notional"] = sign * flows["D"] * flows["usdc_amount"]
        flow_rows.append(flows.groupby(["day", "wallet", "role"], sort=True, dropna=False).agg(
            first_timestamp=("block_timestamp", "min"),
            last_timestamp=("block_timestamp", "max"),
            fill_count=("block_timestamp", "size"),
            market_count=("condition_id", "nunique"),
            gross_usdc_notional=("usdc_amount", "sum"),
            signed_event_notional=("signed_event_notional", "sum"),
        ).reset_index())
    wallets = pd.concat(flow_rows, ignore_index=True)
    wallets["table_name"] = table_name

    output_dir = output_root / table_name
    output_dir.mkdir(parents=True, exist_ok=True)
    market_path = output_dir / f"market_daily__{source_path_output}"
    wallet_path = output_dir / f"wallet_flows__{source_path_output}"
    pending_outputs = []
    for destination, result in ((market_path, markets), (wallet_path, wallets)):
        if destination.exists():
            raise RuntimeError(f"refusing to overwrite existing aggregate: {destination}")
        with tempfile.NamedTemporaryFile(dir=output_dir, delete=False) as handle:
            temporary_output = Path(handle.name)
        try:
            pq.write_table(pa.Table.from_pandas(result, preserve_index=False), temporary_output, compression="zstd")
            pending_outputs.append((temporary_output, destination))
        except BaseException:
            temporary_output.unlink(missing_ok=True)
            for pending, _ in pending_outputs:
                pending.unlink(missing_ok=True)
            raise
    moved_outputs = []
    try:
        for temporary_output, destination in pending_outputs:
            os.replace(temporary_output, destination)
            moved_outputs.append(destination)
    except BaseException:
        for destination in moved_outputs:
            destination.unlink(missing_ok=True)
        for temporary_output, _ in pending_outputs:
            temporary_output.unlink(missing_ok=True)
        raise
    return {
        "source_path": source_path,
        "source_rows": len(frame),
        "market_rows": len(markets),
        "wallet_flow_rows": len(wallets),
        "market_output": str(market_path),
        "market_sha256": lfs_sha256(market_path),
        "market_size_bytes": market_path.stat().st_size,
        "wallet_output": str(wallet_path),
        "wallet_sha256": lfs_sha256(wallet_path),
        "wallet_size_bytes": wallet_path.stat().st_size,
    }


def process(destination: Path, pilot: bool) -> dict:
    marker = destination / ".hf-download.json"
    if destination.exists() and any(destination.iterdir()):
        if not marker.is_file() or json.loads(marker.read_text()) != {"repository": HF_REPOSITORY, "commit": HF_COMMIT}:
            raise RuntimeError(f"refusing non-empty unowned destination: {destination}")
    destination.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"repository": HF_REPOSITORY, "commit": HF_COMMIT}, indent=2) + "\n")
    source_files = [item for dataset in DATASETS for item in fetch_listing(dataset)]
    listing = {"repository": HF_REPOSITORY, "commit": HF_COMMIT, "datasets": DATASETS, "files": source_files}
    (destination / "source_manifest.json").write_text(json.dumps(listing, indent=2, sort_keys=True) + "\n")

    selected = source_files
    if pilot:
        selected = [x for x in source_files if any(x["path"].endswith(day + ".parquet") for day in PILOT_DAYS)]
        expected = len(DATASETS) * len(PILOT_DAYS)
        if len(selected) != expected:
            raise RuntimeError(f"expected {expected} pilot files, found {len(selected)}")
    ledger_path = destination / "processed_ledger_compact.json"
    if ledger_path.is_file():
        ledger = json.loads(ledger_path.read_text())
        if ledger.get("repository") != HF_REPOSITORY or ledger.get("commit") != HF_COMMIT:
            raise RuntimeError("existing processing ledger does not match pinned HF source")
        completed_by_path = {x["path"]: x for x in ledger.get("completed", [])}
    else:
        completed_by_path = {}
    temporary_dir = destination / ".staging"
    temporary_dir.mkdir(exist_ok=True)
    run_started = time.perf_counter()
    for source_entry in selected:
        previous = completed_by_path.get(source_entry["path"])
        if previous is not None:
            if previous.get("sha256") != source_entry["sha256"] or previous.get("size_bytes") != source_entry["size_bytes"]:
                raise RuntimeError(f"source checksum changed for previously processed input: {source_entry['path']}")
            for key, hash_key in (("market_output", "market_sha256"), ("wallet_output", "wallet_sha256")):
                output = Path(previous[key])
                if not output.is_file() or lfs_sha256(output) != previous[hash_key]:
                    raise RuntimeError(f"saved aggregate is missing or changed: {output}")
            continue
        remaining = shutil.disk_usage(destination).free
        reserve = 2 * source_entry["size_bytes"]
        if remaining - reserve < FREE_FLOOR:
            raise RuntimeError(f"disk safety floor reserve reached before {source_entry['path']}: free={remaining}; reserve={reserve}; required_floor={FREE_FLOOR}")
        temp_path = temporary_dir / (Path(source_entry["path"]).name + ".download")
        url = f"{HF_ROOT}/resolve/{HF_COMMIT}/{quote(source_entry['path'], safe='/')}"
        file_started = time.perf_counter()
        try:
            curl(url, output=temp_path)
            if temp_path.stat().st_size != source_entry["size_bytes"] or lfs_sha256(temp_path) != source_entry["sha256"]:
                raise RuntimeError(f"HF LFS SHA-256/size mismatch: {source_entry['path']}")
            aggregate = compact_parquet(temp_path, source_entry["path"], destination / "aggregates")
            if shutil.disk_usage(destination).free < FREE_FLOOR:
                Path(aggregate["market_output"]).unlink(missing_ok=True)
                Path(aggregate["wallet_output"]).unlink(missing_ok=True)
                raise RuntimeError(f"compaction would cross the {FREE_FLOOR}-byte free disk floor")
            aggregate["elapsed_seconds"] = round(time.perf_counter() - file_started, 3)
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            aggregate["peak_rss_bytes"] = int(rss * (1024 if platform.system() != "Darwin" else 1))
            completed_by_path[source_entry["path"]] = source_entry | aggregate
        finally:
            temp_path.unlink(missing_ok=True)
        ledger_data = json.dumps({"repository": HF_REPOSITORY, "commit": HF_COMMIT, "completed": list(completed_by_path.values())}, indent=2, sort_keys=True) + "\n"
        with tempfile.NamedTemporaryFile(mode="w", dir=destination, delete=False) as handle:
            temp_ledger = Path(handle.name)
            handle.write(ledger_data)
        os.replace(temp_ledger, ledger_path)
        progress = {
            "repository": HF_REPOSITORY,
            "commit": HF_COMMIT,
            "scope": "pilot" if pilot else "full",
            "completed_files": len(completed_by_path),
            "selected_files": len(selected),
            "last_path": source_entry["path"],
            "last_file_elapsed_seconds": aggregate["elapsed_seconds"],
            "run_elapsed_seconds": round(time.perf_counter() - run_started, 3),
            "processed_source_bytes": sum(x["size_bytes"] for x in completed_by_path.values()),
            "aggregate_bytes": sum(x.get("market_size_bytes", 0) + x.get("wallet_size_bytes", 0) for x in completed_by_path.values()),
            "free_disk_bytes": shutil.disk_usage(destination).free,
        }
        (destination / "progress.json").write_text(json.dumps(progress, indent=2, sort_keys=True) + "\n")
        if len(completed_by_path) == 1 or len(completed_by_path) % 25 == 0:
            print(json.dumps(progress, sort_keys=True), file=sys.stderr, flush=True)
    completed = [completed_by_path[x["path"]] for x in selected if x["path"] in completed_by_path]
    inventory = {
        "source": {"repository": HF_REPOSITORY, "commit": HF_COMMIT, "datasets": DATASETS},
        "license": "CC BY 4.0; attribution required. Dataset authors describe the daily layers as cleaned trade fills with static market metadata.",
        "scope": "pilot" if pilot else "full",
        "listed_files": len(source_files),
        "listed_bytes": sum(x["size_bytes"] for x in source_files),
        "selected_files": len(selected),
        "processed_files": completed,
        "processed_source_bytes": sum(x["size_bytes"] for x in completed),
        "processed_source_rows": sum(x["source_rows"] for x in completed),
        "market_daily_rows": sum(x["market_rows"] for x in completed),
        "wallet_flow_rows": sum(x["wallet_flow_rows"] for x in completed),
        "aggregate_size_bytes": sum(x.get("market_size_bytes", 0) + x.get("wallet_size_bytes", 0) for x in completed),
        "wallet_flow_grouping": "UTC day + wallet + role across all conditions; includes distinct market count",
        "market_ohlc_grouping": "condition_id + UTC day",
        "elapsed_seconds_sum": round(sum(x.get("elapsed_seconds", 0) for x in completed), 3),
        "maximum_recorded_peak_rss_bytes": max((x.get("peak_rss_bytes", 0) for x in completed), default=0),
        "temporal_caveat": "The retained bars summarize complete UTC-day trade partitions and cannot support intraday execution or same-day copy claims; the earliest possible decision point is after the UTC day ends. The snapshot does not establish when a live system could have received the complete partition. Static resolution metadata is excluded and must not be used as though known at trade time.",
    }
    (destination / "inventory.json").write_text(json.dumps(inventory, indent=2, sort_keys=True) + "\n")
    return inventory


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, default=Path("work/research-data/polymarket-hf"))
    parser.add_argument("--pilot", action="store_true", help="process the three profiling dates from both cleaned layers")
    args = parser.parse_args()
    try:
        result = process(args.dest, args.pilot)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError, json.JSONDecodeError) as exc:
        print(f"HF download failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({k: result[k] for k in ("scope", "listed_files", "listed_bytes", "selected_files", "processed_source_bytes", "processed_source_rows", "market_daily_rows", "wallet_flow_rows")}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
