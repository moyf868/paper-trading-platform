"""Settlement recovery and real risk-state transitions using deterministic fixtures."""
from copy import deepcopy
import json
import pytest
from sqlalchemy import select,func
from paper.common import Problem,dec,digest
from paper.storage import Account,Ledger,Record,Signal,Job
from paper.pm_runtime import DAY,load_policy
from paper.market import SANDBOX_INSTRUMENTS
from paper.service import initial_state
from conftest import submit
from test_pm import rules

ALPHA,UM=list(SANDBOX_INSTRUMENTS)

def negative_account(s,clock):
    midnight=(clock()//DAY+1)*DAY
    with s.db.transaction() as db:
        a=db.get(Account,'DEV001')
        before=deepcopy(a.state); after=deepcopy(before);after['cash']='-1500'
        after['positions'][UM]={'quantity':'0.1','average':'100000'}
        a.state=after;a.version+=1
        db.add(Ledger(id='fixture-loss',account_id=a.id,event_key='fill:fixture-loss',kind='fill',
            effective_ms=clock(),recorded_ms=clock(),data={'instrument_id':UM,'before':before,'after':after,'account_version':a.version}))
    clock.value=midnight+1000
    return midnight

def fresh_snapshot(s,clock):
    from paper.collector import sandbox_snapshot
    sandbox_snapshot(s.db,clock)

def test_midnight_funding_precedes_interest_and_late_correction_cascades(env):
    s,clock,_,users=env; midnight=negative_account(s,clock);fresh_snapshot(s,clock)
    event={'effective_ms':midnight,'rate':'0.001','free_threshold':'1000','vip_level':0,'source':'fixture://interest'}
    funding={'instrument_id':UM,'effective_ms':midnight,'rate':'0.01','mark_price':'100000','revision':1,'source':'fixture://funding'}
    s.apply_funding(funding);s.apply_interest(event);s.apply_interest(event)
    assert s.summary(users['student1@example.test'],'DEV001')['state']['interest']=='0.6'
    s.apply_funding({**funding,'rate':'0.02','revision':2});s.apply_interest(event)
    state=s.summary(users['student1@example.test'],'DEV001')['state']
    assert state['interest']=='0.7' and state['cash']=='-1700.7'
    with s.db.transaction() as db:
        assert db.scalar(select(func.count()).select_from(Ledger).where(Ledger.kind=='interest'))==2
        assert s.state_before(db,db.get(Account,'DEV001'),clock())['cash']==state['cash']

def test_continuous_funding_closed_position_and_restart_idempotency(env):
    s,clock,_,users=env;u=users['student1@example.test']
    submit(s,clock,u,weights={UM:'0.1'});s.run_once()
    effective=clock()+1000;clock.advance(10000)
    submit(s,clock,u,sequence=2,weights={UM:'0'});s.run_once()
    calls=[]
    def funding(product,start,end):
        calls.append((start,end))
        return [{'symbol':'BTCUSDT','fundingTime':effective,'fundingRate':'0.001','markPrice':'100000'}]
    s.market.funding=funding
    s.pm_runtime.settlement()
    before=s.summary(u,u['account_id'])['state']
    from paper.pm_runtime import PMRuntime
    PMRuntime(s).settlement()
    assert s.summary(u,u['account_id'])['state']==before
    assert dec(before['funding'])<0 and len(calls)==2

def test_failed_funding_apply_does_not_advance_cursor(env,monkeypatch):
    s,clock,_,users=env;submit(s,clock,users['student1@example.test'],weights={UM:'0.1'});s.run_once()
    clock.advance(1000)
    s.market.funding=lambda p,a,b:[{'symbol':'BTCUSDT','fundingTime':clock(),'fundingRate':'0.01','markPrice':'100000'}]
    def fail(event):raise OSError('disk full')
    monkeypatch.setattr(s,'apply_funding',fail)
    with pytest.raises(OSError):s.pm_runtime.settlement()
    assert s.pm_runtime.latest_checkpoint('funding:'+UM) is None

def test_outage_makes_no_upstream_calls_or_risk_orders(env):
    s,clock,_,users=env;s.trip('test')
    s.market.funding=lambda *a:pytest.fail('network during outage')
    with pytest.raises(Problem,match='EXCHANGE_UNAVAILABLE'):s.pm_runtime.tick()

def policy():
    return {'version':'test-only','maximum_negative_usdt':'1000','auto_exchange_target_fraction':'0.9',
            'insurance_model':'reviewed_simulated_default_fund'}

def risk_inputs(s,clock,cash='100',q='0.1'):
    products=deepcopy(SANDBOX_INSTRUMENTS);products[UM]['raw_rules']={'liquidationFee':'0.01'}
    bundle=rules();bundle['captured_ms']=clock();bundle['evidence_hash']=s.evidence.put({'fixture':'rules'})
    for row in bundle['indices'].values():row['time']=clock()
    marks={UM:{'price':'100000','time':clock()}}
    with s.db.transaction() as db:
        a=db.get(Account,'DEV001');a.state={**initial_state(),'cash':cash,'positions':{UM:{'quantity':q,'average':'100000'}}}
        version=a.version
    return products,bundle,marks,version

def test_system_liquidation_uses_single_book_and_shared_teacher_history(env):
    s,clock,_,users=env
    products,bundle,marks,version=risk_inputs(s,clock,cash='1000')
    s.pm_runtime.execute_action('DEV001',version,'liquidation',products,bundle,marks,policy())
    u=users['student1@example.test'];teacher=users['teacher@example.test']
    assert s.market.calls==[UM]
    state=s.summary(u,'DEV001')['state']
    assert state['positions'][UM]['quantity']=='0'
    assert dec(state['liquidation_fees'])>0
    rows=s.signals(u,'DEV001')['items'];assert rows[0]['source_channel']=='system'
    detail=s.detail(u,'DEV001',rows[0]['signal_id'])
    assert detail==s.detail(teacher,'DEV001',rows[0]['signal_id'])
    evidence=s.evidence_for(u,detail['orders'][0]['execution_snapshot_id'])
    assert evidence['system_action']=='liquidation' and evidence['trial']['side']=='bids'

def test_liquidation_partial_visible_book_remains_pending(env):
    s,clock,_,users=env
    products,bundle,marks,version=risk_inputs(s,clock,cash='10000',q='2')
    s.pm_runtime.execute_action('DEV001',version,'liquidation',products,bundle,marks,policy())
    state=s.summary(users['student1@example.test'],'DEV001')['state']
    assert state['positions'][UM]['quantity']=='0.7'
    check=s.pm_runtime.latest_checkpoint('risk:DEV001')
    assert not check['finished']
    with pytest.raises(Problem,match='RISK_ACTION_IN_PROGRESS'):
        submit(s,clock,users['student1@example.test'],sequence=2)

def test_auto_exchange_reduces_debt_and_does_not_sell_ineligible_alpha(env):
    s,clock,_,users=env
    products,bundle,marks,version=risk_inputs(s,clock,cash='-1500',q='0')
    with s.db.transaction() as db:
        a=db.get(Account,'DEV001');state=deepcopy(a.state);state['positions'][ALPHA]={'quantity':'100','average':'10'};a.state=state
    s.pm_runtime.execute_action('DEV001',version,'auto_exchange',products,bundle,marks,policy())
    state=s.summary(users['student1@example.test'],'DEV001')['state']
    assert -dec(state['cash'])<=900
    assert dec(state['positions'][ALPHA]['quantity'])<100

def test_stale_account_risk_plan_cannot_trade(env):
    s,clock,_,users=env;products,bundle,marks,version=risk_inputs(s,clock)
    s.pm_runtime.execute_action('DEV001',version-1,'liquidation',products,bundle,marks,policy())
    assert not s.market.calls

def test_missing_policy_is_not_treated_as_unlimited_credit(env):
    _,clock,_,_=env
    from paper.pm_runtime import DEFAULT_POLICY
    with pytest.raises(Problem,match='MAXIMUM_NEGATIVE_RULE_UNVERIFIED'):load_policy(clock(),path=DEFAULT_POLICY)
