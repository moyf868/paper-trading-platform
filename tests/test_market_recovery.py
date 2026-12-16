"""No network or real waits. The database, evidence and bot file live in tmp_path."""
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError

from conftest import Clock, submit
from test_live_collection import live_env
from test_market import symbol
from paper.api import create_app
from paper.common import Problem, iso
from paper.live_collector import HOUR, LiveCollector
from paper.market_recovery import MarketFetch
from paper.storage import CollectionRun, HourInput, Job, Record, Service, Signal, Snapshot
from paper.worker import run_worker


class TimedStop:
    """An Event that advances the injected clock only when the loop waits."""
    def __init__(self, clock, steps, alert):
        self.clock, self.steps, self.alert = clock, steps, alert
        self.waits, self.alerts = [], []

    def is_set(self):
        return len(self.waits) >= self.steps

    def wait(self, seconds):
        self.waits.append(seconds)
        self.alerts.append(json.loads(self.alert.read_text('utf-8')) if self.alert.exists() else {})
        self.clock.advance(round(seconds * 1000))
        return self.is_set()


@pytest.fixture
def live(live_env, tmp_path):
    service, source, _, cutoff = live_env
    clock = Clock()
    clock.value = cutoff + 1000
    service.clock = clock
    source.enabled_markets = ('alpha',)
    source.scoped_snapshots = True
    source.alpha_fees = SimpleNamespace(resolve=lambda product, now: {'rate': '0.001'})
    return service, clock, source, tmp_path / 'ops' / 'market-fetch-alerts.json'


def test_restart_skips_completed_hour_despite_later_failures(live):
    s, clock, source, alert = live
    collector = LiveCollector(s.db, s.evidence, source, clock)
    complete = collector.collect(history_hours=1)
    cutoff = complete['cutoff_ms']
    clock.advance(180000)
    with s.db.transaction() as db:
        # An archived warning must never count as a new failure.
        archived = db.scalar(select(CollectionRun))
        alpha = {**archived.data['markets']['alpha'], 'observation_error': 'BINANCE_HTTP_ERROR'}
        archived.data = {**archived.data, 'markets': {'alpha': alpha}}
        for state in ('interrupted', 'incomplete', 'failed'):
            db.add(CollectionRun(id=state, cutoff_ms=cutoff, started_ms=clock(), updated_ms=clock(),
                                 status=state, data={'published': False}))
    for _ in range(5):
        collector.fetches.failed('collector', 'COLLECTION_INTERNAL_ERROR', clock())
    assert alert.exists()

    def unexpected(*args):
        pytest.fail('completed hour must not trigger discovery, observations or bar requests')

    source.exchange_info = source.alpha_observations = source.hourly_range = unexpected
    source.pm_blockers = unexpected
    stop = TimedStop(clock, 1, alert)
    restarted = LiveCollector(s.db, s.evidence, source, clock, stop)
    assert restarted.publish_stored() == complete['snapshot_id']
    next_run = cutoff + HOUR + 5000
    now = clock()
    restarted.run()
    assert stop.waits == [(next_run - now) / 1000]
    assert not alert.exists()
    with s.db.read() as db:
        assert len(list(db.scalars(select(CollectionRun)))) == 4
        assert list(db.scalars(select(Snapshot.id))) == [complete['snapshot_id']]


def test_completed_alpha_hour_does_not_hide_newly_enabled_um(live):
    s, clock, source, _ = live
    collector = LiveCollector(s.db, s.evidence, source, clock)
    alpha = collector.collect(history_hours=1)
    source.enabled_markets = ('alpha', 'um')
    clock.advance(1)
    both = collector.collect(history_hours=1)
    assert both['published'] and both['snapshot_id'] != alpha['snapshot_id']
    assert [ident for ident, _, _ in source.calls] == ['BINANCE_ALPHA:ALPHA_1USDT:SPOT', 'BINANCE_UM:BTCUSDT:PERP']


