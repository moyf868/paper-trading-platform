"""DEV002: rebalance the current short notional across paired perpetuals."""
from decimal import Decimal
from pathlib import Path
import sys

if not __package__:  # Support python scripts/baseline_short_student2.py.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paper.common import Problem, fmt
from scripts.baseline_common import Plan, Portfolio, run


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
    return plan


if __name__ == "__main__":
    sys.exit(run("DEV002", "student2@example.test", short_plan))
