from copy import deepcopy
import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, func
from paper.common import Problem, digest
from paper.market import Binance
from paper.live_collector import LiveCollector, HOUR, missing_ranges
from paper.storage import Database, EvidenceStore, HourInput, Snapshot, Account, Credential, CollectionRun
from paper.service import TradingService, initial_state, key_hash
from paper.api import create_app
from paper.data_center import DataCenter
from test_market import symbol


class PublicSource:
    normalize_universe = Binance.normalize_universe
    def __init__(self):
        self.calls = []
        self.restricted = False
        self.holes = set()
        self.no_mark = False
    def exchange_info(self, market):
        if market == 'um' and self.restricted:
            raise Problem('BINANCE_LOCATION_RESTRICTED', 503)
        return {'symbols': [symbol('ALPHA_1USDT' if market == 'alpha' else 'BTCUSDT')]}
    def alpha_observations(self):
        return [{'alphaId': 'ALPHA_1', 'symbol': 'TOKEN'}]
    def hourly_range(self, instrument, start, end):
        self.calls.append((instrument['id'], start, end))
        rows = {}
        for hour in range(start+HOUR, end+1, HOUR):
            if hour in self.holes:
                continue
            raw = [hour-HOUR, '9', '11', '8', '10', '23.123456789123', hour-1, '230', 7, '11', '110', '0']
            data = {'trade_kline': raw, 'endpoint': 'https://example.test/exchange', 'received_ms': end}
            if instrument['market'] == 'um' and not self.no_mark:
                data['mark_kline'] = raw[:4] + ['9.5'] + raw[5:]
            rows[hour] = data
        return rows


@pytest.fixture
def live_env(tmp_path):
    clock = lambda: 1796623260000
    database = Database('sqlite:///' + str(tmp_path/'live.db'))
    database.initialize('live')
    source = PublicSource()
    service = TradingService(database, EvidenceStore(tmp_path/'evidence'), source, 'live', clock)
    with database.transaction() as db:
        db.add(Account(id='one', course='course', email='one@example.test', state=initial_state(), created_ms=clock()))
        db.flush()
        db.add(Credential(key_hash=key_hash('test-key'), email='one@example.test', account_id='one', role='student', course='course'))
    user = service.authenticate_key('test-key')
    yield service, source, user, clock()//HOUR*HOUR
    database.engine.dispose()


def test_real_collection_is_idempotent_and_resumes_after_restart(live_env):
    service, source, user, cutoff = live_env
    c = LiveCollector(service.db, service.evidence, source, service.clock)
    first = c.collect(cutoff, 24)
    assert first['published']
    with service.db.transaction() as db:
        assert db.scalar(select(func.count()).select_from(HourInput)) == 48
        snapshot = db.get(Snapshot, first['snapshot_id'])
        assert snapshot.data['prices']['BINANCE_UM:BTCUSDT:PERP'] == '9.5'
        assert snapshot.data['synthetic'] is False
    calls = len(source.calls)
    again = LiveCollector(service.db, service.evidence, source, service.clock).collect(cutoff, 24)
    assert again['snapshot_id'] == first['snapshot_id'] and len(source.calls) == calls
    with service.db.transaction() as db:
        assert db.scalar(select(func.count()).select_from(Snapshot)) == 1
    service.clock = lambda: cutoff+HOUR+1000
    second = LiveCollector(service.db, service.evidence, source, service.clock).collect(cutoff+HOUR, 24)
    assert all(end-start == HOUR for _, start, end in source.calls[-2:])
    source.restricted = True
    service.clock = lambda: cutoff+HOUR+2000
    assert LiveCollector(service.db, service.evidence, source, service.clock).collect(cutoff+HOUR, 24) == second
    view = DataCenter(service).summary(user)
    assert view['markets']['um']['latest_hours'] == 1
    assert 'error' not in view['markets']['um']
    service.clock = lambda: cutoff+2*HOUR+1000
    LiveCollector(service.db, service.evidence, source, service.clock).collect(cutoff+2*HOUR, 24)
    view = DataCenter(service).summary(user)
    assert view['markets']['um']['latest_hours'] == 0
    assert view['markets']['um']['error'] == 'BINANCE_LOCATION_RESTRICTED'


def test_restricted_market_keeps_real_alpha_visible_but_does_not_publish(live_env):
    service, source, user, cutoff = live_env
    source.restricted = True
    result = LiveCollector(service.db, service.evidence, source, service.clock).collect(cutoff, 24)
    assert not result['published'] and result['markets']['um']['error'] == 'BINANCE_LOCATION_RESTRICTED'
    dc = DataCenter(service)
    summary = dc.summary(user)
    assert not summary['synthetic'] and not summary['research_ready'] and summary['stored_product_hours'] == 24
    data = dc.klines(user, summary['instruments'][0]['id'], 'trade', 24)
    assert len(data['items']) == 24 and data['items'][0]['volume'] == '23.123456789123'
    with TestClient(create_app(service)) as client:
        auth = {'Authorization': 'Bearer test-key'}
        assert client.get('/api/v3/data/summary', headers=auth).status_code == 200
        assert client.get('/api/v3/data/summary').status_code == 401
        assert client.post('/api/v3/signals', json={}, headers=auth).status_code == 503
    service.trip('test_outage')
    with pytest.raises(Problem, match='EXCHANGE_UNAVAILABLE'):
        dc.summary(user)


