#!/usr/bin/env python3
"""Deploy macOS LaunchAgent plist services for Polymarket Roboadvisor."""

from __future__ import annotations

import argparse
import plistlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LAUNCH_AGENTS_DIR = Path.home() / "Library/LaunchAgents"
LOG_DIR = Path.home() / "Library/Logs/polymarket-roboadvisor"
APP_DIR = Path.home() / "Library/Application Support/polymarket-roboadvisor"
VENV_PYTHON = ROOT / ".venv.nosync/bin/python"
if not VENV_PYTHON.exists():
    VENV_PYTHON = ROOT / ".venv/bin/python"


def _venv_python() -> Path:
    # Keep a path inside the virtualenv so pyvenv.cfg is honored.
    # Do not resolve() through to the framework interpreter.
    if VENV_PYTHON.exists():
        return VENV_PYTHON
    return Path(sys.executable)


def write_wrapper(name: str, python_args: list[str]) -> Path:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    python_bin = _venv_python()
    script = APP_DIR / name
    quoted = " ".join(f'"{a}"' if " " in a else a for a in python_args)
    script.write_text(
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        f'cd "{ROOT}"\n'
        'export PATH="/usr/bin:/bin:/usr/sbin:/sbin"\n'
        f'export VIRTUAL_ENV="{python_bin.parent.parent}"\n'
        "export PYTHONDONTWRITEBYTECODE=1\n"
        "export PYDANTIC_DISABLE_PLUGINS=1\n"
        f'exec "{python_bin}" {quoted}\n'
    )
    script.chmod(0o755)
    return script


def build_plist(label: str, script: Path, log_base: str) -> dict:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    return {
        "Label": label,
        "ProgramArguments": ["/bin/bash", str(script)],
        "WorkingDirectory": str(APP_DIR),
        "StandardOutPath": str(LOG_DIR / f"{log_base}.out"),
        "StandardErrorPath": str(LOG_DIR / f"{log_base}.err"),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
    }


def write_plist(path: Path, data: dict) -> None:
    with path.open("wb") as f:
        plistlib.dump(data, f)


def deploy(load: bool = False) -> None:
    LAUNCH_AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    main_script = write_wrapper("launch-roboadvisor.sh", ["main.py", "--scorer", "router", "--execute"])
    ops_script = write_wrapper("launch-ops.sh", ["-m", "ops", "--db", "advisor.sqlite", "--log-file", str(LOG_DIR / "ops.log")])
    shadow_script = write_wrapper(
        "launch-shadow.sh",
        ["main.py", "--scorer", "router", "--shadow", "--shadow-bankroll", "500", "--database", "advisor.shadow.sqlite"],
    )
    services = [
        ("com.polymarket-roboadvisor", main_script, "roboadvisor"),
        ("com.polymarket-roboadvisor.ops", ops_script, "ops"),
        ("com.polymarket-roboadvisor.shadow", shadow_script, "shadow"),
    ]
    for label, script, log_base in services:
        data = build_plist(label, script, log_base)
        target = LAUNCH_AGENTS_DIR / f"{label}.plist"
        write_plist(target, data)
        example = ROOT / "launchd" / f"{label}.plist.example"
        example.parent.mkdir(parents=True, exist_ok=True)
        write_plist(example, data)
        print(f"Generated {target}")
        if load:
            uid = subprocess.check_output(["id", "-u"], text=True).strip()
            subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], capture_output=True)
            import time as _time; _time.sleep(2)
            res = subprocess.run(
                ["launchctl", "bootstrap", f"gui/{uid}", str(target)],
                capture_output=True,
                text=True,
            )
            if res.returncode == 0:
                print(f"Loaded {label}")
            else:
                print(f"launchctl bootstrap failed for {label}: {res.stderr.strip()}")
    print("LaunchAgent setup complete.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Deploy LaunchAgents for roboadvisor")
    parser.add_argument("--load", action="store_true", help="Load services via launchctl bootstrap")
    args = parser.parse_args()
    deploy(load=args.load)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
