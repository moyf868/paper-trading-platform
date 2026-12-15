"""Controlled HTTP contract tests, NOT evidence of successful real upstream calls."""
import json
from copy import deepcopy
import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, func
from paper.api import create_app
from paper.common import now_ms, iso, Problem
from paper.market import Binance
from paper.live_collector import LiveCollector, HOUR
from paper.storage import Database, EvidenceStore, Account, Credential, Order, Ledger, Service
from paper.service import TradingService, initial_state, key_hash
from test_market import symbol


@pytest.fixture
def live_alpha(tmp_path):
    clock=lambda:now_ms()
    fixture={'depth':'100000','crossed':False,'book_calls':0}
    cutoff=clock()//HOUR*HOUR
    def http(request):
        assert request.method=='GET'
        path=request.url.path
        if path.endswith('get-exchange-info'):
            return httpx.Response(200,json={'symbols':[symbol(f'ALPHA_{i}USDT',baseAsset=f'ALPHA_{i}') for i in range(1,4)]})
        if path.endswith('/token/list'):
            return httpx.Response(200,json=[{'alphaId':f'ALPHA_{i}','chainId':'1' if i==2 else '56','contractAddress':f'0x{i}'} for i in range(1,4)])
        if path.endswith('klines'):
            rows=[] if request.url.params['symbol']=='ALPHA_3USDT' else [[cutoff-HOUR,'10','11','9','10','100',cutoff-1,'1000',10,'50','500','0']]
            return httpx.Response(200,json=rows)
        if path.endswith('fullDepth'):
            fixture['book_calls']+=1
            return httpx.Response(200,json={'lastUpdateId':9007199254740993,'bids':[['10.02' if fixture['crossed'] else '9.99',fixture['depth']]],'asks':[['10.01',fixture['depth']]]})
        raise AssertionError(path)
    market=Binance(transport=httpx.MockTransport(http));market.enabled_markets=('alpha',)
    db=Database('sqlite:///'+str(tmp_path/'live.db'));db.initialize('live')
    s=TradingService(db,EvidenceStore(tmp_path/'evidence'),market,'live',clock)
    with db.transaction() as session:
        for name in ('one','two'):
            session.add(Account(id=name,course='course',email=name+'@example.test',state=initial_state(),created_ms=clock()))
        session.flush()
        for name,role in [('one','student'),('two','student'),('teacher','teacher'),('admin','admin')]:
            session.add(Credential(key_hash=key_hash(name),email=name+'@example.test',role=role,course='course',account_id=name if role=='student' else None))
    LiveCollector(db,s.evidence,market,clock).collect(cutoff,1)
    s.activate_ready()
    yield s,fixture
    db.engine.dispose()


def payload(s,user):
    contract=s.contract(user,'one');t=now_ms()
    body={k:contract[k] for k in ('account_id','schema_version','account_mode','strategy_id','strategy_version','rule_version','data_snapshot_id','universe_version','data_cutoff_at')}
    return {**body,'signal_id':'controlled-http','sequence':1,'generated_at':iso(t),'valid_from':iso(t),
            'expires_at':iso(t+60000),'status':'target','targets':[{'instrument_id':i['id'],'weight':'0.01' if not i['zero_only'] else '0'} for i in contract['instruments']]}


def test_full_catalog_and_explicit_zero_only_inputs(live_alpha):
    s,_=live_alpha;u=s.authenticate_key('one');c=s.contract(u,'one')
    assert len(c['instruments'])==3
    assert sum(not i['zero_only'] for i in c['instruments'])==1
    body=payload(s,u);body['targets'][1]['weight']='0.01'
    with pytest.raises(Problem,match='PRODUCT_NOT_READY'):s.submit(u,json.dumps(body))
    assert s.readiness()['ready']


@pytest.mark.parametrize('channel',['web','api'])
def test_cookie_and_bearer_same_ledger_teacher_and_evidence(live_alpha,channel):
    s,f=live_alpha;u=s.authenticate_key('one')
    with TestClient(create_app(s,local_http=True)) as client:
        if channel=='web':
            login=client.post('/api/v3/login',json={'email':'one@example.test','key':'one'}).json()
            headers={'X-Portal-Role':'student','Origin':'http://127.0.0.1:8000','X-CSRF-Token':login['csrf']}
        else:headers={'Authorization':'Bearer one'}
        body=payload(s,u)
        assert client.post('/api/v3/signals',json=body,headers=headers).status_code==202
        assert client.post('/api/v3/signals',json=body,headers=headers).json()['duplicate']
        s.run_once()
        own=client.get('/api/v3/accounts/one/summary',headers=headers).json()
        teacher=client.get('/api/v3/teacher/courses/course/accounts',headers={'Authorization':'Bearer teacher'}).json()['items']
        assert own==next(i for i in teacher if i['account_id']=='one')
        assert own['state']['positions']['BINANCE_ALPHA:ALPHA_1USDT:SPOT']['quantity']=='9.999'
        detail=client.get('/api/v3/accounts/one/signals/controlled-http',headers=headers).json()
        assert detail['source_channel']==channel and detail['status']=='completed'
        sha=detail['orders'][0]['execution_snapshot_id']
        evidence=s.evidence_for(u,sha)
        assert evidence['fee_rule']['rate']=='0.0001' and evidence['trial']['side']=='asks'
        assert client.get('/api/v3/evidence/'+sha,headers={'Authorization':'Bearer two'}).status_code==404
        assert f['book_calls']==1


