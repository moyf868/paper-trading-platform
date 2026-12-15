import re
from .common import Problem, dec, fmt, timestamp, iso, digest, strict_json

FIELDS = {"schema_version", "account_id", "account_mode", "strategy_id", "strategy_version", "rule_version", "signal_id", "sequence", "data_snapshot_id", "universe_version", "data_cutoff_at", "generated_at", "valid_from", "expires_at", "status", "targets"}
STRATEGY = ("combined-hourly", "code-v1", "course-pm-v1")


def parse(raw):
    body = strict_json(raw)
    extra = {"reason_code", "reason"} if body.get("status") == "not_generated" else set()
    if set(body) != FIELDS | extra:
        raise Problem("INVALID_FIELDS", missing=sorted((FIELDS | extra) - set(body)), unknown=sorted(set(body) - FIELDS - extra))
    if body["schema_version"] != "3" or body["account_mode"] != "portfolio_margin":
        raise Problem("INVALID_SCHEMA")
    for name in ("account_id", "signal_id", "strategy_id", "strategy_version", "rule_version", "universe_version"):
        if not isinstance(body[name], str) or not re.fullmatch(r"[A-Za-z0-9_.:\-]{1,100}", body[name]):
            raise Problem("INVALID_IDENTIFIER", field=name)
    if type(body["sequence"]) is not int or not 0 < body["sequence"] <= 9007199254740991:
        raise Problem("INVALID_SEQUENCE")
    for name in ("generated_at", "valid_from", "expires_at"):
        body[name] = iso(timestamp(body[name]))
    if body["data_cutoff_at"] is not None:
        body["data_cutoff_at"] = iso(timestamp(body["data_cutoff_at"]))
    if body["data_snapshot_id"] is not None and (not isinstance(body["data_snapshot_id"], str) or len(body["data_snapshot_id"]) > 100):
        raise Problem("INVALID_SNAPSHOT_ID")
    if body["status"] not in ("target", "not_generated") or not isinstance(body["targets"], list) or len(body["targets"]) > 20000:
        raise Problem("INVALID_TARGETS")
    seen = set()
    for row in body["targets"]:
        if not isinstance(row, dict) or set(row) != {"instrument_id", "weight"}:
            raise Problem("INVALID_TARGET_ROW")
        if not isinstance(row["instrument_id"], str) or len(row["instrument_id"]) > 120 or row["instrument_id"] in seen:
            raise Problem("DUPLICATE_OR_INVALID_INSTRUMENT")
        seen.add(row["instrument_id"])
        w = dec(row["weight"])
        if w.as_tuple().exponent < -12 or abs(w) > 1000000:
            raise Problem("INVALID_WEIGHT_PRECISION_OR_SIZE")
        row["weight"] = fmt(w)
    body["targets"].sort(key=lambda row: row["instrument_id"])
    if body["status"] == "not_generated":
        if body["targets"] or not all(isinstance(body[n], str) and 0 < len(body[n]) <= 1000 for n in extra):
            raise Problem("INVALID_NOT_GENERATED")
    return body, digest(body)


def validate_new(body, account, snapshot, latest, now, max_age_ms=4500000):
    if body["sequence"] <= account.sequence:
        raise Problem("STALE_SEQUENCE", 409, last_sequence=account.sequence)
    if tuple(body[n] for n in ("strategy_id", "strategy_version", "rule_version")) != STRATEGY:
        raise Problem("STALE_STRATEGY_OR_RULE", 409)
    generated, valid, expiry = (timestamp(body[n]) for n in ("generated_at", "valid_from", "expires_at"))
    if not generated <= valid <= now < expiry or expiry - valid > 3600000:
        raise Problem("INVALID_SIGNAL_TIME")
    if latest is None or body["universe_version"] != latest.universe_version:
        raise Problem("STALE_UNIVERSE", 409)
    no_data = body["status"] == "not_generated" and body["data_snapshot_id"] is None and body["data_cutoff_at"] is None
    if not no_data:
        if not snapshot or snapshot.universe_version != body["universe_version"] or timestamp(body["data_cutoff_at"]) != snapshot.cutoff_ms:
            raise Problem("INVALID_RESEARCH_SNAPSHOT")
        if not snapshot.published_ms <= generated or not 0 <= now - snapshot.cutoff_ms <= max_age_ms:
            raise Problem("STALE_RESEARCH_SNAPSHOT")
    if body["status"] == "not_generated":
        return
    instruments = latest.data["instruments"]
    held = {i for i, p in account.state["positions"].items() if dec(p["quantity"])}
    required = set(instruments) | held
    if {r["instrument_id"] for r in body["targets"]} != required:
        raise Problem("INCOMPLETE_PORTFOLIO", required_count=len(required))
    for row in body["targets"]:
        instrument = instruments.get(row["instrument_id"])
        weight = dec(row["weight"])
        if instrument is None and weight != 0:
            raise Problem("DELISTED_MUST_TARGET_ZERO")
        if instrument and instrument["market"] == "alpha" and weight < 0:
            raise Problem("SPOT_SHORT_NOT_ALLOWED")
        if instrument and instrument.get('zero_only') and weight:
            raise Problem('PRODUCT_NOT_READY', 422, instrument_id=row['instrument_id'], reasons=instrument.get('unavailable_reasons', []))