def test_holes_are_not_filled_and_missing_marks_are_not_substituted(live_env):
    service, source, user, cutoff = live_env
    source.holes = {cutoff-HOUR}
    source.no_mark = True
    c = LiveCollector(service.db, service.evidence, source, service.clock)
    result = c.collect(cutoff, 3)
    assert not result['published']
    with service.db.transaction() as db:
        assert db.scalar(select(func.count()).select_from(HourInput)) == 2
    dc = DataCenter(service)
    chart = dc.klines(user, 'BINANCE_ALPHA:ALPHA_1USDT:SPOT', 'trade', 3)
    assert chart['missing_open_ms'] == [cutoff-2*HOUR]
    source.no_mark, source.holes = False, set()
    assert c.collect(cutoff, 3)['published']
    with service.db.transaction() as db:
        assert db.scalar(select(func.count()).select_from(HourInput)) == 6


def test_backfill_requests_only_missing_ranges_up_to_499_hours():
    stored = {HOUR, 502 * HOUR, 504 * HOUR}
    assert list(missing_ranges(0, 505 * HOUR, stored)) == [
        (HOUR, 500 * HOUR), (500 * HOUR, 501 * HOUR),
        (502 * HOUR, 503 * HOUR), (504 * HOUR, 505 * HOUR),
    ]


def test_range_adapter_keeps_all_exchange_fields_and_rejects_open_or_duplicate_bars():
    cutoff = 1796623200000
    raw = [str(cutoff-HOUR), '9', '11', '8', '10', '23.123456789123', str(cutoff-1), '230', '7', '11', '110', '0']
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={'code': '000000', 'data': [raw]})
    client = Binance(transport=httpx.MockTransport(handler))
    instrument = {'id': 'BINANCE_ALPHA:ALPHA_1USDT:SPOT', 'symbol': 'ALPHA_1USDT', 'market': 'alpha'}
    result = client.hourly_range(instrument, cutoff-HOUR, cutoff)
    assert result[cutoff]['trade_kline'] == raw
    assert seen[0].url.params['interval'] == '1h' and seen[0].url.params['endTime'] == str(cutoff-1)
    raw[6] = str(cutoff)
    with pytest.raises(Problem, match='INVALID_KLINE_TIME'):
        client.hourly_range(instrument, cutoff-HOUR, cutoff)


def test_location_block_does_not_fallback_or_retry_book():
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(451, json={'msg': 'restricted location'})
    client = Binance(transport=httpx.MockTransport(handler))
    with pytest.raises(Problem, match='BINANCE_LOCATION_RESTRICTED'):
        client.book({'id': 'BINANCE_UM:BTCUSDT:PERP', 'symbol': 'BTCUSDT', 'market': 'um'})
    assert len(requests) == 1 and requests[0].url.host == 'fapi.binance.com'


def test_collector_cannot_write_real_rows_into_sandbox(env):
    service, clock, _, _ = env
    with pytest.raises(Problem, match='REAL_COLLECTION_REQUIRES_LIVE_DATABASE'):
        LiveCollector(service.db, service.evidence, PublicSource(), clock).collect(history_hours=1)


def test_collector_lease_prevents_duplicate_workers_and_fences_old_run(live_env):
    service, source, user, cutoff = live_env
    with service.db.transaction() as db:
        db.add(CollectionRun(id='old', cutoff_ms=cutoff, started_ms=service.clock(), updated_ms=service.clock(), status='collecting', data={}))
    c = LiveCollector(service.db, service.evidence, source, service.clock)
    with pytest.raises(Problem, match='COLLECTOR_ALREADY_RUNNING'):
        c.collect(cutoff, 1)
    c.clock = lambda: service.clock()+120000
    with pytest.raises(Problem, match='COLLECTOR_ALREADY_RUNNING'):
        c.collect(cutoff, 1)
    assert not source.calls
    c.clock = lambda: service.clock()+120001
    assert c.collect(cutoff, 1)['published']
    with service.db.transaction() as db:
        old = db.get(CollectionRun, 'old')
        assert old.status == 'interrupted' and old.updated_ms == c.clock()
        assert old.data['last_heartbeat_ms'] == service.clock()
    with pytest.raises(Problem, match='COLLECTOR_FENCED'):
        c.progress('old', {})


def test_live_service_rejects_synthetic_provider(live_env):
    from paper.market import SandboxMarket
    service, source, _, _ = live_env
    with pytest.raises(Problem, match='SYNTHETIC_SOURCE_FORBIDDEN'):
        TradingService(service.db, service.evidence, SandboxMarket(), 'live')
