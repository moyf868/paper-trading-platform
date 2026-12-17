"""Offline baseline checks using fixtures, mocked HTTP and isolated sandbox execution."""
import json
from collections import Counter
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from paper.common import Problem, dec, timestamp
from paper.data_center import DataCenter
from paper.domain import target_quantity, trade
from paper.protocol import parse, validate_new
from paper.market import Binance
from paper.service import initial_state
from paper.storage import Account, Snapshot
from scripts.baseline_common import build_report, fixture_inputs, platform_report, run, targets
from scripts.baseline_long_student1 import RESIDUAL, long_plan
from scripts.baseline_short_student2 import short_plan

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "qa/baseline-fixture.json"
BLUE = "BINANCE_UM:BLUEUSDT:PERP"
RED = "BINANCE_UM:REDUSDT:PERP"
OLD = "BINANCE_UM:OLDUSDT:PERP"
JADE = "BINANCE_ALPHA:ALPHA_2001USDT:SPOT"
PINK = "BINANCE_ALPHA:ALPHA_2002USDT:SPOT"
AZURE = "BINANCE_ALPHA:ALPHA_2003USDT:SPOT"


def report(inputs):
    contract, summary, data = inputs
    strategy = long_plan if contract["account_id"] == "DEV001" else short_plan
    return build_report(contract["account_id"], summary["email"], strategy, contract, summary, data)


def weights(result):
    return {r["instrument_id"]: r["weight"] for r in result["signal"]["targets"]}


@pytest.mark.parametrize("account,side,student,flags", [
    ("DEV001", "long", 1, []), ("DEV002", "short", 2, ["--dry-run"]),
])
def test_entrypoints_reproduce_evidence_and_pass_v3(account, side, student, flags):
    script = ROOT / f"scripts/baseline_{side}_student{student}.py"
    raw = subprocess.check_output([sys.executable, "-B", script, "--fixture", FIXTURE, *flags])
    result = json.loads(raw)
    assert result == json.loads((ROOT / f"qa/baseline-{side}-dry-run.json").read_text("utf-8"))
    assert result["dry_run"] and not result["submitted"] and not result["blockers"]
    contract, summary, data = fixture_inputs(FIXTURE, account)
    body, _ = parse(json.dumps(result["signal"]))
    assert body["sequence"] == summary["last_sequence"] + 1
    assert len(body["targets"]) == len(contract["instruments"])
    snapshot = SimpleNamespace(universe_version=contract["universe_version"],
                               cutoff_ms=timestamp(contract["data_cutoff_at"]),
                               published_ms=timestamp(contract["snapshot_published_at"]),
                               data={"instruments": {i["id"]: i for i in contract["instruments"]}})
    student_account = SimpleNamespace(state=summary["state"], sequence=summary["last_sequence"])
    validate_new(body, student_account, snapshot, snapshot, timestamp(data["server_time"]))


@pytest.mark.parametrize("blocked", [False, True])
def test_platform_cli_only_reads_and_does_not_log_credentials(monkeypatch, capsys, blocked):
    contract, summary, data = fixture_inputs(FIXTURE, "DEV002")
    if blocked:
        contract.update(intake=False, next_allowed_at="2026-12-15T17:05:09.000Z")
        summary["intake"] = False
    marker = uuid4().hex
    email = summary["email"]
    responses = {
        "/api/v3/me": {"account_id": "DEV002", "email": email, "role": "student"},
        "/api/v3/accounts/DEV002/signal-contract": contract,
        "/api/v3/accounts/DEV002/summary": summary,
        "/api/v3/data/summary": data,
    }

    def handle(request):
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer " + marker
        return httpx.Response(200, json=responses.pop(request.url.path))

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setenv("BASELINE_DEV002_KEY", marker)
    monkeypatch.setattr(sys, "argv", ["baseline_short_student2.py"])
    assert run("DEV002", email, short_plan) == 0
    out, err = capsys.readouterr()
    assert marker not in out + err
    result = json.loads(out)
    assert not responses and result["dry_run"] and not result["submitted"]
    assert result["blockers"] == (["intake_closed", "before_next_allowed_at"] if blocked else [])


def scripted_market(monkeypatch, attempts, *, post_status=202):
    """Serve a new set of responses on each contract read, with no real sleep or I/O."""
    waits, calls = [], Counter()
    monkeypatch.setattr("scripts.baseline_common.time", SimpleNamespace(sleep=waits.append))
    prefix = "/api/v3/accounts/DEV001/"

    def handle(request):
        path = request.url.path.removeprefix(prefix).removeprefix("/api/v3/")
        calls[path] += 1
        if path == "me":
            return httpx.Response(200, json={"account_id": "DEV001", "role": "student", "email": "student1@example.test"})
        if path == "signals":
            assert request.method == "POST"
            return httpx.Response(post_status, json={"code": "RESEARCH_NOT_READY"} if post_status != 202 else {})
        assert request.method == "GET"
        item = attempts[calls["signal-contract"] - 1]
        if isinstance(item, dict):
            assert path == "signal-contract"
            return httpx.Response(503, json=item)
        contract, summary, data = item
        return httpx.Response(200, json={"signal-contract": contract, "summary": summary, "data/summary": data}[path])

    client = httpx.Client(transport=httpx.MockTransport(handle), base_url="https://platform.test")
    return client, waits, calls


@pytest.mark.parametrize("reason", [
    "price", "hour", "missing_valuation", "research_ready", "old_snapshot", "503", "live_snapshot",
])
def test_market_retries_with_fresh_inputs_before_one_submission(monkeypatch, capsys, reason):
    initial = fixture_inputs(FIXTURE, "DEV001")
    contract, summary, data = initial
    if reason == "price":
        data["instruments"][0]["latest_reference_price"] = None
    elif reason == "hour":
        data["instruments"][0]["last_cutoff_ms"] -= 3600000
    elif reason == "missing_valuation":
        summary.update(missing_valuations=[AZURE], valuation=None, valuation_stale=True)
    elif reason == "research_ready":
        data["research_ready"] = False
    elif reason == "old_snapshot":
        # At :05 the previous snapshot can be valid and internally consistent.
        data["server_time"] = "2026-12-15T18:05:00.000Z"
    elif reason == "503":
        initial = {"code": "RESEARCH_NOT_READY"}
    elif reason == "live_snapshot":
        initial = {"code": "LIVE_INPUTS_NOT_READY", "blockers": ["RESEARCH_SNAPSHOT_MISSING_OR_STALE"]}
    failures = 4 if reason in ("old_snapshot", "live_snapshot") else 1
    fresh = fixture_inputs(FIXTURE, "DEV001")
    fresh[0]["data_snapshot_id"] = fresh[2]["latest_snapshot_id"] = "new-snapshot"
    fresh[0]["last_sequence"] = fresh[1]["last_sequence"] = 10
    fresh[0]["data_cutoff_at"] = fresh[1]["valuation_at"] = "2026-12-15T18:00:00.000Z"
    fresh[0]["snapshot_published_at"] = "2026-12-15T18:05:13.000Z"
    fresh[2]["server_time"] = "2026-12-15T18:09:00.000Z" if failures == 4 else "2026-12-15T18:06:00.000Z"
    for quote in fresh[2]["instruments"]:
        quote["last_cutoff_ms"] += 3600000

    client, waits, calls = scripted_market(monkeypatch, [initial] * failures + [fresh])
    with client:
        result = platform_report(client, "DEV001", summary["email"], long_plan, True)
    assert result["submitted"] and result["signal"]["data_snapshot_id"] == "new-snapshot"
    assert result["signal"]["sequence"] == 11 and result["signal"]["generated_at"] == fresh[2]["server_time"]
    assert waits == [60] * failures and calls["me"] == calls["signals"] == 1
    assert calls["signal-contract"] == failures + 1
    assert calls["summary"] - 1 == calls["data/summary"] == (1 if isinstance(initial, dict) else failures + 1)
    *retries, ready = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert [event["attempt"] for event in retries] == list(range(1, failures + 1))
    assert all(event["event"] == "market_retry" and event["wait_seconds"] == 60 for event in retries)
    assert ready["event"] == "market_ready" and ready["attempt"] == failures + 1
    assert ready["data_cutoff_at"] == fresh[0]["data_cutoff_at"]
    assert ready["snapshot_published_at"] == fresh[0]["snapshot_published_at"]


