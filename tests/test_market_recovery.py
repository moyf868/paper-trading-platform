"""No network or real waits. The database, evidence and bot file live in tmp_path."""
import json
import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError, OperationalError

from conftest import Clock, submit
from test_live_collection import live_env
from test_market import symbol
from paper import live_collector
from paper.api import create_app
from paper.common import Problem, dec, fmt, iso
from paper.data_center import DataCenter
from paper.live_collector import HOUR, LiveCollector
from paper.market_recovery import MarketFetch
from paper.storage import Account, CollectionRun, HourInput, Job, Ledger, Record, Service, Signal, Snapshot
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


@pytest.mark.parametrize('missing', [False, True])
def test_startup_snapshot_without_complete_run_reuses_only_covered_inputs(live, monkeypatch, missing):
    s, clock, source, _ = live
    collector = LiveCollector(s.db, s.evidence, source, clock)
    hourly_range = source.hourly_range
    source.exchange_info = lambda market: {'symbols': [symbol('AUSDT'), symbol('BUSDT')]}

    def interrupted(*args):
        raise RuntimeError('stop before publication')

    with monkeypatch.context() as patch:
        if missing:
            patch.setattr(source, 'hourly_range', lambda p, a, b: {} if p['symbol'] == 'BUSDT' else hourly_range(p, a, b))
        patch.setattr(collector, '_finish', interrupted)
        with pytest.raises(RuntimeError, match='stop before publication'):
            collector.collect(history_hours=1)
    sid = collector.publish_stored()
    assert sid
    source.calls.clear()
    source.exchange_info = source.alpha_observations = lambda *args: pytest.fail('unexpected rediscovery')
    restarted = LiveCollector(s.db, s.evidence, source, clock)
    report = restarted.collect(history_hours=1)
    assert report['published'] and report['markets']['alpha']['latest_hours'] == 2
    assert (sid != report['snapshot_id']) == missing
    assert [i for i, _, _ in source.calls] == (['BINANCE_ALPHA:BUSDT:SPOT'] if missing else [])
    with s.db.read() as db:
        assert sorted(db.scalars(select(CollectionRun.status))) == (['complete', 'failed'] if missing else ['failed'])


def test_publication_between_read_and_claim_does_not_open_second_run(live):
    s, clock, source, _ = live
    collector = LiveCollector(s.db, s.evidence, source, clock)
    claim = collector._claim
    winner = []

    def publish_first(*args):
        winner.append(LiveCollector(s.db, s.evidence, source, clock).collect(history_hours=1))
        return claim(*args)

    collector._claim = publish_first
    result = collector.collect(history_hours=1)
    assert winner == [result] and len(source.calls) == 1
    with s.db.read() as db:
        assert list(db.scalars(select(CollectionRun.status))) == ['complete']


def test_startup_recovery_defers_only_contention(live, monkeypatch):
    s, clock, source, _ = live
    collector = LiveCollector(s.db, s.evidence, source, clock)

    def busy():
        raise sqlite3.OperationalError('database is locked')

    def broken():
        raise sqlite3.OperationalError('disk I/O error')

    monkeypatch.setattr(collector, '_recover_snapshot', busy)
    assert collector.publish_stored() is None
    monkeypatch.setattr(collector, '_recover_snapshot', broken)
    with pytest.raises(sqlite3.OperationalError, match='disk I/O error'):
        collector.publish_stored()


@pytest.mark.parametrize('market', ['alpha', 'um'])
def test_metadata_retry_does_not_rediscover_or_rescan_hours(live, market):
    s, clock, source, alert = live
    stop = TimedStop(clock, 2, alert)
    calls = []
    discover, observe = source.exchange_info, source.alpha_observations

    def flaky(*args):
        calls.append('metadata')
        if not stop.waits:
            raise Problem('BINANCE_NETWORK_UNAVAILABLE', 503)
        return observe() if market == 'alpha' else 'verified-brackets'

    def once(market):
        calls.append('discover')
        return discover(market)

    source.enabled_markets, source.exchange_info = (market,), once
    if market == 'alpha':
        source.alpha_observations = flaky
    else:
        source.public_rules = SimpleNamespace(refresh_brackets=flaky, course=None, product_blockers=lambda product: [])
        source.um_fee = lambda product: {'rate': '0.001'}
        source.pm_blockers = lambda: []
    LiveCollector(s.db, s.evidence, source, clock, stop).run(history_hours=1)
    assert calls.count('discover') == 1 and calls.count('metadata') == 2
    assert len(source.calls) == 1 and stop.waits[0] == 60 and stop.waits[1] > 60


