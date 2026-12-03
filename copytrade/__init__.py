"""Copy-trading engine package: signal tracking, slippage gating, sizing, and dual-exit execution."""
from copytrade.models import Signal, WhaleTarget
from copytrade.sizing import calculate_copy_order_size
from copytrade.slippage import evaluate_slippage_gate
from copytrade.tracker import CopyTradeTracker, describe_targets, select_copy_targets
from copytrade.executor import process_copy_signals, get_available_copy_bankroll

__all__ = [
    "CopyTradeTracker",
    "select_copy_targets",
    "describe_targets",
    "Signal",
    "WhaleTarget",
    "evaluate_slippage_gate",
    "calculate_copy_order_size",
    "process_copy_signals",
    "get_available_copy_bankroll",
]
