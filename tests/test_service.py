import json
from concurrent.futures import ThreadPoolExecutor
import pytest
from sqlalchemy import select, func, text
from paper.common import Problem, dec, iso
from paper.storage import Signal, Job, Order, Ledger, Record, Service, Credential
from paper.service import TradingService
from paper.cli import provision_sandbox
from paper.collector import sandbox_snapshot
from conftest import submit, body_for


def counts(service):
    with service.db.transaction() as db:
        return [db.scalar(select(func.count()).select_from(model)) for model in (Signal, Job, Order, Ledger)]


def test_duplicate_canonical_body_and_conflict(env):
    service, clock, keys, users = env
    student = users['student1@example.test']
    (_, code), body = submit(service, clock, student)
    assert code == 202
    body['targets'].reverse()
    for row in body['targets']: row['weight'] = '0.1000'
    assert service.submit(student, json.dumps(body))[1] == 200
    assert counts(service) == [1,1,0,0]
    body['targets'][0]['weight']='0.2'
    with pytest.raises(Problem, match='IDEMPOTENCY_CONFLICT'):
        service.submit(student, json.dumps(body))


def test_exact_ten_second_interval_across_web_api(env):
    s, clock, _, users = env; u=users['student1@example.test']
    submit(s,clock,u)
    clock.advance(9999)
    with pytest.raises(Problem,match='MIN_SIGNAL_INTERVAL'):
        s.submit(u,json.dumps(body_for(s,clock,u,2)),channel='web')
    clock.advance(1)
    s.submit(u,json.dumps(body_for(s,clock,u,2)),channel='web')
    assert counts(s)[:2]==[2,2]


def test_single_book_evidence_and_teacher_same_database(env):
    s, clock, _, users=env;u=users['student1@example.test']
    submit(s,clock,u);assert s.run_once();assert not s.run_once()
    assert len(s.market.calls)==2
    result=s.detail(u,u['account_id'],'test-1')
    assert result['status']=='completed'
    for order in result['orders']:
        evidence=s.evidence_for(u,order['execution_snapshot_id'])
        assert 'bids' not in evidence and 'asks' not in evidence
        assert 'levels' in evidence['trial'] and evidence['trial']['side'] in ('asks','bids')
    own=s.summary(u,u['account_id'])
    teacher=s.summary(users['teacher@example.test'],u['account_id'])
    assert own==teacher and own['version']==2


def test_depth_failure_zero_fills_no_fee_and_full_side_saved(env):
    s,clock,_,users=env;u=users['student1@example.test']
    alpha=next(i for i in s.contract(u,u['account_id'])['instruments'] if i['market']=='alpha')['id']
    submit(s,clock,u,weights={alpha:'2'});s.run_once()
    order=s.detail(u,u['account_id'],'test-1')['orders'][0]
    assert order['result']['failure']=='depth_insufficient' and order['result']['quantity']=='0'
    assert s.summary(u,u['account_id'])['state']['cash']=='10000'
    assert len(s.evidence_for(u,order['execution_snapshot_id'])['trial']['levels'])==3
    assert counts(s)[-1]==0


def test_no_generated_keeps_previous_target(env):
    s,clock,_,users=env;u=users['student1@example.test']
    submit(s,clock,u);clock.advance(10000)
    body=body_for(s,clock,u,2);body.update(status='not_generated',targets=[],reason_code='missing_data',reason='test',data_snapshot_id=None,data_cutoff_at=None)
    assert s.submit(u,json.dumps(body))[1]==201
    s.run_once();assert s.detail(u,u['account_id'],'test-1')['status']=='completed'
    assert counts(s)[:2]==[2,1]


def test_outage_blocks_reads_retries_and_recovery_never_replays(env):
    s,clock,_,users=env;u=users['student1@example.test'];admin=users['admin@example.test']
    (_, _),body=submit(s,clock,u)
    s.set_status(admin,'outage','test')
    for call in (lambda:s.submit(u,json.dumps(body)),lambda:s.summary(u,u['account_id']),s.run_once):
        with pytest.raises(Problem,match='EXCHANGE_UNAVAILABLE'):call()
    s.set_status(admin,'running','test recovery')
    assert not s.run_once() and counts(s)[-1]==0
    assert s.submit(u,json.dumps(body))[0]['status']=='aborted'


