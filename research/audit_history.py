"""Audit reconstructed archive timestamps and price coverage from saved files."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd


def audit(root: Path) -> dict:
    tables = {}
    for name in ("candles_1d", "resolutions"):
        files = sorted((root / "datasets/v1/polymarket" / name).rglob("*.parquet"))
        if not files:
            raise ValueError(f"Missing {name} files")
        columns = ["market_id", "received_at", "released_at", "observed_at" if name == "candles_1d" else "resolved_at"]
        if name == "candles_1d":
            columns += ["instrument_id", "open", "high", "low", "close", "volume"]
        frame = pd.concat([pd.read_parquet(path, columns=columns) for path in files], ignore_index=True)
        event_column = "observed_at" if name == "candles_1d" else "resolved_at"
        missing = frame[columns[:4]].isna().any(axis=1)
        item = {
            "partitions": len(files), "rows": len(frame),
            "unique_markets": int(frame.market_id.nunique()),
            "missing_identity_or_timestamps": int(missing.sum()),
            "received_after_released_rows": int((frame.received_at > frame.released_at).sum()),
            "received_after_event_rows": int((frame.received_at > frame[event_column]).sum()),
            "release_after_event_rows": int((frame.released_at > frame[event_column]).sum()),
            "max_receive_release_gap_seconds": int((frame.received_at - frame.released_at).max()),
            "event_time_range": [pd.to_datetime(frame[event_column].min(), unit="s", utc=True).isoformat(),
                                 pd.to_datetime(frame[event_column].max(), unit="s", utc=True).isoformat()],
        }
        if name == "candles_1d":
            prices = frame[["open", "high", "low", "close"]].to_numpy(float)
            item.update({
                "unique_instruments": int(frame.instrument_id.nunique()),
                "invalid_price_rows": int((~np.isfinite(prices).all(axis=1) | (prices < 0).any(axis=1) | (prices > 1).any(axis=1)).sum()),
                "flat_ohlc_rows": int((frame.open.eq(frame.close) & frame.high.eq(frame.close) & frame.low.eq(frame.close)).sum()),
                "missing_volume_rows": int(frame.volume.isna().sum()),
                "zero_volume_rows": int(frame.volume.eq(0).sum()),
                "duplicate_instrument_event_rows": int(frame.duplicated(["instrument_id", "observed_at"]).sum()),
            })
        tables[name] = item
    return {
        "source_root": str(root.resolve()), "tables": tables,
        "interpretation": "Backdated release times do not prove contemporaneous receipt. Flat OHLC does not independently establish intraday range or liquidity.",
        "attribution": "Data sourced from Polymarket via Pancake (usepancake.com)",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("work/research-data/pancake"))
    args = parser.parse_args()
    result = audit(args.root)
    (args.root / "temporal-audit.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