def test_persistent_symbol_api_errors_get_one_repair_then_yield_to_next_hour(live):
    s, clock, source, alert = live
    source.enabled_markets = ('alpha', 'um')
    discovery, attempts = [], []
    affected = ('ALPHA_740USDT', 'ALPHA_743USDT')
    hourly_range = source.hourly_range
    stop = TimedStop(clock, 3, alert)
    cutoff = clock() // HOUR * HOUR

    def discover(market):
        discovery.append((market, clock()))
        names = (*affected, 'GOODUSDT') if market == 'alpha' else ('BTCUSDT',)
        return {'symbols': [symbol(name) for name in names]}

    def flaky(product, start, end):
        attempts.append(product['symbol'])
        if product['symbol'] in affected and end == cutoff:
            raise Problem('BINANCE_API_ERROR', 503)
        return hourly_range(product, start, end)

    source.exchange_info, source.hourly_range = discover, flaky
    collector = LiveCollector(s.db, s.evidence, source, clock, stop)
    for _ in range(5):
        collector.fetches.failed('collector', 'DATABASE_BUSY', clock())
    collector.run(history_hours=2)
    assert discovery == [(market, now) for now in (cutoff + 1000, cutoff + HOUR + 5000)
                         for market in ('alpha', 'um')]
    all_products = [*affected, 'GOODUSDT', 'BTCUSDT']
    assert attempts == all_products + list(affected) + all_products
    assert stop.waits[0] == 60 and stop.waits[1] > 60
    assert not any(stop.alerts) and collector.fetches.failures['collector'] == 0
    with s.db.read() as db:
        runs = list(db.scalars(select(CollectionRun).order_by(CollectionRun.started_ms)))
        assert [run.status for run in runs] == ['incomplete', 'incomplete', 'complete']
        assert all(run.data['published'] and run.data['markets']['um']['status'] == 'complete' for run in runs)
        assert runs[0].data['snapshot_id'] == runs[1].data['snapshot_id']
        assert [e['code'] for e in runs[1].data['markets']['alpha']['errors']] == ['BINANCE_API_ERROR'] * 2
        first = db.get(Snapshot, runs[0].data['snapshot_id']).data['instruments']
        assert first['BINANCE_ALPHA:ALPHA_740USDT:SPOT']['zero_only']
        assert not first['BINANCE_ALPHA:GOODUSDT:SPOT']['zero_only']
        assert len(s.latest(db).data['datasets']) == 4
        assert len(list(db.scalars(select(HourInput).where(HourInput.cutoff_ms == cutoff)))) == 4


def test_claim_contention_does_not_count_or_create_runs(live, monkeypatch, caplog):
    s, clock, source, alert = live
    pauses = []
    monkeypatch.setattr(live_collector, 'WRITE_TIMEOUT_MS', 1)
    monkeypatch.setattr(live_collector, 'time', SimpleNamespace(sleep=pauses.append))
    with closing(sqlite3.connect(s.db.engine.url.database)) as writer:
        writer.execute('BEGIN IMMEDIATE')
        stop = TimedStop(clock, 6, alert)
        collector = LiveCollector(s.db, s.evidence, source, clock, stop, on_fatal=s.trip)
        collector.run(history_hours=1)
        assert stop.waits == [60] * 6 and not any(stop.alerts)
        assert not collector.fetches.failures.get('collector') and not source.calls
        assert pauses == list(live_collector.WRITE_BACKOFF) * 6
        assert caplog.text.count('operation=_claim') == 1
        with s.db.read() as db:
            assert db.scalar(select(CollectionRun.id)) is None
            assert db.get(Service, 1).status == 'not_ready'
        writer.rollback()
    collector.stop = TimedStop(clock, 1, alert)
    collector.run(history_hours=1)
    assert len(source.calls) == 1 and collector.stop.waits[0] > 60
    assert collector.fetches.failures['collector'] == 0


