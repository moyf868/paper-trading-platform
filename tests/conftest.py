import json
import pytest
from paper.common import iso
from paper.storage import Database, EvidenceStore
from paper.market import SandboxMarket, SANDBOX_INSTRUMENTS
from paper.service import TradingService
from paper.cli import provision_sandbox


class Clock:
    def __init__(self):
        self.value = 1796522460000
    def __call__(self):
        return self.value
    def advance(self, milliseconds):
        self.value += milliseconds


@pytest.fixture
def env(tmp_path):
    clock = Clock()
    db = Database("sqlite:///" + str(tmp_path / "test.db"))
    db.initialize("sandbox")
    market = SandboxMarket(clock)
    service = TradingService(db, EvidenceStore(tmp_path / "evidence"), market, "sandbox", clock)
    keys = provision_sandbox(service)
    users = {k["email"]: service.authenticate_key(k["key"]) for k in keys}
    yield service, clock, keys, users
    db.engine.dispose()


def body_for(service, clock, principal, sequence=1, weights=None, signal_id=None):
    contract = service.contract(principal, principal["account_id"])
    weights = weights or {i: "0.1" for i in SANDBOX_INSTRUMENTS}
    return {"schema_version": "3", "account_id": principal["account_id"], "account_mode": "portfolio_margin",
            "strategy_id": contract["strategy_id"], "strategy_version": contract["strategy_version"], "rule_version": contract["rule_version"],
            "signal_id": signal_id or f"test-{sequence}", "sequence": sequence, "data_snapshot_id": contract["data_snapshot_id"],
            "universe_version": contract["universe_version"], "data_cutoff_at": contract["data_cutoff_at"],
            "generated_at": iso(clock()), "valid_from": iso(clock()), "expires_at": iso(clock()+600000), "status": "target",
            "targets": [{"instrument_id": i, "weight": weights.get(i, "0")} for i in SANDBOX_INSTRUMENTS]}


def submit(service, clock, principal, **kwargs):
    body = body_for(service, clock, principal, **kwargs)
    return service.submit(principal, json.dumps(body)), body
