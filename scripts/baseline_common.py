"""Shared, one-shot v3 client and portfolio-to-signal translation."""
import argparse
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN
import json
import os
from pathlib import Path
import re
import sys

from paper.common import Problem, dec, decimal_context, fmt, iso, timestamp
from paper.domain import target_quantity, valuation
from paper.protocol import parse

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "https://43.246.198.211"
WEIGHT_UNIT = Decimal("0.000000000001")
SIGNAL_FIELDS = (
    "schema_version", "account_id", "account_mode", "strategy_id", "strategy_version",
    "rule_version", "data_snapshot_id", "universe_version", "data_cutoff_at",
)


@dataclass
class Universe:
    alpha_only: set[str] = field(default_factory=set)
    pairs: dict[str, str] = field(default_factory=dict)
    symbol_only: set[str] = field(default_factory=set)
    unknown: dict[str, str] = field(default_factory=dict)
    uncertain_perps: set[str] = field(default_factory=set)


def classify(products):
    """The contract already filters TRADING USDT spot and USDT-margined perpetuals."""
    result = Universe()
    perpetuals = {}
    aliases = {}
    owners = defaultdict(set)
    for ident, product in products.items():
        if product.get("delisted"):
            continue
        asset = product["base_asset"].upper()
        if product["market"] == "um":
            if product.get("raw_rules", {}).get("underlyingType") == "INDEX":
                continue
            if asset in perpetuals:
                raise Problem("DUPLICATE_UM_ASSET")
            # zero_only prevents an order. It does not undo the listing.
            perpetuals[asset] = ident
            continue
        if product["market"] != "alpha":
            raise Problem("UNKNOWN_MARKET")
        identity = product.get("alpha_identity") or {}
        cex = (identity.get("cex_asset") or "").strip().upper()
        symbol = (identity.get("symbol") or "").strip().upper()
        if (identity.get("alpha_id") != product["base_asset"] or not identity.get("chain_id")
                or not identity.get("contract_address") or not (cex or symbol)):
            result.unknown[ident] = "missing_alpha_identity"
        aliases[ident] = (cex, symbol)
        for name in {cex, symbol} - {""}:
            owners[name].add(ident)

    # A multiplier prefix alone does not establish token identity or denomination.
    scaled = defaultdict(set)
    for asset, perp in perpetuals.items():
        match = re.fullmatch(r"(?:10{2,}|1[MK])(.+)", asset)
        if match:
            scaled[match[1]].add(perp)
    for ident, (cex, symbol) in aliases.items():
        names = {cex, symbol} - {""}
        hits = names.intersection(perpetuals)
        if ident in result.unknown or len(hits) > 1 or any(len(owners[name]) > 1 for name in names):
            result.unknown.setdefault(ident, "ambiguous_symbol")
            result.uncertain_perps.update(perpetuals[name] for name in hits)
            if not names:
                result.uncertain_perps.update(perpetuals.values())
        elif hits:
            name = hits.pop()
            result.pairs[ident] = perpetuals[name]
            if name != cex or not products[ident]["alpha_identity"].get("listed_cex"):
                result.symbol_only.add(ident)
        elif names.intersection(scaled):
            result.unknown[ident] = "possible_multiplier"
        else:
            result.alpha_only.add(ident)
        if ident in result.unknown:
            for name in names.intersection(scaled):
                result.uncertain_perps.update(scaled[name])
    return result


@dataclass
class Portfolio:
    products: dict
    universe: Universe
    quantities: dict[str, Decimal]
    prices: dict[str, Decimal]
    equity: Decimal
    cash: Decimal
    preview_books: dict[str, dict] = field(default_factory=dict)


@dataclass
class Plan:
    scope: set[str]
    # Signed target notional in USDT, before the protocol's 12-place rounding.
    goals: dict[str, tuple[str, Decimal]] = field(default_factory=dict)
    metrics: dict = field(default_factory=dict)
    blockers: list[str] = field(default_factory=list)


def portfolio(contract, summary, data):
    cutoff = timestamp(contract["data_cutoff_at"])
    if (data["latest_snapshot_id"] != contract["data_snapshot_id"]
            or summary["valuation_at"] != contract["data_cutoff_at"]
            or summary["last_sequence"] != contract["last_sequence"]):
        raise Problem("SNAPSHOT_OR_SEQUENCE_CHANGED")
    if summary["valuation_stale"] or not summary["valuation"] or summary.get("missing_valuations"):
        raise Problem("VALUATION_UNAVAILABLE")
    products = {p["id"]: p for p in contract["instruments"]}
    markets = {p["market"] for p in products.values() if not p.get("delisted")}
    if (set(contract["enabled_markets"]) != {"alpha", "um"} or markets != {"alpha", "um"}
            or len(products) != len(contract["instruments"])):
        raise Problem("INCOMPLETE_OR_DUPLICATE_UNIVERSE")
    state = summary["state"]
    quantities = {i: q for i, row in state["positions"].items() if (q := dec(row["quantity"]))}
    if not quantities.keys() <= products.keys():
        raise Problem("HELD_PRODUCT_MISSING_FROM_CONTRACT")
    quotes = {p["id"]: p for p in data["instruments"]}
    prices = {}
    for ident in quantities:
        quote = quotes.get(ident, {})
        if quote.get("last_cutoff_ms") != cutoff or not quote.get("latest_reference_price"):
            raise Problem("HELD_PRICE_MISSING_OR_WRONG_HOUR")
        prices[ident] = dec(quote["latest_reference_price"])
        if prices[ident] <= 0:
            raise Problem("INVALID_PRICE")
    equity = dec(summary["valuation"]["equity"])
    if equity <= 0:
        raise Problem("INVALID_EQUITY")
    if not any(products[i].get("delisted") for i in quantities):
        check = valuation(state, products, {i: fmt(p) for i, p in prices.items()})
        if dec(check["equity"]) != equity:
            raise Problem("INCONSISTENT_ACCOUNT_VALUATION")
    return Portfolio(products, classify(products), quantities, prices, equity, dec(state["cash"]))