def test_active_lease_skips_writer_even_if_sqlite_is_busy(live, monkeypatch):
    s, clock, source, _ = live
    cutoff = clock() // HOUR * HOUR
    with s.db.transaction() as db:
        db.add(CollectionRun(id='peer', cutoff_ms=cutoff, started_ms=clock(), updated_ms=clock(),
                             status='collecting', data={}))
    with closing(sqlite3.connect(s.db.engine.url.database)) as writer:
        writer.execute('BEGIN IMMEDIATE')
        monkeypatch.setattr(s.db, 'transaction', lambda **kw: pytest.fail('active peer owns the lease'))
        with pytest.raises(Problem, match='COLLECTOR_ALREADY_RUNNING'):
            LiveCollector(s.db, s.evidence, source, clock).collect(history_hours=1)
    assert not source.calls


@pytest.mark.parametrize('one_recovers', [False, True])
def test_restarted_partial_hour_does_not_keep_claiming_under_writer(live, monkeypatch, one_recovers):
    s, clock, source, alert = live
    hourly_range = source.hourly_range
    rejected = {'BADUSDT', 'FLAKYUSDT'}
    source.exchange_info = lambda market: {'symbols': [symbol(name) for name in sorted(rejected | {'GOODUSDT'})]}

    def flaky(product, start, end):
        if product['symbol'] in rejected:
            raise Problem('BINANCE_API_ERROR', 503)
        return hourly_range(product, start, end)

    source.hourly_range = flaky
    first = LiveCollector(s.db, s.evidence, source, clock).collect(history_hours=1)
    s.activate_ready()
    clock.advance(10000)
    with monkeypatch.context() as patch:
        patch.setattr(s.db, 'transaction', lambda **kw: pytest.fail('repair is not due'))
        stop = TimedStop(clock, 1, alert)
        LiveCollector(s.db, s.evidence, source, clock, stop).run(history_hours=1)
        assert stop.waits == [50]
    # A busy writer must not cost four timeouts for a best-effort repair.
    with closing(sqlite3.connect(s.db.engine.url.database)) as writer:
        writer.execute('BEGIN IMMEDIATE')
        pauses = []
        monkeypatch.setattr(live_collector, 'WRITE_TIMEOUT_MS', 1)
        monkeypatch.setattr(live_collector, 'time', SimpleNamespace(sleep=pauses.append))
        stop = TimedStop(clock, 1, alert)
        LiveCollector(s.db, s.evidence, source, clock, stop).run(history_hours=1)
        assert not pauses and stop.waits[0] > 60 and s.readiness()['ready']
    clock.value = first['cutoff_ms'] + 120000
    if one_recovers:
        rejected.remove('FLAKYUSDT')
    second = LiveCollector(s.db, s.evidence, source, clock).collect(history_hours=1)
    assert (second['snapshot_id'] != first['snapshot_id']) == one_recovers
    clock.advance(60000)
    monkeypatch.setattr(s.db, 'transaction', lambda **kw: pytest.fail('already retried this publication'))
    stop = TimedStop(clock, 1, alert)
    LiveCollector(s.db, s.evidence, source, clock, stop).run(history_hours=1)
    assert stop.waits[0] > 60 and not alert.exists()
    with s.db.read() as db:
        assert list(db.scalars(select(CollectionRun.status))) == ['incomplete', 'incomplete']


def test_unusable_snapshot_api_errors_still_alert(live):
    s, clock, source, alert = live

    def unavailable(*args):
        raise Problem('BINANCE_API_ERROR', 503)

    source.hourly_range = unavailable
    stop = TimedStop(clock, 5, alert)
    LiveCollector(s.db, s.evidence, source, clock, stop).run(history_hours=1)
    assert stop.waits == [60] * 5 and stop.alerts[:4] == [{}] * 4
    assert stop.alerts[4]['collector']['consecutive_failures'] == 5
    assert stop.alerts[4]['collector']['code'] == 'BINANCE_API_ERROR'


