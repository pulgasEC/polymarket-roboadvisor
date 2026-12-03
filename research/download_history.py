#!/usr/bin/env python3
"""Download and checksum the pinned usepancake/polymarket-history partitions."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

REPOSITORY = "usepancake/polymarket-history"
COMMIT = "356b59b01ae74cc558ae75d8dcf4b7971be5a509"
GIT_TREE = "12d2ac815d0b4b9cc4d47e74809153c7afc579af"
API_ROOT = f"https://api.github.com/repos/{REPOSITORY}"
RAW_ROOT = f"https://raw.githubusercontent.com/{REPOSITORY}/{COMMIT}"
PREFIX = "datasets/v1/polymarket/"
TABLES = {"candles_1d", "markets", "outcomes", "resolutions"}


def curl(url: str) -> bytes:
    return subprocess.run(
        ["curl", "--fail", "--silent", "--show-error", "--location", "--max-time", "180", url],
        check=True, stdout=subprocess.PIPE,
    ).stdout


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def safe_path(value: str) -> Path:
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"unsafe repository path: {value!r}")
    return Path(*path.parts)


def put_immutable(path: Path, data: bytes) -> None:
    if path.exists():
        if path.read_bytes() != data:
            raise RuntimeError(f"refusing to overwrite different file: {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp_path = Path(handle.name)
        handle.write(data)
    os.replace(temp_path, path)


def download(destination: Path) -> dict:
    marker = destination / ".pancake-download.json"
    if destination.exists() and any(destination.iterdir()):
        if not marker.is_file():
            raise RuntimeError(f"refusing non-empty destination without ownership marker: {destination}")
        owner = json.loads(marker.read_text())
        if owner != {"repository": REPOSITORY, "commit": COMMIT}:
            raise RuntimeError(f"destination marker has unexpected source: {destination}")
    destination.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"repository": REPOSITORY, "commit": COMMIT}, indent=2) + "\n")

    tree = json.loads(curl(f"{API_ROOT}/git/trees/{GIT_TREE}?recursive=1"))
    if tree.get("sha") != GIT_TREE or tree.get("truncated"):
        raise RuntimeError("GitHub did not return the pinned complete repository tree")
    tree_blobs = {e["path"] for e in tree["tree"] if e.get("type") == "blob"}
    manifest_paths = sorted(
        path for path in tree_blobs
        if path.startswith(PREFIX) and path.endswith("/_manifest.json")
        and path[len(PREFIX):].split("/", 1)[0] in TABLES
    )
    manifests, data_files = [], []
    for manifest_path in manifest_paths:
        raw = curl(f"{RAW_ROOT}/{manifest_path}")
        manifest = json.loads(raw)
        table_name = manifest_path[len(PREFIX):].split("/", 1)[0]
        if manifest.get("table") != table_name or not isinstance(manifest.get("files"), list):
            raise RuntimeError(f"unexpected manifest schema: {manifest_path}")
        put_immutable(destination / safe_path(manifest_path), raw)
        item = {
            "path": manifest_path,
            "table": table_name,
            "period": manifest.get("period"),
            "snapshot_id": manifest.get("snapshot_id"),
            "created_at": manifest.get("created_at"),
            "manifest_sha256": sha256(raw),
            "total_row_count": manifest.get("total_row_count"),
            "files": [],
        }
        partition = PurePosixPath(manifest_path).parent
        for spec in manifest["files"]:
            name = spec.get("path")
            if not isinstance(name, str) or PurePosixPath(name).name != name:
                raise RuntimeError(f"invalid file path in {manifest_path}: {name!r}")
            relative = str(partition / name)
            if relative not in tree_blobs:
                raise RuntimeError(f"manifest file is absent from pinned Git tree: {relative}")
            content = curl(f"{RAW_ROOT}/{relative}")
            actual_sha = sha256(content)
            if actual_sha != spec.get("sha256") or len(content) != spec.get("size_bytes"):
                raise RuntimeError(f"manifest SHA-256 or size mismatch: {relative}")
            put_immutable(destination / safe_path(relative), content)
            file_record = {
                "path": relative,
                "sha256": actual_sha,
                "size_bytes": len(content),
                "row_count": spec.get("row_count"),
            }
            item["files"].append(file_record)
            data_files.append(file_record | {"table": table_name})
        manifests.append(item)

    by_table = {}
    for name in sorted(TABLES):
        files = [x for x in data_files if x["table"] == name]
        by_table[name] = {
            "partition_count": sum(m["table"] == name for m in manifests),
            "file_count": len(files),
            "row_count": sum(x["row_count"] for x in files),
            "size_bytes": sum(x["size_bytes"] for x in files),
        }
    created = [m["created_at"] for m in manifests if m["created_at"]]
    inventory = {
        "source": {
            "repository": REPOSITORY,
            "commit": COMMIT,
            "git_tree": GIT_TREE,
            "included_tables": sorted(TABLES),
            "excluded_tables": ["trades (synthetic partition excluded)"],
        },
        "license_attribution": "Data sourced from Polymarket via Pancake (usepancake.com); attribution required; commercial use is not allowed by the dataset license.",
        "snapshot_created_at_range": [min(created, default=None), max(created, default=None)],
        "point_in_time_note": (
            "Do not treat released_at as proof of historical availability. In the downloaded candles, "
            "received_at is later than released_at for 99.8811% of rows and later than observed_at "
            "for 100% of rows; row-level receipt dates expose retrospective ingestion. Validate "
            "point-in-time availability before any leakage-sensitive backtest."
        ),
        "tables": by_table,
        "manifest_count": len(manifests),
        "file_count": len(data_files),
        "total_row_count": sum(x["row_count"] for x in data_files),
        "total_size_bytes": sum(x["size_bytes"] for x in data_files),
        "manifests": manifests,
    }
    (destination / "inventory.json").write_text(json.dumps(inventory, indent=2, sort_keys=True) + "\n")
    return inventory


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, default=Path("work/research-data/pancake"))
    args = parser.parse_args()
    try:
        inventory = download(args.dest)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError, json.JSONDecodeError) as exc:
        print(f"download failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"destination": str(args.dest.resolve()), "tables": inventory["tables"], "files": inventory["file_count"], "rows": inventory["total_row_count"], "bytes": inventory["total_size_bytes"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