def test_outage_during_network_prevents_commit(env):
    s,clock,_,users=env;u=users['student1@example.test'];submit(s,clock,u)
    original=s.market.book
    def book(instrument):
        result=original(instrument)
        s.set_status(users['admin@example.test'],'outage','race test')
        return result
    s.market.book=book;s.run_once()
    assert counts(s)[-1]==0


def test_storage_failure_stops_exchange_without_fill(env,monkeypatch):
    s,clock,_,users=env;submit(s,clock,users['student1@example.test'])
    def fail(*args):raise OSError('disk full')
    monkeypatch.setattr(s.evidence,'put',fail)
    with pytest.raises(OSError):s.run_once()
    assert counts(s)[-1]==0 and s.readiness()['status']=='outage'


def test_two_workers_execute_once(env):
    s,clock,_,users=env;submit(s,clock,users['student1@example.test'])
    with ThreadPoolExecutor(2) as pool:list(pool.map(lambda _:s.run_once(),range(2)))
    assert counts(s)==[1,1,2,2] and len(s.market.calls)==2


def test_crashed_sampling_job_never_fetches_again(env):
    s,clock,_,users=env;submit(s,clock,users['student1@example.test']);assert s.claim()
    clock.advance(30001);assert not s.run_once()
    assert s.market.calls==[] and counts(s)[-1]==0


def test_fifty_accounts_submit_simultaneously(env):
    s,clock,_,users=env
    extra=provision_sandbox(s,50)
    students=[u for u in users.values() if u['role']=='student']+[s.authenticate_key(k['key']) for k in extra if k['role']=='student']
    requests=[(u,json.dumps(body_for(s,clock,u))) for u in students]
    with ThreadPoolExecutor(20) as pool:
        result=list(pool.map(lambda item:s.submit(*item)[1],requests))
    assert len(result)==50 and set(result)=={202}
    assert counts(s)[:2]==[50,50]


def test_same_account_concurrent_retries_one_record(env):
    s,clock,_,users=env;u=users['student1@example.test'];raw=json.dumps(body_for(s,clock,u))
    with ThreadPoolExecutor(10) as pool:codes=list(pool.map(lambda _:s.submit(u,raw)[1],range(10)))
    assert codes.count(202)==1 and codes.count(200)==9 and counts(s)[:2]==[1,1]


def test_funding_late_event_uses_historical_position_and_revision(env):
    s,clock,_,users=env;u=users['student1@example.test'];perp='BINANCE_UM:BTCUSDT:PERP'
    submit(s,clock,u,weights={perp:'-0.2'});s.run_once();clock.advance(5000);effective=clock();clock.advance(5000)
    submit(s,clock,u,sequence=2,weights={perp:'0'});s.run_once()
    assert s.summary(u,u['account_id'])['state']['positions'][perp]['quantity']=='0'
    event={'instrument_id':perp,'effective_ms':effective,'rate':'0.0001','mark_price':'99000','revision':1,'source':'fixture://funding'}
    s.apply_funding(event);s.apply_funding(event)
    assert s.summary(u,u['account_id'])['state']['funding']=='0.198'
    s.apply_funding({**event,'revision':2,'rate':'0.0002'})
    assert s.summary(u,u['account_id'])['state']['funding']=='0.396'