def test_symbol_api_errors_only_retry_those_symbols_and_alert_once_per_round(live):
    s, clock, source, alert = live
    source.enabled_markets = ('alpha', 'um')
    discovery, attempts = [], []
    affected = ('ALPHA_740USDT', 'ALPHA_743USDT')
    hourly_range = source.hourly_range
    stop = TimedStop(clock, 6, alert)

    def discover(market):
        if market in discovery:
            raise Problem('BINANCE_NETWORK_UNAVAILABLE', 503)
        discovery.append(market)
        names = (*affected, 'GOODUSDT') if market == 'alpha' else ('BTCUSDT',)
        return {'symbols': [symbol(name) for name in names]}

    def flaky(product, start, end):
        attempts.append(product['symbol'])
        if product['symbol'] in affected and len(stop.waits) < 5:
            raise Problem('BINANCE_API_ERROR', 503)
        return hourly_range(product, start, end)

    source.exchange_info, source.hourly_range = discover, flaky
    LiveCollector(s.db, s.evidence, source, clock, stop).run(history_hours=1)
    assert discovery == ['alpha', 'um']
    assert attempts == [*affected, 'GOODUSDT', 'BTCUSDT'] + list(affected) * 5
    assert stop.waits[:5] == [60] * 5 and stop.waits[-1] > 60
    assert stop.alerts[:4] == [{}] * 4 and not alert.exists()
    failure = stop.alerts[4]['collector']
    assert failure['code'] == 'BINANCE_API_ERROR' and failure['consecutive_failures'] == 5
    assert failure['last_failure']['instrument_id'] == 'BINANCE_ALPHA:ALPHA_743USDT:SPOT'
    with s.db.read() as db:
        runs = list(db.scalars(select(CollectionRun).order_by(CollectionRun.started_ms)))
        assert [run.status for run in runs] == ['incomplete'] * 5 + ['complete']
        assert all(run.data['published'] and run.data['markets']['um']['status'] == 'complete' for run in runs)
        assert len({run.data['snapshot_id'] for run in runs[:5]}) == 1
        first = db.get(Snapshot, runs[0].data['snapshot_id']).data['instruments']
        assert first['BINANCE_ALPHA:ALPHA_740USDT:SPOT']['zero_only']
        assert not first['BINANCE_ALPHA:GOODUSDT:SPOT']['zero_only']
        assert len(s.latest(db).data['datasets']) == 4


def test_ready_and_completed_hour_read_committed_state_under_sqlite_writer(live):
    s, clock, source, _ = live
    collector = LiveCollector(s.db, s.evidence, source, clock)
    report = collector.collect(history_hours=1)
    s.activate_ready()
    with s.db.engine.connect() as conn:
        conn.exec_driver_sql('PRAGMA busy_timeout=20')
    with closing(sqlite3.connect(s.db.engine.url.database)) as writer, TestClient(create_app(s)) as client:
        writer.execute('BEGIN IMMEDIATE')
        writer.execute("UPDATE service SET status='outage' WHERE id=1")
        response = client.get('/health/ready')
        assert response.status_code == 200 and response.json()['status'] == 'running'
        assert collector.collect(history_hours=1) == report
        writer.rollback()
    assert s.readiness()['ready']


def test_busy_probe_returns_503_without_tripping_service(live, monkeypatch):
    s, clock, source, _ = live
    LiveCollector(s.db, s.evidence, source, clock).collect(history_hours=1)
    s.activate_ready()

    def locked(db):
        raise OperationalError('SELECT', {}, sqlite3.OperationalError('database is locked'))

    with monkeypatch.context() as patch, TestClient(create_app(s)) as client:
        patch.setattr(s, 'latest', locked)
        response = client.get('/health/ready')
        assert response.status_code == 503
        assert response.json()['blockers'] == ['DATABASE_BUSY']
    assert s.readiness()['ready']


def test_collector_rules_outside_writer_and_atomic_publication(live):
    s, clock, source, _ = live
    collector = LiveCollector(s.db, s.evidence, source, clock)

    def resolve(product, now):
        with closing(sqlite3.connect(s.db.engine.url.database, timeout=0)) as writer:
            writer.execute('BEGIN IMMEDIATE')
            writer.rollback()
        return {'rate': '0.001'}

    source.alpha_fees.resolve = resolve
    with s.db.engine.begin() as conn:
        conn.exec_driver_sql("""CREATE TRIGGER fail_finish BEFORE UPDATE OF status ON collection_runs
                              WHEN NEW.status='complete' BEGIN SELECT RAISE(ABORT, 'test_finish'); END""")
    with pytest.raises(IntegrityError, match='test_finish'):
        collector.collect(history_hours=1)
    with s.db.read() as db:
        assert not s.latest(db)
        assert db.scalar(select(CollectionRun.status)) == 'failed'
        assert db.scalar(select(HourInput.id))
    with s.db.engine.begin() as conn:
        conn.exec_driver_sql('DROP TRIGGER fail_finish')
    assert collector.collect(history_hours=1)['published']
    assert len(source.calls) == 1


