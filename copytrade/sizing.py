"""Order sizing logic for copy-trading: fixed 5-share entrance, or proportional to the wallet."""
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Optional, Tuple


def calculate_copy_order_size(
    price_bound: Decimal,
    min_order_size: Decimal,
    available_bankroll: Decimal,
    max_spend: Decimal = Decimal("5.00"),
    fixed_shares: Decimal = Decimal("5.00"),
    min_usd: Decimal = Decimal("0"),
    min_order_mode: str = "skip",
) -> Tuple[Decimal, Decimal, str]:
    """Fixed-size copy: ``fixed_shares`` (default 5), never following whale quantity.

    With ``min_order_mode="round_up"``, the order is raised to the venue min and to
    ``min_usd`` (default unused / 0) when 5 shares would cost less than that floor,
    if free cash and ``max_spend`` can pay it. ``min_order_mode="skip"`` keeps the
    historical exactly-``fixed_shares`` behaviour (rejects only when the venue min
    is above that size).
    """
    if price_bound <= Decimal("0") or price_bound >= Decimal("1"):
        return Decimal("0"), Decimal("0"), f"Invalid price bound: {price_bound}"

    shares = fixed_shares
    mode = str(min_order_mode or "skip").lower().replace("-", "_")
    round_up = mode in ("round_up", "roundup")
    rounded = False

    if min_order_size > shares:
        if round_up:
            shares = min_order_size
            rounded = True
        else:
            return (
                Decimal("0"),
                Decimal("0"),
                f"Venue min order size {min_order_size} exceeds fixed copy size {shares}",
            )

    budget = (shares * price_bound).quantize(Decimal(".01"), rounding=ROUND_UP)

    if min_usd and budget < min_usd:
        if round_up:
            need_shares = (min_usd / price_bound).quantize(Decimal(".01"), rounding=ROUND_UP)
            if need_shares < shares:
                need_shares = shares
            shares = need_shares
            budget = (shares * price_bound).quantize(Decimal(".01"), rounding=ROUND_UP)
            rounded = True
        # else: skip mode keeps exactly fixed_shares even when the notional is below min_usd

    if budget > max_spend:
        return (
            Decimal("0"),
            Decimal("0"),
            f"Cost for {shares} shares (${budget}) exceeds max spend ${max_spend}",
        )

    if budget > available_bankroll:
        return (
            Decimal("0"),
            Decimal("0"),
            f"Cost for {shares} shares (${budget}) exceeds available bankroll ${available_bankroll}",
        )

    if rounded:
        return budget, shares, f"Fixed {shares} shares (budget ${budget}), rounded up to min"
    return budget, shares, f"Fixed entrance of exactly {shares} shares (budget ${budget})"



