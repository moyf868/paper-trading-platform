"""Shared loop for the embedded and standalone execution worker."""
from .common import Problem
from .market_recovery import RECOVERABLE_MARKET_ERRORS, RETRY_SECONDS
from .storage import is_sqlite_busy


def _publish_live_equity(service, last_snapshot):
    if not service.fetches.ready('equity', service.clock()):
        return last_snapshot
    with service.db.read() as db:
        snapshot = service.latest(db)
        snapshot_id = snapshot.id if snapshot else None
    if not snapshot_id or snapshot_id == last_snapshot:
        return last_snapshot
    try:
        service.publish_equity(snapshot_id)
    except Problem as exc:
        if exc.code != 'MISSING_VALUATION':
            raise
        # Missing one price delays grading, not unrelated jobs. Re-read the
        # latest snapshot on retry so a repaired hour replaces the partial one.
        service.fetches.failed('equity', exc.code, service.clock(), snapshot_id=snapshot_id)
        return last_snapshot
    service.fetches.succeeded('equity')
    return snapshot_id


def run_worker(service, stop, *, embedded=False):
    last_hour = None
    while not stop.is_set():
        delay = .2
        try:
            if service.mode == 'live':
                service.activate_ready()
                service.pm_runtime.tick()
                if embedded:
                    last_hour = _publish_live_equity(service, last_hour)
            elif embedded:
                current_hour = service.clock() // 3600000
                if current_hour != last_hour:
                    from .collector import sandbox_snapshot
                    from .data_center import seed_sandbox_klines
                    snapshot_id = sandbox_snapshot(service.db, service.clock)
                    seed_sandbox_klines(service.db, service.clock)
                    service.publish_equity(snapshot_id)
                    last_hour = current_hour
            service.run_once()
            if service.mode == 'live':
                service.fetches.succeeded('worker')
        except Problem as exc:
            if exc.code in ('EXCHANGE_UNAVAILABLE', 'LIVE_INPUTS_NOT_READY'):
                pass  # Local readiness checks do not count as upstream fetches.
            elif exc.code in RECOVERABLE_MARKET_ERRORS:
                # Never bypass PM settlement/risk checks to execute a student job.
                service.fetches.failed('worker', exc.code, service.clock())
                if exc.code != 'DATABASE_BUSY':
                    delay = RETRY_SECONDS
            elif exc.status == 503 or not embedded:
                service.trip(exc.code)
        except Exception as exc:
            # Contention is local. Recheck durable state on the next tick
            # without replaying the interrupted job or delaying unrelated jobs.
            if is_sqlite_busy(exc):
                if service.mode == 'live':
                    service.fetches.failed('worker', 'DATABASE_BUSY', service.clock())
            else:
                service.trip('BACKGROUND_WORKER_FAILED')
        if stop.wait(delay):
            break