def test_busy_worker_and_collector_recover_without_outage(live):
    s, clock, source, alert = live
    collector = LiveCollector(s.db, s.evidence, source, clock)
    collector.collect(history_hours=1)
    s.activate_ready()

    def busy(*args):
        raise sqlite3.OperationalError('database is locked')

    s.pm_runtime.tick = busy
    stop = TimedStop(clock, 1, alert)
    run_worker(s, stop)
    assert stop.waits == [.2]
    assert s.readiness()['ready'] and not alert.exists()
    clock.advance(HOUR)
    discover = source.exchange_info
    source.exchange_info = busy
    with pytest.raises(Problem, match='DATABASE_BUSY'):
        collector.collect(history_hours=1)
    with s.db.read() as db:
        failed = db.scalar(select(CollectionRun).where(CollectionRun.status == 'failed'))
        assert failed.data['error'] == 'DATABASE_BUSY'
    source.exchange_info = discover
    assert collector.collect(history_hours=1)['published']
    assert s.readiness()['ready']


def test_busy_execution_expires_without_replay_or_outage(env):
    s, clock, _, users = env
    submit(s, clock, users['student1@example.test'])
    attempts = []

    def busy(claimed):
        attempts.append(claimed['id'])
        raise OperationalError('BEGIN IMMEDIATE', {}, sqlite3.OperationalError('database is locked'))

    s.execute = busy
    with pytest.raises(OperationalError):
        s.run_once()
    assert s.readiness()['ready']
    clock.advance(30001)
    assert not s.run_once() and len(attempts) == 1
    with s.db.read() as db:
        assert db.get(Job, attempts[0]).status == 'abandoned'
        assert db.get(Signal, attempts[0]).status == 'incomplete'


