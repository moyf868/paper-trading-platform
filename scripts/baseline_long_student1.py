"""DEV001: buy each new Alpha-only spot once, preserve existing quantities."""
from decimal import Decimal
from pathlib import Path
import sys

if not __package__:  # Support python scripts/baseline_long_student1.py.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paper.common import Problem, dec, fmt
from paper.domain import walk
from scripts.baseline_common import Plan, Portfolio, projected_delta, run, target_weight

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


def _midpoint(quote):
    return (dec(quote["asks"][0][0]) + dec(quote["bids"][0][0])) / 2


def _buy_limits(book, ident, cap):
    """Bound the fillable midpoint notional and its fee-inclusive cost per USDT."""
    # Reserve the fee even when it may be deducted from the received asset.
    factor = 1 + _fee_rate(book.products[ident])
    quote = book.preview_books.get(ident)
    if not quote or not cap:
        return cap, factor
    mid = _midpoint(quote)
    trial = walk(quote, cap / mid)
    if not trial["depth_sufficient"]:
        # Never extrapolate the last visible price to unobserved quantity.
        cap = mid * sum(dec(q) for _, q in quote["asks"])
    # Every smaller allocation reaches at most this ask on the sampled book.
    worst_ask = dec(trial["levels"][-1][0])
    return cap, factor * worst_ask / mid


def _notional(book, ident, delta, price):
    quote = book.preview_books.get(ident)
    if quote and delta:
        return dec(walk(quote, delta)["notional"])
    return abs(delta) * price


def long_plan(book: Portfolio, *, excluded=()) -> Plan:
    universe = book.universe
    scope = {i for i in universe.alpha_only if i not in excluded and not book.products[i].get("zero_only")}
    plan = Plan(scope)
    # Execution marks every spot holding at the sampled midpoint before
    # converting any weight to lots. Revalue the whole account, including exits.
    mids = {i: _midpoint(quote) for i, quote in book.preview_books.items()}
    preview_equity = book.equity + sum(q * (mids[i] - book.prices[i])
                                      for i, q in book.quantities.items() if i in mids)
    # Legacy offline fixtures lack this field. The live contract includes it
    # for every tradable product, including explicit zero minimums.
    minimums = {i: dec(book.products[i]["min_notional"]) for i in scope | book.quantities.keys()
                if "min_notional" in book.products[i]}
    skipped = {}

    def below_minimum(ident, action, notional):
        minimum = minimums.get(ident, 0)
        if notional >= minimum:
            return False
        skipped[ident] = {"action": action, "estimated_notional": fmt(notional),
                          "min_notional": fmt(minimum)}
        return True

    proceeds = net_proceeds = Decimal(0)
    for ident, quantity in book.quantities.items():
        if not ident.startswith("BINANCE_ALPHA:") or quantity < 0:
            raise Problem("UNEXPECTED_DEV001_POSITION")
        product = book.products[ident]
        price = book.prices[ident]
        if ident in universe.pairs and not (ident == RESIDUAL and ident in universe.symbol_only):
            if ident == RESIDUAL:
                plan.blockers.append("protected_residual_exit_requires_review")
            plan.goals[ident] = ("exit_perpetual_listed", Decimal(0))
            if product.get("zero_only"):
                continue
            if minimums.get(ident):
                plan.full_depth.add(ident)
            step = dec(product["step"])
            sell = (quantity // step) * step
            gross = _notional(book, ident, -sell, price)
            if not below_minimum(ident, "exit_perpetual_listed", gross):
                proceeds += gross
                net_proceeds += gross * (1 - _fee_rate(product))
                continue
        else:
            # An unresolved identity cannot be used as evidence of a listing.
            if ident == RESIDUAL and ident in universe.symbol_only:
                plan.blockers.append("residual_pair_needs_confirmation")
            if ident in mids and minimums.get(ident):
                # A close-based hold can itself create a small order at the new midpoint.
                weight = target_weight(quantity * price, book.equity, hold=True)
                delta = projected_delta(quantity, preview_equity, weight, mids[ident], dec(product["step"]))
                if delta:
                    below_minimum(ident, "hold", _notional(book, ident, delta, price))
        if ident in skipped and ident in mids:
            price = mids[ident]
            plan.hold_basis[ident] = (price, preview_equity)
        plan.goals[ident] = ("hold", quantity * price)

    def skip_buy(ident, amount):
        weight = target_weight(amount, book.equity)
        price = mids.get(ident)
        if price is None and ident in book.buy_references:
            price = dec(book.buy_references[ident])
        if price is None:
            return below_minimum(ident, "buy", amount) or not weight
        delta = projected_delta(Decimal(0), preview_equity, weight, price, dec(book.products[ident]["step"]))
        if not minimums.get(ident):
            # Even with a zero minimum, an executable buy requires at least one lot.
            return not delta
        return below_minimum(ident, "buy", _notional(book, ident, delta, price))

    new = sorted(scope.difference(book.quantities))
    plan.full_depth.update(new)
    budget = max(Decimal(0), book.cash + net_proceeds) * (1 - CASH_BUFFER)
    buy_count = 0
    if new:
        cap = min(book.equity / len(scope), budget / len(new))
        limits = {}
        for ident in new:
            # Keep candidates in the first pass so preflight can reprice them.
            plan.goals[ident] = ("buy", Decimal(0))
            limit, factor = _buy_limits(book, ident, cap)
            # A thin book below its own minimum must not cap all other buys.
            if cap and not skip_buy(ident, limit):
                limits[ident] = (limit, factor)
        if limits:
            caps, factors = zip(*limits.values())
            unit = min(min(caps), budget / sum(factors))
            for ident, (limit, _) in limits.items():
                if unit < limit and skip_buy(ident, unit):
                    continue
                plan.goals[ident] = ("buy", unit)
                buy_count += 1
    if not buy_count and not proceeds:
        # Sending a hold-only portfolio can trigger trades when execution midpoints move.
        plan.blockers.append("insufficient_cash_for_full_new_positions" if new and not budget
                             else "no_new_or_exiting_positions")
    plan.metrics = {
        "cash": fmt(book.cash), "estimated_exit_proceeds_before_fees": fmt(proceeds),
        "estimated_exit_proceeds_after_fees": fmt(net_proceeds),
        "cash_buffer_rate": fmt(CASH_BUFFER), "new_buy_cost_budget": fmt(budget),
        "new_count": buy_count,
        "new_notional_formula": "min(E0 / N, visible_depth_cap, new_buy_cost_budget / sum((1 + fee_rate) * worst_ask / midpoint))",
        "hold_weight_formula": "quantity * alpha_close / E0",
    }
    if minimums:
        plan.metrics.update(skipped_min_notional_count=len(skipped), skipped_min_notional=skipped)
        plan.metrics["new_notional_formula"] = (
            "min(E0 / N, new_buy_cost_budget / initial_new_count, visible_depth_cap, "
            "new_buy_cost_budget / sum((1 + fee_rate) * worst_ask / midpoint))"
        )
        plan.metrics["initial_new_count"] = len(new)
    if plan.hold_basis:
        plan.metrics["filtered_hold_weight_formula"] = "quantity * preview_midpoint / preview_equity"
    return plan


if __name__ == "__main__":
    sys.exit(run("DEV001", "student1@example.test", long_plan))