@pytest.mark.parametrize("code,contract_error", [
    ("HELD_PRICE_MISSING_OR_WRONG_HOUR", None),
    ("RESEARCH_NOT_READY", {"code": "RESEARCH_NOT_READY"}),
    ("RESEARCH_NOT_READY", {"error": "LIVE_INPUTS_NOT_READY", "blockers": ["RESEARCH_SNAPSHOT_MISSING_OR_STALE"]}),
])
def test_market_exhaustion_reports_one_cli_error_after_five_attempts(monkeypatch, capsys, code, contract_error):
    inputs = fixture_inputs(FIXTURE, "DEV001")
    inputs[2]["instruments"][0]["last_cutoff_ms"] -= 3600000
    client, waits, calls = scripted_market(monkeypatch, [contract_error or inputs] * 5)
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
    monkeypatch.setenv("BASELINE_DEV001_KEY", uuid4().hex)
    monkeypatch.setattr(sys, "argv", ["baseline_long_student1.py", "--dry-run"])
    assert run("DEV001", inputs[1]["email"], long_plan) == 1
    assert waits == [60] * 4 and calls["signal-contract"] == 5 and calls["signals"] == 0
    assert calls["summary"] == calls["data/summary"] == (0 if contract_error else 5)
    out, err = capsys.readouterr()
    assert not out
    *events, error = [json.loads(line) for line in err.splitlines()]
    assert [event["attempt"] for event in events] == [1, 2, 3, 4, 5]
    assert [event["wait_seconds"] for event in events] == [60, 60, 60, 60, 0]
    assert all("error" not in event for event in events)
    assert events[-1]["event"] == "market_exhausted"
    assert error == {"account_id": "DEV001", "error": code}


@pytest.mark.parametrize("failure", ["sequence", "valuation", "future", "unrelated_503", "unverified_inputs", "post"])
def test_market_retry_does_not_repeat_hard_errors_or_post(monkeypatch, failure):
    inputs = fixture_inputs(FIXTURE, "DEV001")
    if failure == "sequence":
        inputs[1]["last_sequence"] += 1
        inputs[2]["research_ready"] = False
    elif failure == "valuation":
        inputs[1]["valuation"]["equity"] = "111"
    elif failure == "future":
        inputs[0]["snapshot_published_at"] = "2026-12-15T17:05:13.000Z"
    elif failure == "unrelated_503":
        inputs = {"code": "SERVICE_STOPPED"}
    elif failure == "unverified_inputs":
        inputs = {"code": "LIVE_INPUTS_NOT_READY", "blockers": ["NO_PRODUCT_WITH_VERIFIED_INPUTS"]}
    client, waits, calls = scripted_market(monkeypatch, [inputs], post_status=503)
    expected = httpx.HTTPStatusError if failure in ("unrelated_503", "unverified_inputs", "post") else Problem
    with client, pytest.raises(expected):
        platform_report(client, "DEV001", "student1@example.test", long_plan, True)
    assert not waits and calls["signal-contract"] == 1 and calls["signals"] == (failure == "post")