def targets(book, plan):
    rows, details = [], {}
    for ident, product in sorted(book.products.items()):
        quantity = book.quantities.get(ident, Decimal(0))
        action, amount = plan.goals.get(ident, ("zero", Decimal(0)))
        if quantity and ident not in plan.goals:
            raise Problem("UNPLANNED_POSITION")
        if product.get("delisted") or product.get("zero_only"):
            if quantity:
                plan.blockers.append(f"held_product_not_ready:{ident}")
            action, amount = "required_zero", Decimal(0)
        # Never round a held integral lot down by one step at the reference price.
        rounding = ROUND_CEILING if action == "hold" else ROUND_DOWN
        weight = (amount / book.equity).quantize(WEIGHT_UNIT, rounding=rounding)
        if amount and not weight:
            raise Problem("WEIGHT_BELOW_PROTOCOL_PRECISION")
        rows.append({"instrument_id": ident, "weight": fmt(weight)})
        if amount or quantity:
            details[ident] = {"action": action, "quantity": fmt(quantity),
                              "target_notional": fmt(amount.quantize(WEIGHT_UNIT))}
            if quantity:
                details[ident].update(reference_price=fmt(book.prices[ident]),
                                      current_notional=fmt(quantity * book.prices[ident]))
            if action == "hold":
                step = dec(product["step"])
                projected = target_quantity(book.equity, weight, book.prices[ident], step)
                lots = ((projected - quantity) / step).to_integral_value(rounding=ROUND_DOWN)
                details[ident]["estimated_delta_at_reference"] = fmt(lots * step)
                if lots:
                    plan.blockers.append(f"hold_rounding_changes_lots:{ident}")
    return rows, details


def screen_books(products, *, new_buys=()) -> tuple[dict[str, dict], dict[str, str]]:
    """Recheck only rejected quotes after the first pass, using anonymous public data."""
    from paper.market import Binance

    if not products:
        return {}, {}
    market = Binance()
    books = {}

    def check(ids):
        rejected = {}
        for ident in ids:
            try:
                # Use execution depth for new spot buys, still one request per valid book.
                limit = 1000 if ident in new_buys else 5
                books[ident] = market.book(products[ident], limit=limit)
            except Problem as exc:
                if exc.code not in {"CROSSED_BOOK", "EMPTY_BOOK", "INVALID_BOOK", "STALE_BOOK"}:
                    # Network and rate-limit errors cannot justify concentrating the portfolio.
                    raise
                rejected[ident] = exc.code
        return rejected

    with market.client:
        first_failures = check(sorted(products))
        rejected = check(first_failures)
    return books, rejected


@decimal_context
def build_report(account, email, strategy, contract, summary, data, *, preflight=False):
    if (contract["account_id"] != account or summary["account_id"] != account
            or summary["email"] != email):
        raise Problem("WRONG_STUDENT")
    now = timestamp(data["server_time"])
    age = now - timestamp(contract["data_cutoff_at"])
    if (not 0 <= age <= 1000 * contract["max_research_age_seconds"]
            or now < timestamp(contract["snapshot_published_at"])):
        raise Problem("INVALID_SNAPSHOT_TIME")
    book = portfolio(contract, summary, data)
    plan = strategy(book)
    if preflight:
        book.preview_books, rejected = screen_books({
            i: p for i, p in book.products.items()
            if i in plan.goals and not p.get("zero_only") and not p.get("delisted")
        }, new_buys={i for i, (action, _) in plan.goals.items() if action == "buy"})
        skipped = {i: reason for i, reason in rejected.items() if i not in book.quantities}
        plan = strategy(book, excluded=skipped.keys())
        plan.metrics["skipped_books"] = skipped
        # Even a zero target requires a valid execution quote for an existing position.
        for ident in sorted(rejected.keys() & book.quantities.keys()):
            plan.blockers.append(f"held_book_unavailable:{ident}:{rejected[ident]}")
    if not contract["intake"] or not summary["intake"]:
        plan.blockers.append("intake_closed")
    if now < timestamp(contract["next_allowed_at"]):
        plan.blockers.append("before_next_allowed_at")
    rows, details = targets(book, plan)
    sequence = contract["last_sequence"] + 1
    expiry = now + 1000 * min(600, contract["max_validity_seconds"])
    body = {key: contract[key] for key in SIGNAL_FIELDS}
    body.update(signal_id=f"baseline-{account}-{sequence}-{now}", sequence=sequence,
                generated_at=iso(now), valid_from=iso(now), expires_at=iso(expiry),
                status="target", targets=rows)
    parse(json.dumps(body))
    u = book.universe
    return {
        "account_id": account, "submitted": False, "next_allowed_at": contract["next_allowed_at"],
        "E0": fmt(book.equity), "equity_source": "summary.valuation.equity",
        "N": len(plan.scope), "scope": sorted(plan.scope), **plan.metrics,
        "mapping": {"basis": "alpha_identity.cex_asset or unique symbol vs um.base_asset",
                    "pairs": u.pairs, "symbol_only": sorted(u.symbol_only), "unresolved": u.unknown,
                    "zero_only": sorted(i for i, p in book.products.items() if p.get("zero_only"))},
        "positions_and_targets": details, "blockers": plan.blockers, "signal": body,
    }