def test_symbol_rejection_does_not_mask_failed_market_metadata(live):
    s, clock, source, alert = live
    hourly_range = source.hourly_range
    source.exchange_info = lambda market: {'symbols': [symbol('BADUSDT'), symbol('GOODUSDT')]}

    def flaky(product, start, end):
        if product['symbol'] == 'BADUSDT':
            raise Problem('BINANCE_API_ERROR', 503)
        return hourly_range(product, start, end)

    def offline():
        raise Problem('BINANCE_NETWORK_UNAVAILABLE', 503)

    source.hourly_range, source.alpha_observations = flaky, offline
    stop = TimedStop(clock, 5, alert)
    LiveCollector(s.db, s.evidence, source, clock, stop).run(history_hours=1)
    assert stop.waits == [60] * 5 and stop.alerts[:4] == [{}] * 4
    assert stop.alerts[4]['collector']['code'] == 'BINANCE_NETWORK_UNAVAILABLE'
    assert len(source.calls) == 1


def test_pending_gap_yields_to_pm_writer_and_retries_without_charging_failure(live, monkeypatch, caplog):
    s, clock, source, alert = live
    collector = LiveCollector(s.db, s.evidence, source, clock)
    cutoff = clock() // HOUR * HOUR
    source.holes.add(cutoff - HOUR)
    assert collector.collect(history_hours=2)['published']
    source.holes.clear()
    clock.advance(60000)
    pauses = []
    monkeypatch.setattr(live_collector, 'WRITE_TIMEOUT_MS', 1)
    monkeypatch.setattr(live_collector, 'time', SimpleNamespace(sleep=pauses.append))
    for _ in range(4):
        collector.fetches.failed('collector', 'MISSING_CLOSED_HOUR', clock())
    with s.db.transaction(operation='pm.checkpoint'):
        collector.stop = TimedStop(clock, 2, alert)
        collector.run(history_hours=2)
        assert not pauses and collector.stop.waits == [60, 60]
        assert collector.fetches.failures['collector'] == 4 and not alert.exists()
        assert caplog.text.count('writer=pm.checkpoint held_ms=') == 1
    assert s.db.sqlite_writer() == 'unobserved'
    collector.stop = TimedStop(clock, 1, alert)
    collector.run(history_hours=2)
    assert collector.stop.waits[0] > 60 and collector.fetches.failures['collector'] == 0
    assert source.calls[-1][1:] == (cutoff - 2 * HOUR, cutoff - HOUR)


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


def test_idle_live_worker_and_reads_never_reserve_sqlite_writer(live, live_env, monkeypatch):
    s, clock, source, alert = live
    user = live_env[2]
    LiveCollector(s.db, s.evidence, source, clock).collect(history_hours=1)
    s.activate_ready()

    def unexpected_writer(*args, **kwargs):
        pytest.fail('idle worker, probe or read model attempted BEGIN IMMEDIATE')

    monkeypatch.setattr(s.db, 'transaction', unexpected_writer)
    stop = TimedStop(clock, 2, alert)
    run_worker(s, stop)
    assert stop.waits == [.2, .2] and s.readiness()['ready']
    assert s.summary(user, 'one')['account_id'] == 'one'
    product = s.contract(user, 'one')['instruments'][0]
    assert len(DataCenter(s).klines(user, product['id'], 'trade', 1)['items']) == 1


def test_funding_replay_uses_reader_and_rechecks_concurrent_account_change(env, monkeypatch):
    s, clock, _, users = env
    user = users['student1@example.test']
    instrument = 'BINANCE_UM:BTCUSDT:PERP'
    submit(s, clock, user, weights={instrument: '0.1'})
    s.run_once()
    clock.advance(1)
    funding = dict(instrument_id=instrument, effective_ms=clock(), rate='0.001',
                   mark_price='100000', revision=1, source='fixture://funding')
    replay = s.state_before
    changed = []

    def concurrent_correction(db, account, cutoff):
        state = replay(db, account, cutoff)
        if account.id == user['account_id'] and not changed:
            # A second writer must be able to commit while history is replayed.
            with s.db.transaction(busy_timeout_ms=0) as writer:
                current = writer.get(Account, account.id)
                current.version += 1
                current.state = {**current.state, 'cash': fmt(dec(current.state['cash']) - 1), 'interest': '1'}
                writer.add(Ledger(id='late', account_id=account.id, event_key='late', kind='interest',
                                  effective_ms=cutoff - 1, recorded_ms=clock(), data={'amount': '1'}))
            changed.append(account.id)
        return state

    monkeypatch.setattr(s, 'state_before', concurrent_correction)
    s.apply_funding(funding)
    assert changed == [user['account_id']]
    with s.db.read() as db:
        account = db.get(Account, user['account_id'])
        entry = db.scalars(select(Ledger).where(Ledger.kind == 'funding')).one()
        assert account.version == 3 and account.state['interest'] == '1'
        assert entry.data['amount'] == '-1'
        assert account.state == replay(db, account, clock() + 1)

    def unexpected(*args, **kwargs):
        pytest.fail('committed funding must not replay history or reserve a writer')

    monkeypatch.setattr(s, 'state_before', unexpected)
    monkeypatch.setattr(s.db, 'transaction', unexpected)
    s.apply_funding(funding)
    with pytest.raises(Problem, match='FUNDING_REVISION_CONFLICT'):
        s.apply_funding({**funding, 'rate': '0.002'})


