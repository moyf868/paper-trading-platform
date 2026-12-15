"""Pure Decimal calculations; no I/O or hidden global balances."""
from copy import deepcopy
from decimal import Decimal, ROUND_DOWN
from .common import Problem, dec, fmt, decimal_context

ZERO = Decimal(0)


@decimal_context
def target_quantity(equity, weight, reference, step):
    if equity <= 0 or reference <= 0 or step <= 0:
        raise Problem("INVALID_EQUITY_OR_RULE")
    return (equity * weight / reference / step).to_integral_value(rounding=ROUND_DOWN) * step


def validate_book(book):
    if not book.get("source_update_id"):
        raise Problem("MISSING_UPDATE_ID", 503)
    for name, increasing in (("asks", True), ("bids", False)):
        rows = book.get(name)
        if not rows:
            raise Problem("EMPTY_BOOK", 503)
        previous = None
        for price, quantity in rows:
            p, q = dec(price), dec(quantity)
            if p <= 0 or q <= 0 or (previous is not None and (p <= previous if increasing else p >= previous)):
                raise Problem("INVALID_BOOK", 503)
            previous = p
    if dec(book["bids"][0][0]) >= dec(book["asks"][0][0]):
        raise Problem("CROSSED_BOOK", 503)


@decimal_context
def walk(book, delta, consumed=None):
    """Return original prefix plus trial allocations, even for zero-fill failures."""
    validate_book(book)
    consumed = consumed or {}
    side = "asks" if delta > 0 else "bids"
    remaining = abs(delta)
    levels, allocations = [], []
    notional = ZERO
    for price, original in book[side]:
        prior = dec(consumed.get(price, "0"))
        available = max(ZERO, dec(original) - prior)
        take = min(available, remaining)
        levels.append([price, original])
        allocations.append({"price": price, "prior_consumed": fmt(prior), "trial_quantity": fmt(take)})
        notional += dec(price) * take
        remaining -= take
        if remaining == 0:
            break
    reference = (dec(book["asks"][0][0]) + dec(book["bids"][0][0])) / 2
    full = remaining == 0
    average = notional / abs(delta) if full and delta else None
    return {"side": side, "levels": levels, "allocations": allocations,
            "observed_level_count": len(book[side]), "requested_quantity": fmt(abs(delta)),
            "best_bid": book["bids"][0][0], "best_ask": book["asks"][0][0],
            "reference": fmt(reference), "depth_sufficient": full,
            "notional": fmt(notional), "average": fmt(average) if average else None,
            "slippage_bps": fmt((average / reference - 1) * (1 if delta > 0 else -1) * 10000) if average else None}


@decimal_context
def trade(state, instrument, delta, price, fee_rule):
    """Atomic proposed new state. Alpha can charge received base; perp charges USDT."""
    if not delta:
        raise Problem("ZERO_ORDER")
    rate = dec(fee_rule["rate"])
    if rate < 0 or rate >= 1 or not fee_rule.get("source") or not fee_rule.get("version"):
        raise Problem("INVALID_FEE_RULE", 503)
    out = deepcopy(state)
    ident, market = instrument["id"], instrument["market"]
    old = out["positions"].get(ident, {"quantity": "0", "average": None})
    q = dec(old["quantity"])
    avg = dec(old["average"]) if q else ZERO
    cash = dec(out["cash"])
    gross = abs(delta) * price
    realized = ZERO
    fee_asset, fee_amount = "USDT", gross * rate
    fee_usdt = fee_amount
    effective_delta = delta
    if market == "alpha":
        if q + delta < 0:
            raise Problem("INSUFFICIENT_ASSET")
        if fee_rule["charge"] == "received" and delta > 0:
            fee_asset, fee_amount = instrument["base_asset"], delta * rate
            fee_usdt = fee_amount * price
            effective_delta = delta - fee_amount
            cash -= delta * price
        elif fee_rule["charge"] in ("received", "quote"):
            cash -= delta * price + fee_amount
        else:
            raise Problem("UNSUPPORTED_FEE_ASSET", 503)
        if cash < 0 and delta > 0:
            raise Problem("INSUFFICIENT_FUNDS")
        newq = q + effective_delta
        if delta > 0:
            newavg = (q * avg + effective_delta * price) / newq
        else:
            realized = -delta * (price - avg)
            newavg = avg
    else:
        if fee_rule["charge"] != "quote":
            raise Problem("UNSUPPORTED_FEE_ASSET", 503)
        newq = q + delta
        if q == 0 or q * delta > 0:
            newavg = (abs(q) * avg + abs(delta) * price) / abs(newq)
        else:
            closed = min(abs(q), abs(delta))
            realized = (1 if q > 0 else -1) * closed * (price - avg)
            newavg = price if newq * q < 0 else avg
        cash += realized - fee_amount
    out["cash"] = fmt(cash)
    out["positions"][ident] = {"quantity": fmt(newq), "average": fmt(newavg) if newq else None}
    out["realized"] = fmt(dec(out["realized"]) + realized)
    out["fees"] = fmt(dec(out["fees"]) + fee_usdt)
    return out, {"quantity": fmt(delta), "net_quantity_change": fmt(effective_delta), "price": fmt(price),
                 "realized": fmt(realized), "fee_asset": fee_asset, "fee_amount": fmt(fee_amount),
                 "fee_usdt": fmt(fee_usdt), "fee_version": fee_rule["version"]}


@decimal_context
def valuation(state, instruments, prices):
    equity, unrealized = dec(state["cash"]), ZERO
    for ident, position in state["positions"].items():
        q = dec(position["quantity"])
        if not q:
            continue
        if ident not in prices:
            raise Problem("MISSING_VALUATION", 503, instrument_id=ident)
        price, average = dec(prices[ident]), dec(position["average"])
        unrealized += q * (price - average)
        equity += q * price if instruments[ident]["market"] == "alpha" else q * (price - average)
    return {"equity": fmt(equity), "unrealized": fmt(unrealized),
            "net_pnl": fmt(equity - dec(state["initial_cash"]))}


@decimal_context
def funding_amount(quantity_before, mark, rate):
    return -quantity_before * mark * rate


@decimal_context
def collateral_value(usd_value, tiers):
    """Progressive ordinary PM collateral tiers; caller must validate identity/version."""
    if usd_value <= 0:
        return usd_value
    total, cursor = ZERO, ZERO
    for tier in tiers:
        floor, cap, ratio = dec(tier["tierFloor"]), dec(tier["tierCap"]), dec(tier["collateralRate"])
        if floor != cursor or cap <= floor or not ZERO <= ratio <= 1:
            raise Problem("INVALID_COLLATERAL_TIERS", 503)
        total += max(ZERO, min(usd_value, cap) - floor) * ratio
        cursor = cap
        if usd_value <= cap:
            return total
    raise Problem("MISSING_COLLATERAL_TIER", 503)