def test_insufficient_depth_zero_fill_and_preserved_side(live_alpha):
    s,f=live_alpha;f['depth']='1';u=s.authenticate_key('one')
    s.submit(u,json.dumps(payload(s,u)));s.run_once()
    order=s.detail(u,'one','controlled-http')['orders'][0]
    assert order['result']['failure']=='depth_insufficient' and order['result']['quantity']=='0'
    assert s.summary(u,'one')['state']['cash']=='10000'
    assert s.evidence_for(u,order['execution_snapshot_id'])['trial']['levels']==[['10.01','1']]


def test_held_unavailable_product_is_not_silently_ignored(live_alpha):
    s,_=live_alpha;u=s.authenticate_key('one')
    with s.db.transaction() as db:
        a=db.get(Account,'one');state=deepcopy(a.state)
        state['positions']['BINANCE_ALPHA:ALPHA_3USDT:SPOT']={'quantity':'1','average':'10'}
        a.state=state
    with pytest.raises(Problem,match='HELD_PRODUCT_INPUTS_NOT_READY'):s.submit(u,json.dumps(payload(s,u)))


def test_restart_publisher_reuses_real_inputs_without_retimestamping(live_alpha):
    s,_=live_alpha
    collector=LiveCollector(s.db,s.evidence,s.market,s.clock)
    with s.db.transaction() as db:
        before=s.latest(db);prior=(before.id,before.cutoff_ms)
    assert collector.publish_stored()==prior[0]
    collector.clock=lambda:now_ms()+3600001
    assert collector.publish_stored() is None


def test_crossed_book_audit_outage_and_restart_never_resumes(live_alpha):
    s,f=live_alpha;f['crossed']=True;u=s.authenticate_key('one')
    s.submit(u,json.dumps(payload(s,u)));s.run_once()
    with s.db.transaction() as db:
        order=db.scalar(select(Order));assert order.status=='failed'
        assert db.scalar(select(func.count()).select_from(Ledger))==0
        assert db.get(Service,1).reason=='CROSSED_BOOK'
        evidence=s.evidence.get(order.evidence_hash)
        assert evidence['validation_quotes']['bid'][0][0]=='10.02'
        assert evidence['trial']['levels']==[]
    s.restart_boundary();s.activate_ready()
    assert s.readiness()['status']=='outage'


def test_interest_idempotency_historical_cash_and_replay(env):
    s,clock,_,users=env
    u=users['student1@example.test'];day=(clock()//86400000+1)*86400000
    with s.db.transaction() as db:
        a=db.get(Account,u['account_id']);before=deepcopy(a.state);after=deepcopy(before)
        ident='BINANCE_UM:BTCUSDT:PERP';before['positions'][ident]={'quantity':'0','average':None}
        after['positions'][ident]={'quantity':'0','average':None};after['cash']='-1500';after['realized']='-11500'
        a.state=after;a.version+=1
        db.add(Ledger(id='loss-fixture',account_id=a.id,event_key='loss-fixture',kind='fill',effective_ms=day-1,recorded_ms=clock(),
            data={'instrument_id':ident,'before':before,'after':after,'account_version':a.version}))
    clock.value=day+1000
    event={'effective_ms':day,'rate':'0.0002','free_threshold':'1000','vip_level':0,'source':'fixture://interest'}
    s.apply_interest(event);s.apply_interest(event)
    assert s.summary(u,u['account_id'])['state']['cash']=='-1500.1'
    with s.db.transaction() as db:
        a=db.get(Account,u['account_id']);assert s.state_before(db,a,day+1)['cash']=='-1500.1'
        assert db.scalar(select(func.count()).select_from(Ledger).where(Ledger.account_id==a.id,Ledger.kind=='interest'))==1
    with pytest.raises(Problem,match='INTEREST_SOURCE_CONFLICT'):s.apply_interest({**event,'rate':'0.0003'})