@pytest.mark.parametrize('operation', ['_claim', '_store_hours', '_finish'])
def test_collector_waits_for_funding_without_failing_or_repeating_requests(live, monkeypatch, caplog, operation):
    s, clock, source, alert = live
    stop = TimedStop(clock, 1, alert)
    collector = LiveCollector(s.db, s.evidence, source, clock, stop, on_fatal=s.trip)
    monkeypatch.setattr(live_collector, 'WRITE_TIMEOUT_MS', 1)
    monkeypatch.setattr(live_collector, 'WRITE_BACKOFF', (0, 0, 0))
    ready, locked = threading.Event(), threading.Event()
    write = getattr(collector, operation)

    def collide(*args, **kwargs):
        ready.set()
        assert locked.wait(3)
        return write(*args, **kwargs)

    monkeypatch.setattr(collector, operation, collide)
    with ThreadPoolExecutor(1) as pool:
        collecting = pool.submit(collector.run, history_hours=1)
        assert ready.wait(3)
        with s.db.transaction(operation='apply_funding'):
            locked.set()
            # Hold the actual SQLite writer past all four short timeouts.
            with pytest.raises(TimeoutError):
                collecting.result(timeout=.1)
        collecting.result(timeout=3)

    assert len(source.calls) == 1 and stop.waits[0] > 60
    assert not alert.exists() and collector.fetches.failures['collector'] == 0
    assert 'Collector SQLite busy' not in caplog.text
    with s.db.read() as db:
        assert list(db.scalars(select(CollectionRun.status))) == ['complete']
        assert db.scalar(select(HourInput.id)) and db.scalar(select(Snapshot.id))


def test_equity_replay_leaves_sqlite_writer_available_to_collector(live, monkeypatch):
    s, clock, source, _ = live
    report = LiveCollector(s.db, s.evidence, source, clock).collect(history_hours=1)
    s.activate_ready()
    with s.db.transaction() as db:
        db.get(Account, 'one').created_ms = report['cutoff_ms'] - HOUR
    state_before = s.state_before
    checked = []

    def replay(*args):
        with closing(sqlite3.connect(s.db.engine.url.database, timeout=0)) as writer:
            writer.execute('BEGIN IMMEDIATE')
            checked.append(True)
            writer.rollback()
        return state_before(*args)

    s.state_before = replay
    s.publish_equity(report['snapshot_id'])
    assert checked
    monkeypatch.setattr(s.db, 'transaction', lambda **kw: pytest.fail('no changed equity to publish'))
    s.publish_equity(report['snapshot_id'])
    with s.db.read() as db:
        assert len(list(db.scalars(select(Record.id).where(Record.kind == 'hourly_equity')))) == 1


