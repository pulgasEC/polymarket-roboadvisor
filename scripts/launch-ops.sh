#!/bin/bash
set -euo pipefail
cd /Users/crimsonprof/Code/polymarket-roboadvisor
export PATH="/usr/bin:/bin:/usr/sbin:/sbin"
export VIRTUAL_ENV="/Users/crimsonprof/Code/polymarket-roboadvisor/.venv.nosync"
export PYTHONDONTWRITEBYTECODE=1
export PYDANTIC_DISABLE_PLUGINS=1
exec "/Users/crimsonprof/Code/polymarket-roboadvisor/.venv.nosync/bin/python" -m ops --db advisor.sqlite --log-file /Users/crimsonprof/Library/Logs/polymarket-roboadvisor/ops.log