def test_hour_boundary_excludes_same_time_fill(env):
    s,clock,_,users=env;u=users['student1@example.test']
    cutoff=(clock()//3600000+1)*3600000
    clock.value=cutoff;sandbox_snapshot(s.db,clock)
    submit(s,clock,u);s.run_once();ident=sandbox_snapshot(s.db,clock);s.publish_equity(ident)
    with s.db.transaction() as db:
        rows=list(db.scalars(select(Record).where(Record.kind=='hourly_equity')))
        own=[r for r in rows if r.data['account_id']==u['account_id']][0]
        assert own.data['equity']=='10000' and own.data['state']['positions']=={}


def test_append_only_db_guards(env):
    s,clock,_,users=env;submit(s,clock,users['student1@example.test']);s.run_once()
    with pytest.raises(Exception,match='append_only'):
        with s.db.transaction() as db:db.execute(text('DELETE FROM ledger'))
    assert counts(s)[-1]==2


def test_live_mode_cannot_use_synthetic_or_enable_pm(env):
    s,clock,_,users=env
    with pytest.raises(Problem,match='SYNTHETIC_SOURCE_FORBIDDEN'):
        TradingService(s.db,s.evidence,s.market,'live',clock)
    # A source without fixtures still cannot bypass missing verified inputs.
    live=TradingService(s.db,s.evidence,object(),'live',clock)
    with pytest.raises(Problem):live.contract(users['student1@example.test'],'DEV001')
    with pytest.raises(Problem,match='LIVE_INPUTS_NOT_READY'):
        live.set_status(users['admin@example.test'],'running','force')


def test_same_source_depth_cannot_be_reused_by_same_account(env):
    s,clock,_,users=env;u=users['student1@example.test']
    alpha='BINANCE_ALPHA:ALPHA_TESTUSDT:SPOT'
    original=s.market.book
    def fixed_book(instrument):
        book=original(instrument);book['source_update_id']='fixed';return book
    s.market.book=fixed_book
    submit(s,clock,u,weights={alpha:'0.8'});s.run_once();cash=s.summary(u,u['account_id'])['state']['cash']
    clock.advance(10000);submit(s,clock,u,sequence=2,weights={alpha:'1'});s.run_once()
    order=s.detail(u,u['account_id'],'test-2')['orders'][0]
    assert order['result']['failure']=='depth_insufficient'
    assert s.summary(u,u['account_id'])['state']['cash']==cash


def test_evidence_integrity_failure_is_detected(env):
    s,clock,_,users=env;u=users['student1@example.test'];submit(s,clock,u);s.run_once()
    sha=s.detail(u,u['account_id'],'test-1')['orders'][0]['execution_snapshot_id']
    import gzip
    (s.evidence.root/sha[:2]/(sha+'.json.gz')).write_bytes(gzip.compress(b'{}'))
    with pytest.raises(Problem,match='EVIDENCE_CORRUPT'):s.evidence_for(u,sha)


def test_same_millisecond_replay_uses_account_version_not_random_id(env):
    s,clock,_,users=env;u=users['student1@example.test'];submit(s,clock,u);s.run_once()
    with s.db.transaction() as db:
        from paper.storage import Account
        account=db.get(Account,u['account_id'])
        replay=s.state_before(db,account,clock()+1)
        assert replay==account.state


def test_funding_revision_conflict_even_without_positions(env):
    s,clock,_,users=env;clock.advance(1)
    event={'instrument_id':'BINANCE_UM:BTCUSDT:PERP','effective_ms':clock(),'rate':'0.0001','mark_price':'99000','revision':1,'source':'fixture://funding'}
    s.apply_funding(event)
    with pytest.raises(Problem,match='FUNDING_REVISION_CONFLICT'):s.apply_funding({**event,'rate':'0.0002'})


def test_restart_keeps_committed_fills_but_aborts_pending(env):
    s,clock,_,users=env;u=users['student1@example.test'];submit(s,clock,u);s.run_once()
    before=s.summary(u,u['account_id'])
    clock.advance(10000);submit(s,clock,u,sequence=2)
    s.restart_boundary()
    assert not s.run_once()
    assert s.summary(u,u['account_id'])['state']==before['state']
    assert s.detail(u,u['account_id'],'test-2')['status']=='aborted'


def test_account_intake_does_not_cancel_accepted_plan(env):
    s,clock,_,users=env;u=users['student1@example.test'];submit(s,clock,u)
    s.set_intake(users['teacher@example.test'],u['account_id'],False)
    s.run_once();assert s.detail(u,u['account_id'],'test-1')['status']=='completed'
    clock.advance(10000)
    with pytest.raises(Problem,match='INTAKE_CLOSED'):submit(s,clock,u,sequence=2)