def test_equity_publication_rechecks_concurrent_ledger_correction(live):
    s, clock, source, _ = live
    report = LiveCollector(s.db, s.evidence, source, clock).collect(history_hours=1)
    s.activate_ready()
    cutoff = report['cutoff_ms']
    with s.db.transaction() as db:
        db.get(Account, 'one').created_ms = cutoff - HOUR
    state_before = s.state_before

    def corrected_during_replay(*args):
        state = state_before(*args)
        s.state_before = state_before
        with s.db.transaction() as db:
            account = db.get(Account, 'one')
            account.version += 1
            account.state = {**account.state, 'cash': '9999', 'interest': '1'}
            db.add(Ledger(id='late', event_key='late', account_id='one', kind='interest',
                          effective_ms=cutoff - 1, recorded_ms=clock(), data={'amount': '1'}))
        return state

    s.state_before = corrected_during_replay
    s.publish_equity(report['snapshot_id'])
    with s.db.read() as db:
        row = db.scalars(select(Record).where(Record.kind == 'hourly_equity')).one()
        assert row.data['equity'] == '9999' and row.data['state']['interest'] == '1'


def test_busy_worker_streak_includes_job_poll_and_clears_on_success(live):
    s, clock, source, alert = live
    LiveCollector(s.db, s.evidence, source, clock).collect(history_hours=1)
    stop = TimedStop(clock, 6, alert)

    def poll():
        if len(stop.waits) < 4:
            raise sqlite3.OperationalError('database is locked')
        if len(stop.waits) == 4:
            raise Problem('DATABASE_BUSY', 503)

    s.run_once = poll
    run_worker(s, stop)
    assert stop.waits == [.2] * 6 and stop.alerts[:4] == [{}] * 4
    assert stop.alerts[4]['worker']['code'] == 'DATABASE_BUSY'
    assert stop.alerts[4]['worker']['consecutive_failures'] == 5
    assert not alert.exists() and s.readiness()['ready']


@pytest.mark.parametrize('release_after', [1, 4])
def test_collector_retries_busy_batch_after_rollback_without_replaying_source(live, monkeypatch, release_after):
    s, clock, source, _ = live
    with s.db.engine.connect() as conn:
        original = conn.exec_driver_sql('PRAGMA busy_timeout').scalar_one()
    monkeypatch.setattr(live_collector, 'WRITE_TIMEOUT_MS', 1)
    pauses = []
    hourly_range = source.hourly_range
    with closing(sqlite3.connect(s.db.engine.url.database)) as writer:
        def collide(*args):
            writer.execute('BEGIN IMMEDIATE')
            return hourly_range(*args)

        def release(delay):
            pauses.append(delay)
            if len(pauses) == release_after:
                writer.rollback()

        source.hourly_range = collide
        monkeypatch.setattr(live_collector, 'time', SimpleNamespace(sleep=release))
        report = LiveCollector(s.db, s.evidence, source, clock).collect(history_hours=33)
    assert pauses == list(live_collector.WRITE_BACKOFF[:release_after])
    assert len(source.calls) == 1 and report['markets']['alpha']['stored_hours'] == 33
    with s.db.engine.connect() as conn:
        assert conn.exec_driver_sql('PRAGMA busy_timeout').scalar_one() == original
    with s.db.read() as db:
        assert len(list(db.scalars(select(HourInput.id)))) == 33
        assert list(db.scalars(select(CollectionRun.status))) == ['complete']


def test_busy_after_snapshot_insert_retries_entire_publication_once(live, monkeypatch):
    s, clock, source, _ = live
    pauses = []
    monkeypatch.setattr(live_collector, 'time', SimpleNamespace(sleep=pauses.append))

    def fail_first_insert(conn, cursor, statement, parameters, context, executemany):
        if not pauses and statement.startswith('INSERT INTO research_snapshots'):
            raise OperationalError('INSERT', {}, sqlite3.OperationalError('database table is locked: research_snapshots'))

    event.listen(s.db.engine, 'after_cursor_execute', fail_first_insert)
    try:
        report = LiveCollector(s.db, s.evidence, source, clock).collect(history_hours=1)
    finally:
        event.remove(s.db.engine, 'after_cursor_execute', fail_first_insert)
    assert pauses == [live_collector.WRITE_BACKOFF[0]] and len(source.calls) == 1
    with s.db.read() as db:
        assert list(db.scalars(select(Snapshot.id))) == [report['snapshot_id']]
        assert list(db.scalars(select(CollectionRun.status))) == ['complete']