def fixture_inputs(path, account):
    fixture = json.loads(path.read_text(encoding="utf-8"))
    summary = fixture["accounts"][account]
    contract = fixture["contract"] | {k: summary[k] for k in ("account_id", "last_sequence", "intake")}
    return contract, summary, fixture["data"]


def credential(account, email):
    key = os.environ.get(f"BASELINE_{account}_KEY")
    if not key:
        path = Path(os.environ.get("BASELINE_CREDENTIALS", ROOT / "private/server-debug-login.json"))
        if not path.is_file():
            raise Problem("MISSING_PLATFORM_CREDENTIAL")
        records = json.loads(path.read_text(encoding="utf-8"))["credentials"]
        keys = [r["key"] for r in records if r.get("account_id") == account
                and r.get("email") == email and r.get("role") == "student"]
        if len(keys) != 1:
            raise Problem("MISSING_OR_DUPLICATE_STUDENT")
        key = keys[0]
    if not isinstance(key, str) or not key or not key.isascii() or not key.isprintable() or " " in key:
        raise Problem("INVALID_PLATFORM_CREDENTIAL")
    return key


def platform_report(client, account, email, strategy, live):
    def get(path):
        return client.get("/api/v3/" + path).raise_for_status().json()

    user = get("me")
    if user["role"] != "student" or user["account_id"] != account or user["email"] != email:
        raise Problem("WRONG_STUDENT")
    prefix = f"accounts/{account}/"
    contract = get(prefix + "signal-contract")
    summary = get(prefix + "summary")
    data = get("data/summary")
    report = build_report(account, email, strategy, contract, summary, data,
                          preflight=not contract.get("synthetic"))
    if live and not report["blockers"]:
        latest = get(prefix + "summary")
        fields = ("last_sequence", "version", "valuation_at", "valuation", "valuation_stale", "intake")
        if any(latest[k] != summary[k] for k in fields):
            report["blockers"].append("account_changed")
        else:
            result = client.post("/api/v3/signals", json=report["signal"]).raise_for_status()
            report.update(submitted=True, http_status=result.status_code)
    return report


def run(account, email, strategy):
    parser = argparse.ArgumentParser(description=f"{account} 单轮 baseline，默认只预览", allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="仅生成完整目标，不提交")
    mode.add_argument("--live", action="store_true", help="向模拟平台提交一次信号，会改变账户持仓")
    parser.add_argument("--fixture", type=Path, help="离线模拟输入，仅允许 dry-run")
    args = parser.parse_args()
    if args.fixture and args.live:
        parser.error("离线数据禁止提交")
    try:
        if args.fixture:
            report = build_report(account, email, strategy, *fixture_inputs(args.fixture, account))
        else:
            key = credential(account, email)
            import httpx
            try:
                with httpx.Client(base_url=ORIGIN, trust_env=False, timeout=30,
                                  headers={"Authorization": "Bearer " + key}) as client:
                    report = platform_report(client, account, email, strategy, args.live)
            except httpx.HTTPStatusError as exc:
                raise Problem(f"PLATFORM_HTTP_{exc.response.status_code}") from None
            except httpx.HTTPError:
                raise Problem("PLATFORM_CONNECTION_ERROR") from None
    except (Problem, OSError, ValueError, ArithmeticError, KeyError, AttributeError, TypeError, ImportError) as exc:
        # Neither credential file contents, HTTP headers nor raw server errors belong in logs.
        code = exc.code if isinstance(exc, Problem) else "INVALID_INPUT_OR_ENVIRONMENT"
        print(json.dumps({"account_id": account, "error": code}), file=sys.stderr)
        return 1
    report.update(dry_run=not args.live, source="fixture" if args.fixture else "platform")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(args.live and not report["submitted"])
