"""DEV002: rebalance the current short notional across paired perpetuals."""
from decimal import Decimal
from pathlib import Path
import sys

if not __package__:  # Support python scripts/baseline_short_student2.py.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paper.common import Problem, dec, fmt
from paper.domain import valuation, walk
from scripts.baseline_common import Plan, Portfolio, projected_delta, run, target_weight


def _filter_adjustments(book: Portfolio, plan: Plan):
    mids = {i: (dec(quote["bids"][0][0]) + dec(quote["asks"][0][0])) / 2
            for i, quote in book.preview_books.items()}
    # Never mix hourly and sampled marks. A missing held book blocks submission
    # in build_report, so keep the hourly estimate for that report and offline runs.
    if not book.quantities.keys() <= mids.keys():
        mids = {}
    preview_equity = book.equity
    if mids:
        # Match execute() from cash in account order, including exits. Adjusting
        # the rounded hourly equity can move a target across a lot boundary.
        prices = {i: fmt(mids[i]) for i in book.quantities}
        preview_equity = dec(valuation(book.state, book.products, prices)["equity"])
    skipped = {}
    has_adjustments = False
    for ident, (action, amount) in plan.goals.items():
        product = book.products[ident]
        if product.get("zero_only") or product.get("delisted"):
            continue
        minimum = dec(product.get("min_notional", "0"))
        if minimum:
            # Even a first-pass hold needs the full execution book for repricing.
            plan.full_depth.add(ident)
        quantity = book.quantities.get(ident, Decimal(0))
        weight = target_weight(amount, book.equity)
        price = mids.get(ident, book.prices.get(ident))
        if price is None and ident in book.buy_references:
            price = dec(book.buy_references[ident])
        if price is None:
            # An offline fixture may lack a reference for a new position.
            notional = abs(amount) if weight else Decimal(0)
        else:
            delta = projected_delta(quantity, preview_equity, weight, price, dec(product["step"]))
            if delta and minimum and ident in mids:
                notional = dec(walk(book.preview_books[ident], delta)["notional"])
            else:
                notional = abs(delta) * price

        if notional and notional >= minimum:
            if ident in mids:
                plan.checked_adjustments[ident] = (price, preview_equity, delta)
            has_adjustments = True
            continue
        if notional < minimum:
            skipped[ident] = {"action": action, "estimated_notional": fmt(notional),
                              "min_notional": fmt(minimum)}
        if quantity and ident in mids:
            plan.hold_basis[ident] = (price, preview_equity)
        plan.goals[ident] = ("hold", quantity * price if quantity else Decimal(0))

    plan.metrics.update(skipped_min_notional_count=len(skipped), skipped_min_notional=skipped)
    if plan.hold_basis:
        plan.metrics["filtered_hold_weight_formula"] = "quantity * preview_midpoint / preview_equity"
    if not has_adjustments and not plan.blockers:
        plan.blockers.append("no_short_adjustments")


def short_plan(book: Portfolio, *, excluded=()) -> Plan:
    universe = book.universe
    scope = {i for i in universe.pairs.values() if i not in excluded and not book.products[i].get("zero_only")}
    plan = Plan(scope)
    size = Decimal(0)
    for ident, quantity in book.quantities.items():
        if not ident.startswith("BINANCE_UM:") or quantity > 0:
            raise Problem("UNEXPECTED_DEV002_POSITION")
        # Include exiting shorts exactly once, before reallocating across the new N.
        size += abs(quantity) * book.prices[ident]
        if ident not in scope:
            plan.goals[ident] = ("exit_unpaired", Decimal(0))
            if ident in universe.uncertain_perps:
                plan.blockers.append(f"verify_missing_alpha_match:{ident}")

    initial = not book.quantities
    if initial:
        size = book.equity
        if not scope:
            plan.blockers.append("no_tradable_perpetuals")
    for ident in scope:
        plan.goals[ident] = ("rebalance_short", -size / len(scope))
    plan.metrics = {
        "S": fmt(size), "initial_from_equity": initial,
        "size_formula": "sum(abs(short_quantity) * mark_close) before rebalance",
        "initial_assumption": "S = E0 when there are no open shorts",
        "weight_formula": "-S / (N * E0)",
    }
    _filter_adjustments(book, plan)
    return plan


if __name__ == "__main__":
    sys.exit(run("DEV002", "student2@example.test", short_plan))