def test_minute_retry_across_hour_fifth_failure_alert_and_success_reset(live):
    s, clock, source, alert = live
    clock.advance(HOUR - 11000)
    first = clock()
    stop = TimedStop(clock, 7, alert)
    collector = LiveCollector(s.db, s.evidence, source, clock, stop)
    exchange_info = source.exchange_info
    calls = []

    def flaky(market):
        calls.append(clock())
        if len(calls) <= 6:
            raise Problem('BINANCE_NETWORK_UNAVAILABLE', 503, url='must-not-leak')
        return exchange_info(market)

    source.exchange_info = flaky
    collector.run(history_hours=1)
    assert calls == [first + n * 60000 for n in range(7)]
    assert stop.waits[:6] == [60] * 6 and stop.waits[-1] > 60
    assert stop.alerts[:4] == [{}] * 4
    for n in (5, 6):
        assert stop.alerts[n-1] == {'collector': {
            'time': iso(calls[n-1]), 'code': 'BINANCE_NETWORK_UNAVAILABLE',
            'consecutive_failures': n,
            'last_failure': {'source': 'collector', 'market': 'alpha', 'cutoff_ms': calls[n-1] // HOUR * HOUR},
        }}
    assert collector.fetches.failures['collector'] == 0
    assert not alert.exists()


def test_success_breaks_failure_streak_even_when_collection_raises(live):
    s, clock, source, alert = live
    stop = TimedStop(clock, 9, alert)
    collector = LiveCollector(s.db, s.evidence, source, clock, stop)
    exchange_info = source.exchange_info

    def intermittent(market):
        if len(stop.waits) == 4:
            return exchange_info(market)
        raise TimeoutError('do not expose upstream request details')

    source.exchange_info = intermittent
    collector.run(history_hours=1)
    assert stop.waits[:4] == stop.waits[5:] == [60] * 4
    assert stop.waits[4] > 60
    assert collector.fetches.failures['collector'] == 4
    assert not any(stop.alerts)
    with s.db.transaction() as db:
        statuses = list(db.scalars(select(CollectionRun.status).order_by(CollectionRun.started_ms)))
        assert statuses == ['failed'] * 4 + ['complete'] + ['failed'] * 4


def test_partial_publish_isolated_symbol_and_historical_gap_retried(live):
    s, clock, source, alert = live
    cutoff = clock() // HOUR * HOUR
    source.exchange_info = lambda market: {'symbols': [symbol('AUSDT'), symbol('BUSDT')]}
    hourly_range = source.hourly_range
    attempts = []

    def flaky(product, start, end):
        attempts.append((product['symbol'], clock()))
        if product['symbol'] == 'AUSDT' and len(attempts) <= 1:
            raise Problem('BINANCE_API_ERROR', 503)
        rows = hourly_range(product, start, end)
        if product['symbol'] == 'AUSDT' and len(attempts) == 3:
            del rows[cutoff - HOUR]
        return rows

    source.hourly_range = flaky
    stop = TimedStop(clock, 3, alert)
    LiveCollector(s.db, s.evidence, source, clock, stop).run(history_hours=3)
    assert stop.waits[:2] == [60, 60] and stop.waits[2] > 60
    assert [name for name, _ in attempts] == ['AUSDT', 'BUSDT', 'AUSDT', 'AUSDT']
    assert not alert.exists()
    with s.db.transaction() as db:
        reports = [run.data for run in db.scalars(select(CollectionRun).order_by(CollectionRun.started_ms))]
        assert all(report['published'] for report in reports)
        products = db.get(Snapshot, reports[0]['snapshot_id']).data['instruments']
        assert products['BINANCE_ALPHA:AUSDT:SPOT']['zero_only']
        assert not products['BINANCE_ALPHA:BUSDT:SPOT']['zero_only']
        assert reports[1]['markets']['alpha']['errors'][0]['cutoff_ms'] == cutoff - HOUR
        assert not reports[2]['markets']['alpha']['errors']
        assert len(list(db.scalars(select(HourInput)))) == 6


@pytest.mark.parametrize('embedded', [True, False])
def test_worker_waits_for_pm_retry_without_tripping(live, embedded):
    s, clock, source, alert = live
    LiveCollector(s.db, s.evidence, source, clock).collect(history_hours=1)
    stop = TimedStop(clock, 6, alert)
    calls = []

    def tick():
        calls.append(clock())
        if len(calls) <= 5:
            raise Problem('BINANCE_HTTP_ERROR', 503)

    s.pm_runtime.tick = tick
    run_worker(s, stop, embedded=embedded)
    assert stop.waits == [60] * 5 + [.2]
    assert stop.alerts[:4] == [{}] * 4
    assert stop.alerts[4]['worker']['consecutive_failures'] == 5
    assert s.readiness()['ready'] and not alert.exists()


def test_missing_valuation_defers_grades_without_blocking_jobs(live):
    s, clock, source, alert = live
    LiveCollector(s.db, s.evidence, source, clock).collect(history_hours=1)
    stop = TimedStop(clock, 3, alert)
    grades, jobs = [], []

    def publish(snapshot_id):
        grades.append(clock())
        if len(grades) == 1:
            raise Problem('MISSING_VALUATION', 503, instrument_id='one')

    def run_job():
        jobs.append(clock())
        if len(jobs) == 2:
            clock.advance(59600)

    s.publish_equity, s.run_once = publish, run_job
    run_worker(s, stop, embedded=True)
    assert len(jobs) == 3 and grades == [jobs[0], jobs[0] + 60000]
    assert s.readiness()['ready'] and not alert.exists()


def test_alerts_survive_another_source_recovering_and_clear_on_restart(live):
    s, clock, _, alert = live
    collector = MarketFetch(s.db, s.evidence)
    for _ in range(5):
        collector.failed('collector', 'MISSING_MARK_HOUR', clock())
        s.fetches.failed('worker', 'BINANCE_NETWORK_UNAVAILABLE', clock())
        clock.advance(60000)
    assert set(json.loads(alert.read_text('utf-8'))) == {'worker', 'collector'}
    s.fetches.succeeded('worker')
    assert set(json.loads(alert.read_text('utf-8'))) == {'collector'}
    MarketFetch(s.db, s.evidence).succeeded('collector')
    assert not alert.exists()


@pytest.mark.parametrize('reason', ['BINANCE_NETWORK_UNAVAILABLE', 'BINANCE_API_ERROR', 'MISSING_CLOSED_HOUR'])
def test_resume_persisted_outage_aborts_both_job_states_once(live, reason):
    s, clock, source, _ = live
    LiveCollector(s.db, s.evidence, source, clock).collect(history_hours=1)
    s.activate_ready()
    with s.db.transaction() as db:
        state = db.get(Service, 1)
        state.status, state.reason = 'outage', reason
        epoch = state.epoch
        for n, status in enumerate(('pending', 'running'), 1):
            db.add(Signal(id=status, signal_id=status, account_id='one', sequence=n, body={}, raw='{}',
                          body_hash='test', channel='api', received_ms=clock(), status='accepted'))
            db.flush()
            db.add(Job(id=status, account_id='one', service_epoch=epoch, execution_epoch=1,
                       generation=n, deadline_ms=clock()+30000, status=status))
    s.activate_ready()
    s.activate_ready()
    assert s.readiness()['ready'] and not s.run_once()
    with s.db.transaction() as db:
        assert db.get(Service, 1).epoch == epoch + 1
        for model in (Job, Signal):
            assert list(db.scalars(select(model.status))) == ['aborted', 'aborted']
        audits = [r.data for r in db.scalars(select(Record).where(Record.kind == 'service_audit'))
                  if r.data['actor'] == 'system/auto_resume']
        assert len(audits) == 1 and audits[0]['status'] == 'running' and audits[0]['epoch'] == epoch + 1


def test_auto_resume_requires_fresh_snapshot_and_verified_product(live):
    s, clock, source, _ = live
    collector = LiveCollector(s.db, s.evidence, source, clock)
    collector.collect(history_hours=1)
    s.trip('BINANCE_NETWORK_UNAVAILABLE')
    s.restart_boundary()
    clock.advance(4500001)
    s.activate_ready()
    assert s.readiness()['status'] == 'outage'
    source.holes = {clock() // HOUR * HOUR}
    collector.collect(history_hours=1)
    s.activate_ready()
    assert 'NO_PRODUCT_WITH_VERIFIED_INPUTS' in s.readiness()['blockers']
    assert s.readiness()['status'] == 'outage'
    source.holes.clear()
    clock.advance(1)
    collector.collect(history_hours=1)
    s.activate_ready()
    assert s.readiness()['ready']


@pytest.mark.parametrize('reason', ['maintenance', 'BINANCE_NETWORK_UNAVAILABLE', 'LEDGER_CORRUPT',
                                    'EVIDENCE_CORRUPT', 'BINANCE_UNKNOWN_ERROR'])
def test_manual_or_fatal_outage_never_resumes(live, reason):
    s, clock, source, _ = live
    LiveCollector(s.db, s.evidence, source, clock).collect(history_hours=1)
    s.trip('BINANCE_NETWORK_UNAVAILABLE')
    if reason in ('maintenance', 'BINANCE_NETWORK_UNAVAILABLE'):
        s.set_status({'role': 'admin', 'email': 'operator@example.test'}, 'outage', reason)
    else:
        s.trip(reason)
    s.restart_boundary()
    s.activate_ready()
    with s.db.transaction() as db:
        state = db.get(Service, 1)
        assert (state.status, state.reason) == ('outage', reason)


def test_collector_evidence_corruption_needs_operator_even_after_success(live, monkeypatch):
    s, clock, source, alert = live
    collector = LiveCollector(s.db, s.evidence, source, clock, on_fatal=s.trip)
    s.trip('BINANCE_NETWORK_UNAVAILABLE')
    put = s.evidence.put

    def corrupt_hour(value):
        if value['kind'] == 'hour_input':
            raise Problem('EVIDENCE_CORRUPT', 503)
        return put(value)

    with monkeypatch.context() as patch:
        patch.setattr(s.evidence, 'put', corrupt_hour)
        with pytest.raises(Problem, match='EVIDENCE_CORRUPT'):
            collector.collect(history_hours=1)
    assert collector.collect(history_hours=1)['published']
    s.activate_ready()
    with s.db.transaction() as db:
        state = db.get(Service, 1)
        assert (state.status, state.reason) == ('outage', 'EVIDENCE_CORRUPT')
        assert not s.live_blockers(db)
    assert not alert.exists()


def test_single_book_failure_is_terminal_only_for_that_job(env):
    s, clock, _, users = env
    user = users['student1@example.test']
    book = s.market.book
    calls = []

    def flaky(instrument):
        calls.append(clock())
        if len(calls) == 1:
            raise Problem('BINANCE_API_ERROR', 503)
        return book(instrument)

    s.market.book = flaky
    for n, advance in enumerate((0, 59999, 10000), 1):
        clock.advance(advance)
        submit(s, clock, user, sequence=n, weights={'BINANCE_ALPHA:ALPHA_TESTUSDT:SPOT': '0.01'})
        assert s.run_once() and s.readiness()['ready']
        assert not s.run_once()
    assert len(calls) == 2 and calls[1] - calls[0] >= 60000
    with s.db.transaction() as db:
        assert list(db.scalars(select(Signal.status).order_by(Signal.sequence))) == ['failed', 'failed', 'completed']