def calculate_prop_copy_order_size(
    price_bound: Decimal,
    min_order_size: Decimal,
    available_cash: Decimal,
    equity: Decimal,
    buy_usd: Decimal,
    nav: Optional[Decimal],
    cap_frac: Decimal = Decimal("0.10"),
    min_shares: Decimal = Decimal("5"),
    min_usd: Decimal = Decimal("1"),
    fallback_shares: Decimal = Decimal("5"),
    fallback_max_spend: Decimal = Decimal("5.00"),
    min_order_mode: str = "skip",
) -> Tuple[Decimal, Decimal, str]:
    """Size a copy as (wallet buy USDC / wallet NAV) * our equity (cash + open at cost).

    Clipped to ``available_cash`` and ``cap_frac`` of equity. When the result is below
    ``min_shares`` (and the venue min) or ``min_usd``, ``min_order_mode="skip"`` (default)
    drops the copy, and ``min_order_mode="round_up"`` raises it to that minimum if free
    cash can pay it. When ``nav`` is missing or not positive, or the wallet buy is not
    positive, falls back to ``calculate_copy_order_size`` (exactly ``fallback_shares``,
    max ``fallback_max_spend``).
    """
    if nav is None or nav <= 0 or buy_usd is None or buy_usd <= 0:
        budget, shares, reason = calculate_copy_order_size(
            price_bound=price_bound,
            min_order_size=min_order_size if min_order_size is not None else min_shares,
            available_bankroll=available_cash,
            max_spend=fallback_max_spend,
            fixed_shares=fallback_shares,
            min_usd=min_usd,
            min_order_mode=min_order_mode,
        )
        why = "NAV unknown" if (nav is None or nav <= 0) else "wallet buy USDC missing"
        return budget, shares, f"{why}; fallback: {reason}"

    if price_bound <= Decimal("0") or price_bound >= Decimal("1"):
        return Decimal("0"), Decimal("0"), f"Invalid price bound: {price_bound}"
    if equity <= 0:
        return Decimal("0"), Decimal("0"), f"Equity is {equity}"

    frac = buy_usd / nav
    want = frac * equity
    cap = cap_frac * equity if cap_frac is not None else want
    capped = want > cap
    if capped:
        want = cap
    spend = want if want <= available_cash else available_cash
    floor_shares = min_shares
    if min_order_size and min_order_size > floor_shares:
        floor_shares = min_order_size
    need = max(min_usd, floor_shares * price_bound)
    mode = str(min_order_mode or "skip").lower().replace("-", "_")
    round_up = mode in ("round_up", "roundup")
    rounded = False
    if spend < need:
        if round_up and available_cash >= need:
            spend = need
            rounded = True
        elif available_cash < need:
            return Decimal("0"), Decimal("0"), (
                f"Cost for {floor_shares} shares (${(floor_shares * price_bound).quantize(Decimal('.01'), rounding=ROUND_UP)}) "
                f"exceeds available cash ${available_cash}"
            )
        else:
            return Decimal("0"), Decimal("0"), (
                f"Sized ${spend.quantize(Decimal('.01'), rounding=ROUND_DOWN)} is below min "
                f"{floor_shares} shares / ${min_usd}"
            )

    shares = (spend / price_bound).quantize(Decimal(".01"), rounding=ROUND_DOWN)
    if shares < floor_shares:
        if round_up and available_cash >= need:
            shares = floor_shares
            rounded = True
        else:
            return Decimal("0"), Decimal("0"), (
                f"Sized {shares} shares is below min {floor_shares} shares / ${min_usd}"
            )
    budget = (shares * price_bound).quantize(Decimal(".01"), rounding=ROUND_UP)
    if budget > available_cash:
        shares = (available_cash / price_bound).quantize(Decimal(".01"), rounding=ROUND_DOWN)
        if shares < floor_shares:
            return Decimal("0"), Decimal("0"), (
                f"Cost for {floor_shares} shares exceeds available cash ${available_cash}"
            )
        budget = (shares * price_bound).quantize(Decimal(".01"), rounding=ROUND_UP)
        if budget > available_cash:
            return Decimal("0"), Decimal("0"), f"Cost ${budget} exceeds available cash ${available_cash}"
    if budget < min_usd:
        if round_up and available_cash >= need:
            shares = floor_shares
            budget = (shares * price_bound).quantize(Decimal(".01"), rounding=ROUND_UP)
            if budget < min_usd:
                # cheap shares: buy enough that the dollar floor is met
                shares = (min_usd / price_bound).quantize(Decimal(".01"), rounding=ROUND_UP)
                budget = (shares * price_bound).quantize(Decimal(".01"), rounding=ROUND_UP)
            if budget > available_cash or shares < floor_shares:
                return Decimal("0"), Decimal("0"), (
                    f"Cost for {floor_shares} shares exceeds available cash ${available_cash}"
                )
            rounded = True
        else:
            return Decimal("0"), Decimal("0"), f"Sized ${budget} is below min {floor_shares} shares / ${min_usd}"
    reason = (
        f"Prop {shares} shares (budget ${budget}) = {frac:.2%} of equity ${equity} "
        f"(wallet buy ${buy_usd} / NAV ${nav})"
    )
    if rounded:
        reason += ", rounded up to min"
    if capped:
        reason += f", capped at {cap_frac:.0%} of equity"
    if not rounded and spend < want:
        reason += ", clipped to free cash"
    return budget, shares, reason