@pytest.mark.skipif(os.name != 'posix', reason='uses the POSIX alert directory lock')
def test_exhausted_writer_counts_once_after_network_failures_and_releases_own_lease(live, monkeypatch):
    s, clock, source, alert = live
    collector = LiveCollector(s.db, s.evidence, source, clock, on_fatal=s.trip)
    collector.collect(history_hours=1)
    s.activate_ready()
    clock.advance(HOUR)
    pauses = []
    monkeypatch.setattr(live_collector, 'WRITE_TIMEOUT_MS', 1)
    monkeypatch.setattr(live_collector, 'time', SimpleNamespace(sleep=pauses.append))
    discover, hourly_range = source.exchange_info, source.hourly_range

    with closing(sqlite3.connect(s.db.engine.url.database)) as writer:
        class ReleaseAfterAlert(TimedStop):
            def wait(self, seconds):
                stopped = super().wait(seconds)
                if len(self.waits) == 5:
                    assert s.readiness()['ready']
                    writer.rollback()
                return stopped

        stop = collector.stop = ReleaseAfterAlert(clock, 6, alert)

        def offline(market):
            if len(stop.waits) < 4:
                raise Problem('BINANCE_NETWORK_UNAVAILABLE', 503)
            return discover(market)

        def locked(*args):
            if len(stop.waits) == 4:
                writer.execute('BEGIN IMMEDIATE')
            return hourly_range(*args)

        source.exchange_info, source.hourly_range = offline, locked
        collector.run(history_hours=1)

    # The batch and its failure marker each have a bounded retry budget.
    assert pauses == list(live_collector.WRITE_BACKOFF) * 2
    assert stop.waits[:5] == [60] * 5 and stop.waits[-1] > 60
    assert stop.alerts[:4] == [{}] * 4
    assert stop.alerts[4]['collector']['code'] == 'DATABASE_BUSY'
    assert stop.alerts[4]['collector']['consecutive_failures'] == 5
    assert not alert.exists() and collector.fetches.failures['collector'] == 0
    with s.db.read() as db:
        failed = db.scalar(select(CollectionRun).where(CollectionRun.status == 'failed'))
        assert failed.data['error'] == 'DATABASE_BUSY'
        assert db.get(Service, 1).status == 'running'


def test_heartbeat_keeps_lease_during_blocking_request(live, monkeypatch):
    s, clock, source, _ = live
    collector = LiveCollector(s.db, s.evidence, source, clock)
    competing = LiveCollector(s.db, s.evidence, source, clock)
    hourly_range, progress = source.hourly_range, collector.progress
    renewed = threading.Event()
    start = clock()
    monkeypatch.setattr(live_collector, 'HEARTBEAT_SECONDS', .01)

    def observed(rid, data=None):
        now = clock()
        progress(rid, data)
        if data is None and now >= start + 90000:
            renewed.set()

    def blocked(*args):
        clock.advance(90000)
        assert renewed.wait(3)
        clock.advance(35000)
        with pytest.raises(Problem, match='COLLECTOR_ALREADY_RUNNING'):
            competing.collect(history_hours=1)
        with s.db.read() as db:
            run = db.scalar(select(CollectionRun))
            assert run.updated_ms >= start + 90000 and run.status == 'collecting'
            assert run.data['markets']['alpha']['expected'] == 1
        return hourly_range(*args)

    collector.progress, source.hourly_range = observed, blocked
    assert collector.collect(history_hours=1)['published']
    with s.db.read() as db:
        assert list(db.scalars(select(CollectionRun.status))) == ['complete']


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


@pytest.mark.parametrize('reason', ['BINANCE_NETWORK_UNAVAILABLE', 'BINANCE_API_ERROR', 'MISSING_CLOSED_HOUR',
                                    'DATABASE_BUSY'])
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


@pytest.mark.parametrize('reason', ['maintenance', 'BINANCE_NETWORK_UNAVAILABLE', 'DATABASE_BUSY', 'LEDGER_CORRUPT',
                                    'EVIDENCE_CORRUPT', 'BINANCE_UNKNOWN_ERROR'])
def test_manual_or_fatal_outage_never_resumes(live, reason):
    s, clock, source, _ = live
    LiveCollector(s.db, s.evidence, source, clock).collect(history_hours=1)
    s.trip('BINANCE_NETWORK_UNAVAILABLE')
    if reason in ('maintenance', 'BINANCE_NETWORK_UNAVAILABLE', 'DATABASE_BUSY'):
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
