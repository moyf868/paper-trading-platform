from decimal import Decimal as D
import pytest
from paper.domain import trade, walk, target_quantity, valuation, collateral_value, funding_amount
from paper.service import initial_state
from paper.market import SandboxMarket, SANDBOX_INSTRUMENTS
from paper.common import Problem, dec

ALPHA, PERP = list(SANDBOX_INSTRUMENTS.values())
QUOTE_FEE = {"rate":"0.0005", "charge":"quote", "source":"fixture://test", "version":"test-v1"}


def test_orderbook_prefix_full_depth_and_no_partial():
    book = SandboxMarket(lambda: 1).book(ALPHA)
    full = walk(book, D(500))
    assert full["notional"] == "5011" and full["average"] == "10.022"
    assert full["levels"][-1] == ["10.05", "500"]
    assert full["allocations"][-1]["trial_quantity"] == "100"
    fail = walk(book, D(1000))
    assert not fail["depth_sufficient"] and fail["average"] is None
    assert len(fail["levels"]) == 3


def test_spot_quote_fee_cash_and_realized_not_double_counted():
    state, fill = trade(initial_state(), ALPHA, D(500), D("10.022"), QUOTE_FEE)
    assert state["cash"] == "4986.4945"
    state, fill = trade(state, ALPHA, D(-200), D(11), QUOTE_FEE)
    assert fill["realized"] == "195.6" and state["cash"] == "7185.3945"
    val = valuation(state, {ALPHA["id"]: ALPHA}, {ALPHA["id"]:"11"})
    assert dec(val["net_pnl"]) == dec(state["realized"]) + dec(val["unrealized"]) - dec(state["fees"])


def test_alpha_received_asset_fee_affects_quantity_and_pnl_identity():
    fee = {**QUOTE_FEE, "charge":"received", "rate":"0.001"}
    state, fill = trade(initial_state(), ALPHA, D(500), D(10), fee)
    assert state["cash"] == "5000" and state["positions"][ALPHA["id"]]["quantity"] == "499.5"
    assert fill["fee_asset"] == "TEST" and fill["fee_amount"] == "0.5" and fill["fee_usdt"] == "5"
    val = valuation(state, {ALPHA["id"]: ALPHA}, {ALPHA["id"]:"12"})
    assert dec(val["net_pnl"]) == dec(val["unrealized"]) - dec(state["fees"])


def test_perp_reversal_realizes_old_and_prices_new_atomically():
    state, _ = trade(initial_state(), PERP, D("0.1"), D(100000), QUOTE_FEE)
    state, fill = trade(state, PERP, D("-0.15"), D(110000), QUOTE_FEE)
    assert fill["realized"] == "1000"
    assert state["positions"][PERP["id"]] == {"quantity":"-0.05", "average":"110000"}
    assert state["cash"] == "10986.75"
    state, fill = trade(state, PERP, D("0.05"), D(100000), QUOTE_FEE)
    assert fill["realized"] == "500"
    assert state["positions"][PERP["id"]]["average"] is None


def test_short_rounding_funding_and_progressive_collateral():
    assert target_quantity(D(10000), D("-0.333"), D(99999), D("0.001")) == D("-0.033")
    assert funding_amount(D("-0.02"), D(99000), D("0.0001")) == D("0.198")
    tiers = [{"tierFloor":"0","tierCap":"1000","collateralRate":"1"}, {"tierFloor":"1000","tierCap":"2000","collateralRate":"0.9"}]
    assert collateral_value(D(1500), tiers) == 1450
    assert collateral_value(D(-100), tiers) == -100
    with pytest.raises(Problem):
        collateral_value(D(3000), tiers)


def test_insufficient_funds_does_not_mutate_input():
    state = initial_state()
    with pytest.raises(Problem, match="INSUFFICIENT_FUNDS"):
        trade(state, ALPHA, D(1000), D(11), QUOTE_FEE)
    assert state == initial_state()


def test_repeating_weighted_average_can_be_read_on_next_trade():
    state, _ = trade(initial_state(), PERP, D('0.01'), D(100000), QUOTE_FEE)
    state, _ = trade(state, PERP, D('0.02'), D(100001), QUOTE_FEE)
    assert len(state['positions'][PERP['id']]['average']) > 20
    state, fill = trade(state, PERP, D('-0.03'), D(100002), QUOTE_FEE)
    assert state['positions'][PERP['id']]['quantity']=='0'
