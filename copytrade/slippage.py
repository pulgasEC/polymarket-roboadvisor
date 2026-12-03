"""Slippage Gate Plus and Volatility Whiplash Safety for copy trading signals."""
from decimal import Decimal, ROUND_DOWN
from typing import Optional, Tuple


def evaluate_slippage_gate(
    whale_price: Decimal,
    current_ask: Decimal,
    tick_size: Decimal,
    max_slippage_ticks: int = 2,
    current_bid: Optional[Decimal] = None,
    max_spread_ticks: int = 3,
    max_downside_drift_ticks: int = 2,
) -> Tuple[bool, Decimal, str]:
    """Evaluate whether current market ask price is within acceptable slippage and volatility bounds.

    Protections:
    1. Upside Slippage Gate: current_ask <= whale_price + (max_slippage_ticks * tick_size)
    2. Max Spread Gate (Whiplash / Illiquidity): current_ask - current_bid <= max_spread_ticks * tick_size
    3. Falling Knife Gate (Downside Drift): current_bid >= whale_price - (max_downside_drift_ticks * tick_size)

    Returns:
        (passed: bool, price_bound: Decimal, reason: str)
    """
    if not (whale_price.is_finite() and current_ask.is_finite() and tick_size.is_finite()):
        return False, Decimal("0"), "Non-finite price or tick size"

    if whale_price <= Decimal("0") or whale_price >= Decimal("1"):
        return False, Decimal("0"), f"Invalid whale price: {whale_price}"

    if current_ask <= Decimal("0") or current_ask >= Decimal("1"):
        return False, Decimal("0"), f"Invalid current ask: {current_ask}"

    if tick_size <= Decimal("0"):
        return False, Decimal("0"), f"Invalid tick size: {tick_size}"

    allowed_slippage = Decimal(str(max_slippage_ticks)) * tick_size
    max_acceptable_price = min(Decimal("0.99"), whale_price + allowed_slippage)

    if current_ask > max_acceptable_price:
        return (
            False,
            Decimal("0"),
            f"Ask {current_ask} exceeds max acceptable {max_acceptable_price} "
            f"(whale {whale_price} + {max_slippage_ticks} ticks of {tick_size})",
        )

    # Volatility Check 1: Max Spread Gate (Whiplash / Illiquid Book)
    if current_bid is not None:
        if not current_bid.is_finite():
            return False, Decimal("0"), "Non-finite bid price"
        if current_bid <= Decimal("0"):
            return False, Decimal("0"), "No active bids in order book (zero liquidity)"

        spread = current_ask - current_bid
        max_allowed_spread = Decimal(str(max_spread_ticks)) * tick_size
        if spread > max_allowed_spread:
            return (
                False,
                Decimal("0"),
                f"Whiplash spread {spread} exceeds max allowed {max_allowed_spread} "
                f"({max_spread_ticks} ticks: ask {current_ask} - bid {current_bid})",
            )

        # Volatility Check 2: Falling Knife Gate (Market dumping below whale entry)
        max_drift = Decimal(str(max_downside_drift_ticks)) * tick_size
        min_acceptable_bid = whale_price - max_drift
        if current_bid < min_acceptable_bid:
            return (
                False,
                Decimal("0"),
                f"Falling knife: bid {current_bid} is below minimum acceptable bid {min_acceptable_bid} "
                f"(whale @ {whale_price}, max downside drift: {max_downside_drift_ticks} ticks)",
            )

    # Floor price bound to tick
    price_bound = (current_ask / tick_size).to_integral_value(rounding=ROUND_DOWN) * tick_size
    if price_bound < tick_size:
        price_bound = tick_size
    if price_bound > max_acceptable_price:
        price_bound = (max_acceptable_price / tick_size).to_integral_value(rounding=ROUND_DOWN) * tick_size

    return True, price_bound, f"Within slippage tolerance (ask {current_ask} <= max {max_acceptable_price})"

