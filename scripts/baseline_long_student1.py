"""DEV001: buy each new Alpha-only spot once, preserve existing quantities."""
from decimal import Decimal
from pathlib import Path
import sys

if not __package__:  # Support python scripts/baseline_long_student1.py.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paper.common import Problem, dec, fmt
from paper.domain import walk
from scripts.baseline_common import Plan, Portfolio, run

RESIDUAL = "BINANCE_ALPHA:ALPHA_1005USDT:SPOT"
CASH_BUFFER = Decimal("0.10")  # Execution samples a fresh book after preflight.
FALLBACK_FEE_RESERVE = Decimal("0.001")  # Budget only, for fixtures without a fee rule.


def _fee_rate(product):
    rule = product.get("fee_rule")
    if not rule:
        return FALLBACK_FEE_RESERVE
    rate = dec(rule["rate"])
    if not 0 <= rate < 1:
        raise Problem("INVALID_FEE_RULE")
    return rate


def _buy_limits(book, ident, cap):
    """Bound the fillable midpoint notional and its fee-inclusive cost per USDT."""
    # Reserve the fee even when it may be deducted from the received asset.
    factor = 1 + _fee_rate(book.products[ident])
    quote = book.preview_books.get(ident)
    if not quote or not cap:
        return cap, factor
    mid = (dec(quote["asks"][0][0]) + dec(quote["bids"][0][0])) / 2
    trial = walk(quote, cap / mid)
    if not trial["depth_sufficient"]:
        # Never extrapolate the last visible price to unobserved quantity.
        cap = mid * sum(dec(q) for _, q in quote["asks"])
    # Every smaller allocation reaches at most this ask on the sampled book.
    worst_ask = dec(trial["levels"][-1][0])
    return cap, factor * worst_ask / mid


def _exit_notional(book, ident, quantity):
    # The executor sells whole lots before buying. Credit only visible bids.
    step = dec(book.products[ident]["step"])
    sell = (quantity // step) * step
    quote = book.preview_books.get(ident)
    if quote and sell:
        return dec(walk(quote, -sell)["notional"])
    return sell * book.prices[ident]


def long_plan(book: Portfolio, *, excluded=()) -> Plan:
    universe = book.universe
    scope = {i for i in universe.alpha_only if i not in excluded and not book.products[i].get("zero_only")}
    plan = Plan(scope)
    proceeds = net_proceeds = Decimal(0)
    for ident, quantity in book.quantities.items():
        if not ident.startswith("BINANCE_ALPHA:") or quantity < 0:
            raise Problem("UNEXPECTED_DEV001_POSITION")
        if ident in universe.pairs and not (ident == RESIDUAL and ident in universe.symbol_only):
            plan.goals[ident] = ("exit_perpetual_listed", Decimal(0))
            product = book.products[ident]
            if not product.get("zero_only"):
                gross = _exit_notional(book, ident, quantity)
                proceeds += gross
                net_proceeds += gross * (1 - _fee_rate(product))
            if ident == RESIDUAL:
                plan.blockers.append("protected_residual_exit_requires_review")
        else:
            # An unresolved identity cannot be used as evidence of a listing.
            plan.goals[ident] = ("hold", quantity * book.prices[ident])
            if ident == RESIDUAL and ident in universe.symbol_only:
                plan.blockers.append("residual_pair_needs_confirmation")

    new = sorted(scope.difference(book.quantities))
    budget = max(Decimal(0), book.cash + net_proceeds) * (1 - CASH_BUFFER)
    if new:
        cap = min(book.equity / len(scope), budget / len(new))
        caps, factors = zip(*(_buy_limits(book, ident, cap) for ident in new))
        unit = min(min(caps), budget / sum(factors))
        for ident in new:
            plan.goals[ident] = ("buy", unit)
        if not unit:
            plan.blockers.append("insufficient_cash_for_full_new_positions")
    elif not proceeds:
        # Sending a hold-only portfolio can trigger trades when execution midpoints move.
        plan.blockers.append("no_new_or_exiting_positions")
    plan.metrics = {
        "cash": fmt(book.cash), "estimated_exit_proceeds_before_fees": fmt(proceeds),
        "estimated_exit_proceeds_after_fees": fmt(net_proceeds),
        "cash_buffer_rate": fmt(CASH_BUFFER), "new_buy_cost_budget": fmt(budget),
        "new_count": len(new),
        "new_notional_formula": "min(E0 / N, visible_depth_cap, new_buy_cost_budget / sum((1 + fee_rate) * worst_ask / midpoint))",
        "hold_weight_formula": "quantity * alpha_close / E0",
    }
    return plan


if __name__ == "__main__":
    sys.exit(run("DEV001", "student1@example.test", long_plan))
