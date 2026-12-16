"""Retry policy for public inputs. Never retry a student's execution plan."""
import json
import logging
import secrets

from .common import Problem, iso


RETRY_SECONDS = 60
ALERT_AFTER = 5

# Exact codes only. A free-text maintenance reason, bad evidence or a rejected
# book (e.g. CROSSED_BOOK) must never become an automatic resume instruction.
RECOVERABLE_MARKET_ERRORS = frozenset({
    'BINANCE_NETWORK_UNAVAILABLE', 'BINANCE_HTTP_ERROR', 'BINANCE_API_ERROR',
    'BINANCE_INVALID_JSON', 'BINANCE_RATE_LIMITED', 'INCOMPLETE_UNIVERSE',
    'MISSING_CLOSED_HOUR', 'MISSING_MARK_HOUR', 'MISSING_VALUATION',
    'FUNDING_MARK_MISSING', 'RESEARCH_SNAPSHOT_MISSING_OR_STALE',
    'LIVE_INPUTS_NOT_READY', 'RESEARCH_NOT_READY',
})


class MarketFetch:
    """Independent failure streaks for collection, worker tasks and new quotes."""

    def __init__(self, database, evidence):
        self.db = database
        self.path = evidence.root.parent / 'ops' / 'market-fetch-alerts.json'
        self.failures = {}
        self.retry_at = {}

    def ready(self, scope, now):
        return now >= self.retry_at.get(scope, 0)

    def failed(self, scope, code, now, **summary):
        count = self.failures.get(scope, 0) + 1
        self.failures[scope] = count
        self.retry_at[scope] = now + RETRY_SECONDS * 1000
        if count >= ALERT_AFTER:
            # Only internal codes and selected identifiers, never exceptions,
            # request URLs, response bodies or Problem.details.
            self._update(scope, {
                'time': iso(now), 'code': code, 'consecutive_failures': count,
                'last_failure': {'source': scope, **summary},
            })

    def succeeded(self, scope):
        if self.failures.get(scope) == 0:
            return
        self.retry_at.pop(scope, None)
        # The first success after restart must also clear a pre-existing alert.
        if not self.path.exists() or self._update(scope, None):
            self.failures[scope] = 0
        else:
            self.failures.pop(scope, None)

    def fetch(self, scope, clock, operation):
        """Do at most one request for this job. Only fresh jobs can try again."""
        if not self.ready(scope, clock()):
            raise Problem('MARKET_FETCH_COOLDOWN', 503)
        try:
            value = operation()
        except Problem as exc:
            if exc.code in RECOVERABLE_MARKET_ERRORS:
                self.failed(scope, exc.code, clock())
            raise
        self.succeeded(scope)
        return value

    def _update(self, scope, alert):
        # The collector and worker may be separate processes on a shared volume.
        # Serialize read-modify-write with the same service lock in both modes.
        try:
            with self.db.transaction() as db:
                self.db.lock(db)
                alerts = json.loads(self.path.read_text('utf-8')) if self.path.exists() else {}
                if alert is None:
                    if scope not in alerts:
                        return True
                    del alerts[scope]
                else:
                    alerts[scope] = alert
                if not alerts:
                    self.path.unlink(missing_ok=True)
                else:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    temp = self.path.with_suffix('.' + secrets.token_hex(8) + '.tmp')
                    try:
                        temp.write_text(json.dumps(alerts, ensure_ascii=False), encoding='utf-8')
                        temp.replace(self.path)
                    finally:
                        temp.unlink(missing_ok=True)
            return True
        except Exception:
            # Monitoring must not turn transient network loss into a hard outage.
            logging.getLogger(__name__).warning('Unable to update market fetch alerts')
            return False
