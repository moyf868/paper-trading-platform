from fastapi.testclient import TestClient
from sqlalchemy import select, func
from paper.api import create_app
from paper.data_center import seed_sandbox_klines
from paper.storage import Snapshot, Record, Account, Ledger
from paper.common import digest
from conftest import submit

ALPHA='BINANCE_ALPHA:ALPHA_TESTUSDT:SPOT'
PERP='BINANCE_UM:BTCUSDT:PERP'


def setup(env):
    s,clock,keys,users=env
    seed_sandbox_klines(s.db,clock)
    client=TestClient(create_app(s))
    headers={k['email']:{'Authorization':'Bearer '+k['key']} for k in keys}
    return s,clock,users,client,headers


def test_shared_hourly_catalog_and_exact_raw_fields(env):
    s,clock,users,c,h=setup(env)
    a=c.get('/api/v3/data/summary',headers=h['student1@example.test'])
    b=c.get('/api/v3/data/summary',headers=h['teacher@example.test'])
    assert a.status_code==200 and a.json()==b.json()
    assert a.json()['stored_product_hours']==48
    data=c.get('/api/v3/data/klines',params={'instrument_id':ALPHA},headers=h['student1@example.test']).json()
    assert len(data['items'])==24 and data['missing_open_ms']==[] and data['synthetic']
    row=data['items'][0]
    assert row['close']=='10' and row['raw'][4]=='10' and row['source'].startswith('fixture:')


def test_window_gaps_and_no_mark_fallback(env):
    s,clock,users,c,h=setup(env);auth=h['student1@example.test']
    r=c.get('/api/v3/data/klines',params={'instrument_id':ALPHA,'hours':72},headers=auth).json()
    assert len(r['items'])==24 and len(r['missing_open_ms'])==48
    assert c.get('/api/v3/data/klines',params={'instrument_id':ALPHA,'kind':'mark'},headers=auth).status_code==422
    r=c.get('/api/v3/data/klines',params={'instrument_id':PERP,'kind':'mark'},headers=auth).json()
    assert len(r['items'])==24 and all(x['volume'] is None for x in r['items'])
    assert c.get('/api/v3/data/klines',params={'instrument_id':ALPHA,'hours':9999},headers=auth).status_code==422


def test_student_private_teacher_all_books_and_filter(env):
    s,clock,users,c,h=setup(env)
    for email in ['student1@example.test','student2@example.test']:
        submit(s,clock,users[email]);s.run_once()
    student=c.get('/api/v3/data/order-books',headers=h['student1@example.test']).json()
    teacher=c.get('/api/v3/data/order-books',headers=h['teacher@example.test']).json()
    assert student['total']==2 and teacher['total']==4
    assert {o['account_id'] for o in student['items']}=={'DEV001'}
    selected=c.get('/api/v3/data/order-books',params={'account_id':'DEV002','limit':1},headers=h['teacher@example.test']).json()
    assert selected['total']==2 and len(selected['items'])==1
    sha=selected['items'][0]['evidence_hash']
    assert c.get('/api/v3/data/order-books/'+sha,headers=h['student1@example.test']).status_code==404
    assert c.get('/api/v3/data/order-books/'+sha,headers=h['teacher@example.test']).status_code==200
    assert c.get('/api/v3/data/order-books',params={'account_id':'DEV002'},headers=h['student1@example.test']).status_code==404
    with s.db.transaction() as db:db.get(Account,'DEV002').course='other-course'
    assert c.get('/api/v3/data/order-books/'+sha,headers=h['teacher@example.test']).status_code==404
    assert c.get('/api/v3/data/order-books',headers=h['teacher@example.test']).json()['total']==2


def test_failed_book_has_trial_but_no_actual_allocations(env):
    s,clock,users,c,h=setup(env)
    submit(s,clock,users['student1@example.test'],weights={ALPHA:'2'});s.run_once()
    items=c.get('/api/v3/data/order-books',params={'status':'failed'},headers=h['student1@example.test']).json()['items']
    data=c.get('/api/v3/data/order-books/'+items[0]['evidence_hash'],headers=h['student1@example.test']).json()
    assert data['result']['quantity']=='0' and data['actual_allocations']==[]
    assert all(row['cumulative_actual']=='0' and row['actual']=='0' for row in data['level_details'])
    assert len(data['evidence']['trial']['levels'])==3
    assert any(a['trial_quantity']!='0' for a in data['evidence']['trial']['allocations'])


def test_chart_fixtures_are_idempotent_do_not_change_ledger(env):
    s,clock,users,c,h=setup(env)
    before=s.summary(users['student1@example.test'],'DEV001')['state']
    seed_sandbox_klines(s.db,clock)
    with s.db.transaction() as db:
        assert db.scalar(select(func.count()).select_from(Record).where(Record.kind=='sandbox_kline'))==48
        assert db.scalar(select(func.count()).select_from(Ledger))==0
    assert s.summary(users['student1@example.test'],'DEV001')['state']==before


def test_stored_evidence_revision_selected_and_identity_checked(env):
    s,clock,users,c,h=setup(env);end=clock()//3600000*3600000
    with s.db.transaction() as db:original=db.scalar(select(Snapshot));payload=dict(original.data)
    raw=[end-3600000,'10','13','9','12','123',end-1,'1400',10,'0','0','0']
    sha=s.evidence.put({'instrument_id':ALPHA,'cutoff_ms':end,'data':{'trade_kline':raw,'endpoint':'fixture://mock-official-adapter'}})
    with s.db.transaction() as db:db.add(Snapshot(id='revision-2',universe_version=original.universe_version,cutoff_ms=end,published_ms=clock()+1,data={**payload,'datasets':{ALPHA:sha}}))
    r=c.get('/api/v3/data/klines',params={'instrument_id':ALPHA,'hours':1},headers=h['student1@example.test']).json()
    assert len(r['items'])==1 and r['items'][0]['close']=='12' and r['items'][0]['version']=='revision-2'
    assert r['items'][0]['evidence_hash']==sha


def test_outage_and_unauthenticated_data_are_blocked(env):
    s,clock,users,c,h=setup(env)
    assert c.get('/api/v3/data/summary').status_code==401
    s.set_status(users['admin@example.test'],'outage','test')
    for path in ['/api/v3/data/summary','/api/v3/data/order-books','/api/v3/data/klines?instrument_id='+ALPHA]:
        assert c.get(path,headers=h['student1@example.test']).status_code==503
