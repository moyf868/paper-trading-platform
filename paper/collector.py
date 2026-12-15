from copy import deepcopy
from sqlalchemy import select
from .common import now_ms, digest, Problem
from .storage import Snapshot, Record
from .market import SANDBOX_INSTRUMENTS


def sandbox_snapshot(database, clock=now_ms):
    cutoff = clock() // 3600000 * 3600000
    ident = f"sandbox-hour-{cutoff}"
    with database.transaction() as db:
        database.lock(db)
        if not db.get(Snapshot, ident):
            db.add(Snapshot(id=ident, universe_version="sandbox-universe-v1", cutoff_ms=cutoff, published_ms=clock(),
                            data={"synthetic": True, "instruments": deepcopy(SANDBOX_INSTRUMENTS), "prices": {i: "10" if v["market"] == "alpha" else "100000" for i, v in SANDBOX_INSTRUMENTS.items()}}))
    return ident


def collect_hour(database, evidence, source, cutoff):
    """Resumable immutable collection; publish only a complete shared manifest."""
    if cutoff % 3600000 or cutoff > now_ms():
        raise Problem("INVALID_HOUR")
    instruments, metadata = source.universe()
    universe = "universe-" + digest(instruments)
    metadata_hash = evidence.put({"kind": "exchange_info", "fetched_ms": now_ms(), "data": metadata})
    prices, datasets, missing = {}, {}, []
    for ident, instrument in sorted(instruments.items()):
        record_id = "hour-input:" + digest([cutoff, universe, ident])
        with database.transaction() as db:
            prior = db.get(Record, record_id)
            saved = deepcopy(prior.data) if prior else None
        if saved:
            datasets[ident] = saved["evidence_hash"]
            prices[ident] = saved["valuation_close"]
            continue
        try:
            data = source.hourly(instrument, cutoff)
            if instrument["market"] == "um":
                # Separate official events, not fabricated from kline columns.
                data["funding_events"] = source.funding(instrument, cutoff - 3600000, cutoff - 1)
            sha = evidence.put({"kind": "hour_input", "instrument_id": ident, "cutoff_ms": cutoff, "data": data})
            price = data["mark_kline"][4] if instrument["market"] == "um" else data["trade_kline"][4]
            saved = {"evidence_hash": sha, "valuation_close": price}
            with database.transaction() as db:
                database.lock(db)
                if not db.get(Record, record_id):
                    db.add(Record(id=record_id, kind="hour_input", created_ms=now_ms(), data=saved))
            datasets[ident], prices[ident] = sha, price
        except Problem as exc:
            missing.append({"instrument_id": ident, "code": exc.code})
            if exc.code == "BINANCE_RATE_LIMITED":
                break
    observations, observation_error = None, None
    try:
        observations = evidence.put({"kind": "alpha_current_observations", "observed_ms": now_ms(), "data": source.alpha_observations()})
    except Problem as exc:
        observation_error = exc.code
    if missing or len(datasets) != len(instruments):
        report = {"cutoff_ms": cutoff, "expected": len(instruments), "collected": len(datasets), "missing": missing, "published": False}
        with database.transaction() as db:
            db.add(Record(id="collection:" + digest([report, now_ms()]), kind="collection_incomplete", created_ms=now_ms(), data=report))
        return report
    manifest = {"instruments": instruments, "prices": prices, "datasets": datasets, "exchange_info": metadata_hash,
                "alpha_observations": observations, "alpha_observation_error": observation_error, "synthetic": False}
    ident = "hour-" + digest([cutoff, universe, manifest])
    with database.transaction() as db:
        database.lock(db)
        if not db.get(Snapshot, ident):
            db.add(Snapshot(id=ident, universe_version=universe, cutoff_ms=cutoff, published_ms=now_ms(), data=manifest))
    return {"published": True, "snapshot_id": ident, "instruments": len(instruments), "cutoff_ms": cutoff}