def mock_platform(monkeypatch, inputs, depth, *, live=False):
    contract, summary, data = inputs
    contract["synthetic"] = data["synthetic"] = False
    account, email = summary["account_id"], summary["email"]
    strategy = long_plan if account == "DEV001" else short_plan
    responses = {
        "/api/v3/me": {"account_id": account, "email": email, "role": "student"},
        f"/api/v3/accounts/{account}/signal-contract": contract,
        f"/api/v3/accounts/{account}/summary": summary,
        "/api/v3/data/summary": data,
    }
    posts = []

    def platform(request):
        if request.method == "POST":
            assert live and request.url.path == "/api/v3/signals"
            posts.append(json.loads(request.content))
            return httpx.Response(202)
        return httpx.Response(200, json=responses[request.url.path])

    market = Binance(transport=httpx.MockTransport(depth))
    monkeypatch.setattr("paper.market.Binance", lambda: market)
    monkeypatch.setattr("paper.market.time", SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    with httpx.Client(transport=httpx.MockTransport(platform), base_url="https://platform.test",
                      headers={"Authorization": "Bearer " + uuid4().hex}) as client:
        result = platform_report(client, account, email, strategy, live)
    assert posts == ([result["signal"]] if result["submitted"] else [])
    return result


# These five levels cover only 0.05 units. Pricing the rest at 11.45 with a
# 1% buffer used to give ~8629 USDT of targets and five failures at 12.
THIN_ASKS = [["10.01", "0.01"], ["10.5", "0.01"], ["11", "0.01"], ["11.3", "0.01"], ["11.45", "0.01"]]


@pytest.mark.parametrize("charge,preview,execution", [
    pytest.param("quote", [["10.01", "200"]], None, id="liquid"),
    pytest.param("received", [["10.01", "0.1"], ["12.8", "200"]], None, id="thin-first-ask"),
    pytest.param("quote", THIN_ASKS + [["11.5", "200"]], THIN_ASKS + [["12", "200"]], id="thin-five"),
    pytest.param("received", THIN_ASKS + [["13.5", "200"]], THIN_ASKS + [["14.5", "200"]], id="deeper-gap"),
])
def test_large_long_batch_covers_fees_and_book_depth_before_atomic_commit(env, monkeypatch, charge, preview, execution):
    service, clock, _, users = env
    student = users["student1@example.test"]
    fee = {"rate": "0.002", "charge": charge, "source": "fixture://fees", "version": "test"}
    clock.advance(1)
    with service.db.transaction() as db:
        snapshot = service.latest(db)
        templates = {p["market"]: p for p in snapshot.data["instruments"].values()}
        alpha, perp = templates["alpha"], templates["um"]
        products = {perp["id"]: perp}
        for index in range(135):
            asset = f"ALPHA_{index}"
            ident = f"BINANCE_ALPHA:{asset}USDT:SPOT"
            identity = {"alpha_id": asset, "chain_id": "56", "contract_address": f"fixture-{index}",
                        "symbol": f"TOKEN{index}"}
            products[ident] = dict(alpha, id=ident, base_asset=asset, symbol=asset + "USDT",
                                   step="0.000001", alpha_identity=identity, fee_rule=fee)
        db.add(Snapshot(id="long-batch", universe_version="long-batch", cutoff_ms=snapshot.cutoff_ms,
                        published_ms=clock(), data={"instruments": products, "prices": dict.fromkeys(products, "10")}))

    crossed = {f"ALPHA_{i}USDT" for i in range(132, 135)}

    def depth(request):
        bid = "10.01" if request.url.params["symbol"] in crossed else "9.99"
        asks = preview[:int(request.url.params["limit"])]
        return httpx.Response(200, json={"code": "000000", "data": {
            "lastUpdateId": 1, "bids": [[bid, "200"]], "asks": asks}})

    original_book = service.market.book
    monkeypatch.setattr(service.market, "book", lambda product: dict(original_book(product), asks=execution or preview))
    monkeypatch.setattr(service.market, "fee", lambda product: product["fee_rule"])
    inputs = (service.contract(student, "DEV001"), service.summary(student, "DEV001"),
              DataCenter(service).summary(student))
    result = mock_platform(monkeypatch, inputs, depth)
    assert not result["submitted"] and not result["blockers"]
    assert result["N"] == result["new_count"] == 132 and len(result["skipped_books"]) == 3
    w = weights(result)
    assert set(w) == set(products) and all(w[i] == "0" for i in products.keys() - set(result["scope"]))
    assert len({w[i] for i in result["scope"]}) == 1
    assert result["new_buy_cost_budget"] == "9000"
    # Here the initial per-token cap reaches the final ask of each preview.
    notional = 10000 * sum(dec(weight) for weight in w.values())
    reserved = notional * dec(preview[-1][0]) / 10 * (1 + dec(fee["rate"]))
    assert 0 <= dec("9000") - reserved < dec("0.00001")

    signal = result["signal"]
    assert service.submit(student, json.dumps(signal))[1] == 202
    assert service.run_once()
    detail = service.detail(student, "DEV001", signal["signal_id"])
    assert detail["status"] == "completed", Counter(o["result"]["failure"] for o in detail["orders"])
    assert len(detail["orders"]) == 132
    assert all(order["status"] == "completed" for order in detail["orders"])
    state = service.summary(student, "DEV001")["state"]
    assert len(state["positions"]) == 132 and dec(state["fees"]) > 0
    if execution:
        assert 0 < dec(state["cash"]) < dec("1000")  # Repricing consumed part of the reserve.
    else:
        assert dec("1000") <= dec(state["cash"]) < dec("1100")


@pytest.mark.parametrize("live", [False, True])
def test_long_rechecks_only_rejected_books_and_reweights_complete_signal(monkeypatch, live):
    inputs = fixture_inputs(FIXTURE, "DEV001")
    inputs[1]["state"].update(positions={}, cash="110")
    calls = []

    def depth(request):
        assert request.method == "GET" and "Authorization" not in request.headers
        assert request.url.path.endswith("/fullDepth") and request.url.params["limit"] == "1000"
        symbol = request.url.params["symbol"]
        ident = f"BINANCE_ALPHA:{symbol}:SPOT"
        crossed = ident == JADE or (ident == RESIDUAL and ident not in calls)
        calls.append(ident)
        return httpx.Response(200, json={"code": "000000", "data": {
            "lastUpdateId": len(calls), "bids": [["11" if crossed else "9", "100"]], "asks": [["10", "100"]]}})

    result = mock_platform(monkeypatch, inputs, depth, live=live)
    assert calls == [RESIDUAL, JADE, PINK, RESIDUAL, JADE]
    assert result["submitted"] is live and not result["blockers"]
    assert result["skipped_books"] == {JADE: "CROSSED_BOOK"}
    assert result["N"] == result["new_count"] == 2 and result["scope"] == [RESIDUAL, PINK]
    w = weights(result)
    assert set(w) == {p["id"] for p in inputs[0]["instruments"]}
    assert w[JADE] == "0" and w[RESIDUAL] == w[PINK]
    # Both accepted books have midpoint 9.5 and ask 10, including the retried one.
    cost = 2 * dec(w[PINK]) * dec("110") * 10 / dec("9.5") * dec("1.001")
    assert 0 <= dec("99") - cost < dec("0.000000001")


def test_long_exclusion_changes_new_buys_without_rebalancing_held_lots(monkeypatch):
    inputs = fixture_inputs(FIXTURE, "DEV001")
    before = report(inputs)
    monkeypatch.setattr("scripts.baseline_common.screen_books", lambda products, *, full_depth: ({}, {JADE: "CROSSED_BOOK"}))
    result = build_report("DEV001", inputs[1]["email"], long_plan, *inputs, preflight=True)
    assert not result["blockers"] and result["N"] == 2 and result["new_count"] == 1
    assert weights(result)[RESIDUAL] == weights(before)[RESIDUAL]
    assert weights(result)[JADE] == "0" and weights(result)[PINK] == "0.5"
    assert result["positions_and_targets"][AZURE]["action"] == "exit_perpetual_listed"


def test_long_filters_small_exit_hold_drift_and_thin_buy_but_submits_other_buy(monkeypatch):
    inputs = fixture_inputs(FIXTURE, "DEV001")
    products = {p["id"]: p for p in inputs[0]["instruments"]}
    for ident in (JADE, PINK, AZURE):
        products[ident]["min_notional"] = "5"
    products[RESIDUAL]["min_notional"] = "1"

    def depth(request):
        ident = f'BINANCE_ALPHA:{request.url.params["symbol"]}:SPOT'
        bid, ask = ("0.0100", "0.0102") if ident == RESIDUAL else ("0.99", "1.01")
        size = "0.25" if ident == JADE else "5000"
        return httpx.Response(200, json={"lastUpdateId": 1, "bids": [[bid, "5000"]], "asks": [[ask, size]]})

    result = mock_platform(monkeypatch, inputs, depth, live=True)
    assert result["submitted"] and not result["blockers"] and result["new_count"] == 1
    assert result["skipped_min_notional_count"] == 3
    skipped = result["skipped_min_notional"]
    assert skipped[AZURE] == {"action": "exit_perpetual_listed", "estimated_notional": "4.95", "min_notional": "5"}
    assert skipped[JADE]["action"] == "buy" and dec(skipped[JADE]["estimated_notional"]) < 5
    assert skipped[RESIDUAL]["action"] == "hold" and 0 < dec(skipped[RESIDUAL]["estimated_notional"]) < 1
    assert result["estimated_exit_proceeds_before_fees"] == result["estimated_exit_proceeds_after_fees"] == "0"
    assert dec(result["new_buy_cost_budget"]) == dec(result["cash"]) * dec("0.9")
    w = weights(result)
    assert w[JADE] == "0" and dec(w[PINK]) > dec("0.3") and set(w) == set(products)
    # The preflight midpoint moved. The executor revalues *both* holdings before sizing.
    equity = dec("110") + dec("2343.422306") * dec("0.0001")
    for ident, mid in [(RESIDUAL, "0.0101"), (AZURE, "1")]:
        item = result["positions_and_targets"][ident]
        assert item["action"] == "hold" and item["estimated_delta_at_reference"] == "0"
        quantity = dec(inputs[1]["state"]["positions"][ident]["quantity"])
        assert abs(target_quantity(equity, dec(w[ident]), dec(mid), dec("0.01")) - quantity) < dec("0.01")


@pytest.mark.parametrize("bid,expected_post", [("0.99", False), ("1", True)])
def test_long_only_submits_exit_at_or_above_contract_minimum(monkeypatch, bid, expected_post):
    inputs = fixture_inputs(FIXTURE, "DEV001")
    inputs[1]["state"]["cash"] = "5"
    inputs[1]["valuation"]["equity"] = "33.43422306"
    for product in inputs[0]["instruments"]:
        if product["id"] in (AZURE, JADE, PINK):
            product["min_notional"] = "5"

    def depth(request):
        ident = f'BINANCE_ALPHA:{request.url.params["symbol"]}:SPOT'
        prices = {RESIDUAL: ("0.0099", "0.0101"), AZURE: (bid, "1.01")}
        buy, sell = prices.get(ident, ("0.99", "1.01"))
        return httpx.Response(200, json={"lastUpdateId": 1, "bids": [[buy, "5000"]], "asks": [[sell, "5000"]]})

    result = mock_platform(monkeypatch, inputs, depth, live=True)
    assert result["submitted"] is expected_post
    assert result["new_count"] == 0 and weights(result)[JADE] == weights(result)[PINK] == "0"
    if expected_post:
        assert result["skipped_min_notional_count"] == 2 and not result["blockers"]
        assert weights(result)[AZURE] == "0" and result["estimated_exit_proceeds_before_fees"] == "5"
    else:
        assert result["skipped_min_notional_count"] == 3 and dec(weights(result)[AZURE]) > 0
        assert result["blockers"] == ["no_new_or_exiting_positions"]


@pytest.mark.parametrize("minimum,jade_prices,other_order", [
    pytest.param("0", ("2.99", "3.01"), None, id="zero-minimum"),
    pytest.param(None, ("2.99", "3.01"), None, id="missing-minimum"),
    # The 2.25 cap buys exactly one lot before the weight is rounded down.
    pytest.param("0", ("2.24", "2.26"), None, id="weight-rounding"),
    # The fee-inclusive budget reduces the final allocation below one lot.
    pytest.param("0", ("2.23", "2.25"), "buy", id="keep-other-buy"),
    pytest.param(None, ("4.99", "5.01"), "exit", id="keep-exit"),
])
def test_long_skips_zero_lot_buy_and_keeps_other_orders(monkeypatch, minimum, jade_prices, other_order):
    inputs = fixture_inputs(FIXTURE, "DEV001")
    inputs[1]["state"]["cash"] = "5"
    inputs[1]["valuation"]["equity"] = "33.43422306"
    products = {p["id"]: p for p in inputs[0]["instruments"]}
    products[JADE]["step"] = "1"
    if minimum is not None:
        products[JADE]["min_notional"] = minimum
    products[PINK]["min_notional"] = "0" if other_order == "buy" else "5"
    products[AZURE]["min_notional"] = "0" if other_order == "exit" else "5"

    def depth(request):
        ident = f'BINANCE_ALPHA:{request.url.params["symbol"]}:SPOT'
        prices = {RESIDUAL: ("0.0099", "0.0101"), JADE: jade_prices}
        bid, ask = prices.get(ident, ("0.99", "1.01"))
        return httpx.Response(200, json={"lastUpdateId": 1, "bids": [[bid, "5000"]], "asks": [[ask, "5000"]]})

    result = mock_platform(monkeypatch, inputs, depth, live=True)
    w = weights(result)
    assert w[JADE] == "0" and JADE not in result["skipped_min_notional"]
    assert result["skipped_min_notional_count"] == (2 if other_order is None else 1)
    assert result["new_count"] == (1 if other_order == "buy" else 0)
    assert (dec(w[PINK]) > 0) == (other_order == "buy")
    assert (w[AZURE] == "0") == (other_order == "exit")
    assert result["submitted"] is (other_order is not None)
    assert result["blockers"] == ([] if other_order else ["no_new_or_exiting_positions"])


def test_long_uses_lot_rounded_notional_and_per_product_threshold_offline():
    inputs = fixture_inputs(FIXTURE, "DEV001")
    products = {p["id"]: p for p in inputs[0]["instruments"]}
    products[JADE].update(step="1", min_notional="36.5")
    products[PINK].update(step="1", min_notional="36")
    products[AZURE]["min_notional"] = "5.01"
    result = report(inputs)
    assert not result["blockers"] and result["skipped_min_notional_count"] == 2
    assert result["skipped_min_notional"][JADE]["estimated_notional"] == "36"
    assert weights(result)[JADE] == "0" and dec(weights(result)[PINK]) > 0
    assert result["positions_and_targets"][AZURE]["action"] == "hold"
    assert result["positions_and_targets"][AZURE]["estimated_delta_at_reference"] == "0"


def test_long_exit_reaches_beyond_five_bids_before_minimum_check(monkeypatch):
    inputs = fixture_inputs(FIXTURE, "DEV001")
    products = {p["id"]: p for p in inputs[0]["instruments"]}
    # The first pass sees a 5 USDT close-based exit, below the minimum.
    products[AZURE]["min_notional"] = "6"

    def depth(request):
        ident = f'BINANCE_ALPHA:{request.url.params["symbol"]}:SPOT'
        limit = int(request.url.params["limit"])
        if ident == AZURE:
            assert limit == 1000
            bids = [[p, "0.1"] for p in ("1.5", "1.49", "1.48", "1.47", "1.46")] + [["1.45", "10"]]
            asks = [["1.51", "100"]]
        elif ident == RESIDUAL:
            assert limit == 5
            bids, asks = [["0.0099", "5000"]], [["0.0101", "5000"]]
        else:
            bids, asks = [["1", "100"]], [["1.01", "100"]]
        return httpx.Response(200, json={"lastUpdateId": 1, "bids": bids[:limit], "asks": asks})

    result = mock_platform(monkeypatch, inputs, depth, live=True)
    assert result["submitted"] and result["skipped_min_notional_count"] == 0
    assert weights(result)[AZURE] == "0" and result["estimated_exit_proceeds_before_fees"] == "7.265"


def short_levels(symbol):
    mid = {"BLUEUSDT": 31, "REDUSDT": 30, "OLDUSDT": 34}[symbol]
    return {"asks": [[str(mid + 1), "100"]], "bids": [[str(mid - 1), "100"]]}


def short_depth(request, levels=short_levels):
    return httpx.Response(200, json={"lastUpdateId": 1, **levels(request.url.params["symbol"])})


@pytest.mark.parametrize("keep", [None, BLUE, RED, OLD], ids=["hold-all", "reduce", "open", "exit"])
def test_short_holds_small_orders_and_submits_only_eligible_changes(monkeypatch, keep):
    inputs = fixture_inputs(FIXTURE, "DEV002")
    products = {p["id"]: p for p in inputs[0]["instruments"]}
    # Both held marks move, so execution equity is 110 - 2 * 1 - 1 * 4 = 104.
    # After rounding the weight and target lots, buy 0.628 BLUE, sell 1.418 RED, buy 1 OLD.
    estimates = {BLUE: "20.096", RED: "41.122", OLD: "35"}
    minimums = {BLUE: "20.1", RED: "41.13", OLD: "35.01"}
    if keep:
        minimums[keep] = estimates[keep]
    for ident, minimum in minimums.items():
        products[ident]["min_notional"] = minimum

    result = mock_platform(monkeypatch, inputs, short_depth, live=True)
    assert result["submitted"] is (keep is not None)
    assert result["blockers"] == ([] if keep else ["no_short_adjustments"])
    assert result["S"] == "90" and result["N"] == 2 and result["E0"] == "110"
    w = weights(result)
    assert set(w) == set(products)
    assert result["skipped_min_notional_count"] == (2 if keep else 3)
    assert result["skipped_min_notional"] == {
        i: {"action": "exit_unpaired" if i == OLD else "rebalance_short",
            "estimated_notional": value, "min_notional": minimums[i]}
        for i, value in estimates.items() if i != keep
    }
    if keep:
        assert w[keep] == ("0" if keep == OLD else "-0.40909090909")
    if keep != RED:
        assert w[RED] == "0"
    for ident, mid, quantity in [(BLUE, "31", "-2"), (OLD, "34", "-1")]:
        if ident != keep:
            item = result["positions_and_targets"][ident]
            assert item["action"] == "hold" and item["estimated_delta_at_reference"] == "0"
            assert item["reference_price"] == mid and item["reference_equity"] == "104"
            assert target_quantity(dec("104"), dec(w[ident]), dec(mid), dec("0.001")) == dec(quantity)


def test_short_blocks_change_to_approved_lots_before_submission(monkeypatch):
    def changed_targets(book, plan):
        # Simulate a change to an eligible exit after the notional check.
        plan.goals[OLD] = ("exit_unpaired", dec("-10"))
        return targets(book, plan)

    monkeypatch.setattr("scripts.baseline_common.targets", changed_targets)
    result = mock_platform(monkeypatch, fixture_inputs(FIXTURE, "DEV002"), short_depth, live=True)
    assert not result["submitted"] and result["blockers"] == [f"adjustment_delta_changed:{OLD}"]


def execute_short_batch(env, monkeypatch, inputs, levels):
    """Submit the unmodified mock POST body to the sandbox with identical depth."""
    service, clock, _, users = env
    student = users["student2@example.test"]
    contract, summary, data = inputs
    products = {p["id"]: p for p in contract["instruments"]}
    prices = {p["id"]: p["latest_reference_price"] for p in data["instruments"]}
    for product in products.values():
        if product["market"] == "um":
            product.update(min_qty=product["step"], max_qty="1000")
    clock.advance(1)
    with service.db.transaction() as db:
        account = db.get(Account, "DEV002")
        account.state = account.state | summary["state"]
        db.add(Snapshot(id="short-batch", universe_version="short-batch", cutoff_ms=service.latest(db).cutoff_ms,
                        published_ms=clock(), data={"instruments": products, "prices": prices,
                                                    "datasets": dict.fromkeys(products, {})}))

    original_book = service.market.book
    monkeypatch.setattr(service.market, "book", lambda p: original_book(p) | levels(p["symbol"]))
    inputs = (service.contract(student, "DEV002"), service.summary(student, "DEV002"),
              DataCenter(service).summary(student))
    result = mock_platform(monkeypatch, inputs, lambda request: short_depth(request, levels), live=True)
    assert result["submitted"] and not result["blockers"], (result["blockers"], result["skipped_min_notional"])
    signal = result["signal"]
    assert service.submit(student, json.dumps(signal))[1] == 202
    assert service.run_once()
    detail = service.detail(student, "DEV002", signal["signal_id"])
    assert detail["status"] == "completed", {
        o["instrument_id"]: (o["result"].get("requested_quantity"), o["result"].get("failure"))
        for o in detail["orders"]
    }
    return result, detail


def test_short_filtered_targets_match_sandbox_execution(env, monkeypatch):
    inputs = fixture_inputs(FIXTURE, "DEV002")
    products = {p["id"]: p for p in inputs[0]["instruments"]}
    for ident, minimum in [(BLUE, "20.1"), (RED, "41.122"), (OLD, "35")]:
        products[ident]["min_notional"] = minimum
    result, detail = execute_short_batch(env, monkeypatch, inputs, short_levels)
    assert result["skipped_min_notional_count"] == 1
    assert {o["instrument_id"]: o["status"] for o in detail["orders"]} == {
        BLUE: "no_change", RED: "completed", OLD: "completed",
    }
    service, _, _, users = env
    positions = service.summary(users["student2@example.test"], "DEV002")["state"]["positions"]
    assert {i: p["quantity"] for i, p in positions.items()} == {BLUE: "-2", RED: "-1.418", OLD: "0"}


def short_boundary_batch(env, monkeypatch, *, cash, blue_lots, blue_close, blue_step, other):
    # Reproduce the stored 60-digit average from two fills, without rounding it in the fixture.
    inputs = fixture_inputs(FIXTURE, "DEV002")
    contract, summary, data = inputs
    products = {p["id"]: p for p in contract["instruments"]}
    for ident in (BLUE, RED, OLD):
        products[ident]["min_notional"] = "5"
    products[BLUE]["step"] = blue_step
    state = initial_state()
    fee = env[0].market.fee(products[BLUE])
    for quantity, price in zip(blue_lots, ("150", "151"), strict=True):
        state, _ = trade(state, products[BLUE], dec(quantity), dec(price), fee)
    ident, quantity, price = other
    state["positions"][ident] = {"quantity": quantity, "average": price}
    state["cash"] = cash
    summary["state"] = state
    mids = {BLUE: "151.5", RED: "30", ident: price}
    quotes = {p["id"]: p for p in data["instruments"]}
    for instrument, close in (mids | {BLUE: blue_close}).items():
        quotes[instrument]["latest_reference_price"] = close

    def levels(symbol):
        mid = dec(mids[f"BINANCE_UM:{symbol}:PERP"])
        return {"bids": [[str(mid - dec("0.01")), "1000"]], "asks": [[str(mid + dec("0.01")), "1000"]]}

    return execute_short_batch(env, monkeypatch, inputs, levels)


def test_short_boundary_hold_does_not_buy_back_one_lot(env, monkeypatch):
    result, detail = short_boundary_batch(
        env, monkeypatch, cash="10020.5", blue_lots=("-5", "-28"), blue_close="151.4",
        blue_step="0.001", other=(OLD, "-10", "501"))
    assert (result["S"], result["E0"], result["N"]) == ("10006.2", "10002.3", 2)
    assert result["skipped_min_notional"][BLUE]["estimated_notional"] == "1.81788"
    hold = result["positions_and_targets"][BLUE]
    assert hold["action"] == "hold" and hold["estimated_delta_at_reference"] == "0"
    assert hold["reference_equity"] == detail["plan"]["equity"]
    assert weights(result)[BLUE] == "-0.500000000001"
    assert {o["instrument_id"]: (o["status"], o["result"]["quantity"]) for o in detail["orders"]} == {
        BLUE: ("no_change", "0"), OLD: ("completed", "10"), RED: ("completed", "-166.714"),
    }


def test_short_boundary_reduction_above_minimum_is_submitted(env, monkeypatch):
    result, detail = short_boundary_batch(
        env, monkeypatch, cash="10015.635", blue_lots=("-0.12", "-32.91"), blue_close="151.46",
        blue_step="0.01", other=(RED, "-9.99", "500.26"))
    assert result["S"] == result["E0"] == "10000.3212" and result["N"] == 2
    assert weights(result)[BLUE] == "-0.5"
    assert set(result["skipped_min_notional"]) == {RED}
    assert result["positions_and_targets"][RED]["reference_equity"] == detail["plan"]["equity"]
    orders = {o["instrument_id"]: o for o in detail["orders"]}
    assert orders[RED]["status"] == "no_change" and orders[RED]["result"]["quantity"] == "0"
    assert orders[BLUE]["status"] == "completed"
    fill = orders[BLUE]["result"]
    assert fill["target_quantity"] == "-32.99" and fill["quantity"] == "0.04"
    assert dec(fill["average"]) * dec(fill["quantity"]) == dec("6.0604")


def test_initial_short_walks_beyond_five_bids_before_filtering(monkeypatch):
    inputs = fixture_inputs(FIXTURE, "DEV002")
    inputs[1]["state"].update(positions={}, cash="110")
    products = {p["id"]: p for p in inputs[0]["instruments"]}
    products[BLUE].update(step="1", min_notional="47.3")
    products[RED].update(step="1", min_notional="47.31")

    def depth(request):
        assert request.url.params["limit"] == "1000"
        # Five whole lots sell for 9.7 + 4 * 9.4, below their midpoint value of 50.
        bids = [[p, "0.2"] for p in ("9.9", "9.8", "9.7", "9.6", "9.5")] + [["9.4", "10"]]
        return httpx.Response(200, json={"lastUpdateId": 1, "bids": bids, "asks": [["10.1", "100"]]})

    result = mock_platform(monkeypatch, inputs, depth, live=True)
    assert result["submitted"] and result["initial_from_equity"] and result["S"] == "110"
    assert result["N"] == 2 and weights(result)[BLUE] == "-0.5" and weights(result)[RED] == "0"
    assert result["skipped_min_notional"] == {
        RED: {"action": "rebalance_short", "estimated_notional": "47.3", "min_notional": "47.31"}
    }


@pytest.mark.parametrize("minimum", ["0", None])
@pytest.mark.parametrize("red_step,submit", [("2", False), ("1", True)])
def test_short_zero_or_missing_minimum_still_checks_lot_delta(monkeypatch, minimum, red_step, submit):
    inputs = fixture_inputs(FIXTURE, "DEV002")
    del inputs[1]["state"]["positions"][OLD]
    products = {p["id"]: p for p in inputs[0]["instruments"]}
    for ident, step in [(BLUE, "1"), (RED, red_step)]:
        products[ident]["step"] = step
        if minimum is not None:
            products[ident]["min_notional"] = minimum

    def depth(request):
        # At preview equity 140 the two targets truncate to the existing -2 BLUE and 0 or -1 RED.
        mid = 15 if request.url.params["symbol"] == "BLUEUSDT" else 30
        return httpx.Response(200, json={"lastUpdateId": 1, "asks": [[str(mid + 1), "100"]],
                                         "bids": [[str(mid - 1), "100"]]})

    result = mock_platform(monkeypatch, inputs, depth, live=True)
    assert result["submitted"] is submit
    assert result["blockers"] == ([] if submit else ["no_short_adjustments"])
    assert result["skipped_min_notional_count"] == 0 and result["skipped_min_notional"] == {}
    assert (dec(weights(result)[RED]) < 0) is submit
    assert target_quantity(dec("140"), dec(weights(result)[BLUE]), dec("15"), dec("1")) == -2


def test_short_offline_filters_rounded_changes_at_hourly_prices():
    inputs = fixture_inputs(FIXTURE, "DEV002")
    products = {p["id"]: p for p in inputs[0]["instruments"]}
    for ident, minimum in [(BLUE, "15.04"), (RED, "44.99"), (OLD, "30.01")]:
        products[ident]["min_notional"] = minimum
    result = report(inputs)
    assert not result["blockers"] and result["skipped_min_notional_count"] == 2
    assert result["skipped_min_notional"][BLUE]["estimated_notional"] == "15.03"
    assert result["skipped_min_notional"][OLD]["estimated_notional"] == "30"
    assert weights(result)[RED] == "-0.40909090909"
    for ident in (BLUE, OLD):
        assert result["positions_and_targets"][ident]["estimated_delta_at_reference"] == "0"


def test_long_reprices_buys_and_visible_exit_bids_even_without_skips(monkeypatch):
    inputs = fixture_inputs(FIXTURE, "DEV001")
    inputs[1]["state"]["cash"] = "11.56577694"
    inputs[1]["valuation"]["equity"] = "40"

    def depth(request):
        ident = f'BINANCE_ALPHA:{request.url.params["symbol"]}:SPOT'
        assert request.url.params["limit"] == ("1000" if ident in (JADE, PINK) else "5")
        if ident == AZURE:
            # Only three of the five lots to sell have visible bids.
            bids, asks = [["0.98", "1"], ["0.95", "2"]], [["1.02", "100"]]
        elif ident == RESIDUAL:
            bids, asks = [["0.0099", "3000"]], [["0.0101", "3000"]]
        else:
            bids, asks = [["0.98", "100"]], [["1.02", "100"]]
        return httpx.Response(200, json={"code": "000000", "data": {
            "lastUpdateId": 1, "bids": bids, "asks": asks}})

    result = mock_platform(monkeypatch, inputs, depth)
    assert not result["skipped_books"] and not result["blockers"]
    assert result["estimated_exit_proceeds_before_fees"] == "2.88"
    budget = (dec("11.56577694") + dec("2.88") * dec("0.999")) * dec("0.90")
    w = weights(result)
    cost = 40 * (dec(w[JADE]) + dec(w[PINK])) * dec("1.02") * dec("1.001")
    assert 0 <= budget - cost < dec("0.0000000001")


def test_long_equal_buys_do_not_extrapolate_past_visible_asks(monkeypatch):
    inputs = fixture_inputs(FIXTURE, "DEV001")
    inputs[1]["state"].update(positions={}, cash="110")

    def depth(request):
        # At midpoint 10 only JADE runs out before the initial 33 USDT cap.
        thin = request.url.params["symbol"] == "ALPHA_2001USDT"
        asks = [["10.01", "1"], ["10.5", "1.5"]] if thin else [["10.01", "100"], ["500", "1"]]
        return httpx.Response(200, json={"lastUpdateId": 1, "bids": [["9.99", "100"]], "asks": asks})

    result = mock_platform(monkeypatch, inputs, depth)
    assert not result["blockers"] and not result["skipped_books"]
    assert result["new_count"] == 3
    assert {weights(result)[i] for i in result["scope"]} == {"0.227272727272"}  # 25 / 110


def test_short_skips_empty_perpetual_and_keeps_pre_rebalance_size(monkeypatch):
    inputs = fixture_inputs(FIXTURE, "DEV002")
    calls = []

    def depth(request):
        assert request.url.path.endswith("/depth") and "Authorization" not in request.headers
        assert request.url.params["limit"] == "5"
        symbol = request.url.params["symbol"]
        calls.append(symbol)
        return httpx.Response(200, json={"lastUpdateId": len(calls), "asks": [["31", "100"]],
                                         "bids": [] if symbol == "REDUSDT" else [["29", "100"]]})

    result = mock_platform(monkeypatch, inputs, depth, live=True)
    assert calls == ["BLUEUSDT", "OLDUSDT", "REDUSDT", "REDUSDT"]
    assert result["submitted"] and result["skipped_books"] == {RED: "EMPTY_BOOK"}
    assert result["S"] == "90" and result["N"] == 1 and result["scope"] == [BLUE]
    assert weights(result)[BLUE] == "-0.818181818181"
    assert weights(result)[RED] == weights(result)[OLD] == "0"


@pytest.mark.parametrize("account,held", [("DEV001", RESIDUAL), ("DEV002", BLUE)])
def test_bad_held_book_blocks_submission_without_forcing_an_exit(monkeypatch, account, held):
    def depth(request):
        bid = "10" if request.url.params["symbol"] == held.split(":")[1] else "9"
        return httpx.Response(200, json={"lastUpdateId": 1, "asks": [["10", "100"]], "bids": [[bid, "100"]]})

    result = mock_platform(monkeypatch, fixture_inputs(FIXTURE, account), depth, live=True)
    assert not result["submitted"] and not result["skipped_books"]
    assert result["blockers"] == [f"held_book_unavailable:{held}:CROSSED_BOOK"]
    assert weights(result)[held] != "0"


@pytest.mark.parametrize("account", ["DEV001", "DEV002"])
def test_flat_account_never_submits_if_all_books_are_rejected(monkeypatch, account):
    inputs = fixture_inputs(FIXTURE, account)
    inputs[1]["state"].update(positions={}, cash="110")

    def depth(request):
        return httpx.Response(200, json={"lastUpdateId": 1, "asks": [], "bids": []})

    result = mock_platform(monkeypatch, inputs, depth, live=True)
    assert not result["submitted"] and result["blockers"]
    assert result["N"] == 0 and set(weights(result).values()) == {"0"}


def test_rate_limit_aborts_screening_without_reallocating(monkeypatch):
    def depth(request):
        return httpx.Response(429)

    with pytest.raises(Problem, match="BINANCE_RATE_LIMITED"):
        mock_platform(monkeypatch, fixture_inputs(FIXTURE, "DEV001"), depth, live=True)


def test_old_lots_stay_put_and_new_entries_use_current_equity():
    inputs = fixture_inputs(FIXTURE, "DEV001")
    # Leave enough free cash for three new 1/4 positions even after the reserve.
    inputs[1]["state"]["cash"] = "131.56577694"
    inputs[1]["valuation"]["equity"] = "160"
    result = report(inputs)
    w = weights(result)
    assert result["N"] == 3 and result["E0"] == "160"
    assert w[JADE] == "0.333333333333" and w[AZURE] == "0"
    assert all(v == "0" for i, v in w.items() if i.startswith("BINANCE_UM:"))
    assert w[RESIDUAL] != w[JADE]
    step = dec("0.01")
    projected = target_quantity(dec(result["E0"]), dec(w[RESIDUAL]), dec("0.01"), step)
    assert abs(projected - dec("2343.422306")) < step
    # Another new token changes N without changing any held target.
    inputs[0]["instruments"][5]["zero_only"] = False
    inputs[0]["instruments"][-1]["delisted"] = True
    updated = report(inputs)
    assert updated["N"] == 4 and weights(updated)[JADE] == "0.25"
    assert weights(updated)[RESIDUAL] == w[RESIDUAL]


def test_cash_shortfall_caps_only_new_buys_and_counts_net_sellable_lots():
    inputs = fixture_inputs(FIXTURE, "DEV001")
    inputs[1]["state"]["cash"] = "11.55677694"
    inputs[1]["state"]["positions"][AZURE]["quantity"] = "5.009"
    inputs[1]["valuation"]["equity"] = "40"
    products = {i["id"]: i for i in inputs[0]["instruments"]}
    products[AZURE]["fee_rule"] = {"rate": "0.01"}
    products[JADE]["fee_rule"] = {"rate": "0.002"}
    products[PINK]["fee_rule"] = {"rate": "0.004"}
    result = report(inputs)
    w = weights(result)
    assert not result["blockers"] and w[AZURE] == "0"
    assert result["positions_and_targets"][RESIDUAL]["estimated_delta_at_reference"] == "0"
    assert result["estimated_exit_proceeds_after_fees"] == "4.95"
    assert w[JADE] == w[PINK] and 0 < dec(w[JADE]) < dec("0.333333333333")
    cost = 40 * dec(w[JADE]) * (dec("1.002") + dec("1.004"))
    budget = (dec("11.55677694") + dec("4.95")) * dec("0.90")
    assert 0 <= budget - cost < dec("0.0000000001")


def test_no_free_cash_blocks_new_buys_without_selling_holdings():
    inputs = fixture_inputs(FIXTURE, "DEV001")
    state = inputs[1]["state"]
    del state["positions"][AZURE]
    state["cash"] = "0"
    inputs[1]["valuation"]["equity"] = "23.43422306"
    result = report(inputs)
    assert result["blockers"] == ["insufficient_cash_for_full_new_positions"]
    assert weights(result)[RESIDUAL] == "1"
    assert weights(result)[JADE] == weights(result)[PINK] == "0"


def test_only_holding_skips_submission_and_avoids_rounding_down_an_integral_lot():
    inputs = fixture_inputs(FIXTURE, "DEV001")
    state = inputs[1]["state"]
    state["positions"] = {RESIDUAL: {"quantity": "2000", "average": "0.01"}}
    state["cash"] = "90"
    for product in inputs[0]["instruments"]:
        if product["id"] != RESIDUAL and product["market"] == "alpha":
            product["zero_only"] = True
    result = report(inputs)
    assert result["blockers"] == ["no_new_or_exiting_positions"]
    assert weights(result)[RESIDUAL] == "0.181818181819"
    assert result["positions_and_targets"][RESIDUAL]["estimated_delta_at_reference"] == "0"


@pytest.mark.parametrize("case", ["missing", "symbol", "ambiguous", "multiplier"])
def test_unconfirmed_identity_never_liquidates_residual(case):
    inputs = fixture_inputs(FIXTURE, "DEV001")
    products = inputs[0]["instruments"]
    if case == "missing":
        del products[0]["alpha_identity"]
    elif case == "ambiguous":
        products[1]["alpha_identity"]["symbol"] = "CAP"
    else:
        alias = "CAP" if case == "symbol" else "1000CAP"
        products.append({"id": f"BINANCE_UM:{alias}USDT:PERP", "market": "um", "base_asset": alias})
    result = report(inputs)
    assert RESIDUAL not in result["scope"]
    assert dec(weights(result)[RESIDUAL]) > 0
    if case == "symbol":
        assert "residual_pair_needs_confirmation" in result["blockers"]
    else:
        assert RESIDUAL in result["mapping"]["unresolved"]


def test_confirmed_listing_shows_exit_but_cannot_submit_residual_sale():
    inputs = fixture_inputs(FIXTURE, "DEV001")
    products = inputs[0]["instruments"]
    products[0]["alpha_identity"].update(listed_cex=True, cex_asset="CAP")
    products.append({"id": "BINANCE_UM:CAPUSDT:PERP", "market": "um", "base_asset": "CAP"})
    result = report(inputs)
    assert weights(result)[RESIDUAL] == "0"
    assert "protected_residual_exit_requires_review" in result["blockers"]


def test_zero_only_perpetual_still_excludes_spot_and_unready_held_blocks_submission():
    inputs = fixture_inputs(FIXTURE, "DEV001")
    inputs[0]["instruments"][6]["zero_only"] = True
    inputs[0]["instruments"][0]["zero_only"] = True
    result = report(inputs)
    assert AZURE not in result["scope"] and weights(result)[AZURE] == "0"
    assert weights(result)[RESIDUAL] == "0"
    assert f"held_product_not_ready:{RESIDUAL}" in result["blockers"]


def test_delisted_held_row_is_retained_even_when_the_contract_has_only_its_id():
    inputs = fixture_inputs(FIXTURE, "DEV002")
    products = inputs[0]["instruments"]
    products[8] = {"id": OLD, "delisted": True, "zero_only": True}
    result = report(inputs)
    assert weights(result)[OLD] == "0" and f"held_product_not_ready:{OLD}" in result["blockers"]


def test_alpha_removal_rebalances_all_size_over_remaining_perpetuals():
    inputs = fixture_inputs(FIXTURE, "DEV002")
    inputs[0]["instruments"].pop(3)
    result = report(inputs)
    assert not result["blockers"] and result["scope"] == [RED]
    assert weights(result)[BLUE] == "0"
    assert result["positions_and_targets"][RED]["target_notional"] == "-90"


def test_ambiguous_pair_blocks_only_the_uncertain_exit():
    inputs = fixture_inputs(FIXTURE, "DEV002")
    inputs[0]["instruments"][1]["alpha_identity"]["symbol"] = "BLUE"
    result = report(inputs)
    assert result["blockers"] == [f"verify_missing_alpha_match:{BLUE}"]
    assert weights(result)[OLD] == "0"


@pytest.mark.parametrize("price,equity,size", [("30", "110", "90"), ("40", "90", "110")])
def test_short_size_includes_exits_and_moves_against_equity(price, equity, size):
    inputs = fixture_inputs(FIXTURE, "DEV002")
    inputs[1]["valuation"]["equity"] = equity
    inputs[2]["instruments"][6]["latest_reference_price"] = price
    result = report(inputs)
    w = weights(result)
    assert result["S"] == size and result["N"] == 2 and not result["initial_from_equity"]
    assert w[BLUE] == w[RED] and w[OLD] == "0"
    assert all(v == "0" for i, v in w.items() if i.startswith("BINANCE_ALPHA:"))
    assert abs(dec(w[BLUE]) + dec(size) / 2 / dec(equity)) < dec("0.000000000001")


def test_flat_short_starts_with_equity_and_empty_scope_never_divides_by_zero():
    inputs = fixture_inputs(FIXTURE, "DEV002")
    for position in inputs[1]["state"]["positions"].values():
        position["quantity"] = "0"
    inputs[1]["valuation"]["equity"] = "100"
    result = report(inputs)
    assert result["initial_from_equity"] and result["S"] == "100"
    assert weights(result)[BLUE] == weights(result)[RED] == "-0.5"
    for product in inputs[0]["instruments"]:
        if product["market"] == "um":
            product["zero_only"] = True
    empty = report(inputs)
    assert empty["N"] == 0 and set(weights(empty).values()) == {"0"}


@pytest.mark.parametrize("case,code", [
    ("sequence", "SNAPSHOT_OR_SEQUENCE_CHANGED"), ("account", "WRONG_STUDENT"),
    ("price", "HELD_PRICE_MISSING_OR_WRONG_HOUR"), ("equity", "INCONSISTENT_ACCOUNT_VALUATION"),
    ("stale", "VALUATION_UNAVAILABLE"), ("market", "INCOMPLETE_OR_DUPLICATE_UNIVERSE"),
])
def test_bad_inputs_cannot_create_a_signal(case, code):
    contract, summary, data = fixture_inputs(FIXTURE, "DEV001")
    if case == "sequence":
        summary["last_sequence"] += 1
    elif case == "account":
        summary["account_id"] = "DEV002"
    elif case == "price":
        data["instruments"][0]["last_cutoff_ms"] -= 3600000
    elif case == "equity":
        summary["valuation"]["equity"] = "111"
    elif case == "stale":
        summary["valuation_stale"] = True
    elif case == "market":
        contract["enabled_markets"] = ["alpha"]
    with pytest.raises(Problem, match=code):
        report((contract, summary, data))
