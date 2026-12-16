"""Offline checks. No student credentials, signal submission or order execution."""
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from paper.common import Problem, dec, timestamp
from paper.domain import target_quantity
from paper.protocol import parse, validate_new
from scripts.baseline_common import build_report, fixture_inputs, run
from scripts.baseline_long_student1 import RESIDUAL, long_plan
from scripts.baseline_short_student2 import short_plan

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "qa/baseline-fixture.json"
BLUE = "BINANCE_UM:BLUEUSDT:PERP"
RED = "BINANCE_UM:REDUSDT:PERP"
OLD = "BINANCE_UM:OLDUSDT:PERP"
JADE = "BINANCE_ALPHA:ALPHA_2001USDT:SPOT"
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


def test_old_lots_stay_put_and_new_entries_use_current_equity():
    inputs = fixture_inputs(FIXTURE, "DEV001")
    result = report(inputs)
    w = weights(result)
    assert result["N"] == 3 and result["E0"] == "110"
    assert w[JADE] == "0.333333333333" and w[AZURE] == "0"
    assert all(v == "0" for i, v in w.items() if i.startswith("BINANCE_UM:"))
    assert w[RESIDUAL] != w[JADE]
    step = dec("0.01")
    projected = target_quantity(dec("110"), dec(w[RESIDUAL]), dec("0.01"), step)
    assert abs(projected - dec("2343.422306")) < step
    # Another new token changes N without changing any held target.
    inputs[0]["instruments"][5]["zero_only"] = False
    inputs[0]["instruments"][-1]["delisted"] = True
    updated = report(inputs)
    assert updated["N"] == 4 and weights(updated)[JADE] == "0.25"
    assert weights(updated)[RESIDUAL] == w[RESIDUAL]


def test_cash_shortfall_does_not_dilute_old_positions_or_shrink_new_goals():
    inputs = fixture_inputs(FIXTURE, "DEV001")
    inputs[1]["state"]["cash"] = "11.56577694"
    inputs[1]["valuation"]["equity"] = "40"
    result = report(inputs)
    assert "insufficient_cash_for_full_new_positions" in result["blockers"]
    assert weights(result)[JADE] == "0.333333333333"
    assert result["positions_and_targets"][RESIDUAL]["action"] == "hold"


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
