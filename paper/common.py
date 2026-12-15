from datetime import datetime, timezone
from decimal import Decimal, localcontext
import hashlib
import json
import re
import time


class Problem(Exception):
    def __init__(self, code, status=422, **details):
        self.code, self.status, self.details = code, status, details
        super().__init__(code)


def now_ms():
    return time.time_ns() // 1_000_000


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?Z", value):
        raise Problem("INVALID_UTC_TIME")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        delta = dt - datetime(1970, 1, 1, tzinfo=timezone.utc)
        return delta.days * 86400000 + delta.seconds * 1000 + delta.microseconds // 1000
    except ValueError:
        raise Problem("INVALID_UTC_TIME") from None


def dec(value):
    # Internal weighted averages can have many decimal places. Wire weights have
    # their own stricter 12-place validation in protocol.py.
    if not isinstance(value, str) or not re.fullmatch(r"-?(?:0|[1-9]\d{0,59})(?:\.\d{1,120})?", value):
        raise Problem("INVALID_DECIMAL")
    return Decimal(value)


def fmt(value):
    s = format(value, "f")
    return (s.rstrip("0").rstrip(".") if "." in s else s) if value else "0"


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def strict_json(raw):
    def pairs(items):
        out = {}
        for key, value in items:
            if key in out:
                raise Problem("DUPLICATE_JSON_KEY")
            out[key] = value
        return out
    try:
        result = json.loads(raw, object_pairs_hook=pairs, parse_constant=lambda _: (_ for _ in ()).throw(Problem("INVALID_JSON")))
        if not isinstance(result, dict):
            raise Problem("INVALID_JSON")
        return result
    except (ValueError, UnicodeError, RecursionError):
        raise Problem("INVALID_JSON") from None


def decimal_context(function):
    # Thread-local precision is set per operation, not only in the importing thread.
    from functools import wraps
    @wraps(function)
    def wrapped(*args, **kwargs):
        with localcontext() as ctx:
            ctx.prec = 60
            return function(*args, **kwargs)
    return wrapped
