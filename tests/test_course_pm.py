"""Controlled inputs for shared course PM; not a claim about live exchange fills."""
from copy import deepcopy
import json
import pytest
import httpx
from sqlalchemy import select
from paper.common import now_ms,iso,Problem,dec,digest
from paper.market import Binance,SANDBOX_INSTRUMENTS
from paper.public_rules import PublicRules,DEFAULT_COURSE,PM_INDEX_URL
from paper.pm_runtime import load_policy
from paper.pm import risk
from paper.service import TradingService,initial_state,key_hash
from paper.storage import Database,EvidenceStore,Account,Credential,Snapshot,Ledger
from conftest import Clock,submit

UM='BINANCE_UM:BTCUSDT:PERP'


def test_class_profile_freezes_parameters_but_not_market_prices():
    rules=PublicRules();now=now_ms();p=rules.profile(now)
    assert rules.get('pm_negative_limit',now)['values']['maximum_negative']=='5000000.00000000'
    future=now+400*86400000
    assert rules.get('pm_collateral',now)==rules.get('pm_collateral',future)
    assert rules.get('um_brackets',now)==rules.get('um_brackets',future)
    assert rules.get('um_fees',now)==rules.get('um_fees',future)
    assert rules.status(now)['items'][-3]['status']=='live'
    first_midnight=(p['effective_ms']//86400000+1)*86400000
    assert rules.interest(first_midnight)['rate']=='0.00009600'
    assert rules.interest(first_midnight+365*86400000)['rate']=='0.00009600'
    assert load_policy(now,public_rules=rules)['maximum_negative_usdt']=='5000000.00000000'
    assert Binance(public_rules=rules).pm_blockers()==[]
    class NoNetwork:
        def get(self,*a):pytest.fail('hourly updates must not change fixed course parameters')
    assert rules.refresh_brackets(NoNetwork())==rules.get('um_brackets')['version']
    with pytest.raises(Problem,match='NOT_EFFECTIVE'):rules.interest(rules.course['profiles'][0]['effective_ms']-1)


def test_profile_hash_and_pinned_snapshot_hash_are_enforced(tmp_path):
    path=tmp_path/'course.json';data=json.loads(DEFAULT_COURSE.read_text('utf-8'))
    data['profiles'][0]['policy']['interest_free_usdt']='999999999'
    path.write_text(json.dumps(data),'utf-8')
    with pytest.raises(Problem,match='PROFILE_INVALID'):PublicRules(course=path)
    data['version']=digest({k:v for k,v in data.items() if k!='version'})
    path.write_text(json.dumps(data),'utf-8')
    with pytest.raises(Problem,match='SNAPSHOT_INVALID'):PublicRules(course=path).get('pm_interest')


def test_historical_class_profile_is_selected_by_settlement_date(tmp_path):
    import shutil
    profile=json.loads(DEFAULT_COURSE.read_text('utf-8'));old=profile['profiles'][0]
    source=PublicRules().get('pm_interest')
    path=tmp_path/'course-pm-snapshots';path.mkdir()
    (path/(source['version']+'.json')).write_text(json.dumps(source),'utf-8')
    next_row=deepcopy(source);next_row['values'][0]['daily_rate']='0.0002'
    next_row['version']=digest({k:v for k,v in next_row.items() if k!='version'})
    (path/(next_row['version']+'.json')).write_text(json.dumps(next_row),'utf-8')
    new=deepcopy(old);new['id']='future-test-only';new['effective_ms']=(old['effective_ms']//86400000+2)*86400000
    new['snapshots']['pm_interest']=next_row['version'];profile['profiles'].append(new)
    profile['version']=digest({k:v for k,v in profile.items() if k!='version'})
    file=tmp_path/'course.json';file.write_text(json.dumps(profile),'utf-8');rules=PublicRules(course=file)
    assert rules.interest(new['effective_ms']-86400000)['rate']=='0.00009600'
    assert rules.interest(new['effective_ms'])['rate']=='0.0002'


@pytest.fixture
def course_live(tmp_path,monkeypatch):
    clock=Clock();clock.value=now_ms()
    monkeypatch.setattr('paper.market.now_ms',clock)
    monkeypatch.setattr('paper.public_rules.now_ms',clock)
    controls={'book_calls':0,'index_price':'1','index_age':0,'mark':'100000','depth':'10','requests':[]}
    def http(request):
        controls['requests'].append(request.url.path)
        assert request.method=='GET' and 'X-MBX-APIKEY' not in request.headers and 'Cookie' not in request.headers
        if request.url.path.endswith('portfolio-asset-price'):
            return httpx.Response(200,json={'code':'000000','data':[{'name':'USDT','price':controls['index_price'],'time':clock()-controls['index_age']}]})
        if request.url.path.endswith('premiumIndex'):
            return httpx.Response(200,json=[{'symbol':'BTCUSDT','markPrice':controls['mark'],'time':clock()}])
        if request.url.path.endswith('depth'):
            controls['book_calls']+=1
            return httpx.Response(200,json={'lastUpdateId':clock(),'E':clock(),'T':clock(),
                'asks':[['100010',controls['depth']]],'bids':[['99990',controls['depth']]]})
        if request.url.path.endswith('fundingRate'):return httpx.Response(200,json=[])
        raise AssertionError(request.url.path)
    market=Binance(transport=httpx.MockTransport(http));market.enabled_markets=('um',)
    db=Database('sqlite:///'+str(tmp_path/'live.db'));db.initialize('live')
    s=TradingService(db,EvidenceStore(tmp_path/'evidence'),market,'live',clock)
    product=deepcopy(SANDBOX_INSTRUMENTS[UM]);product['raw_rules']={'underlyingType':'COIN','liquidationFee':'0.01'}
    product['fee_rule']=market.fee(product);product['zero_only']=False
    with db.transaction() as session:
        session.add(Account(id='DEV001',course='course',email='one@example.test',state=initial_state(),created_ms=clock()))
        session.flush()
        for name,role in [('one','student'),('teacher','teacher')]:
            session.add(Credential(key_hash=key_hash(name),email=name+'@example.test',role=role,course='course',account_id='DEV001' if role=='student' else None))
        session.add(Snapshot(id='controlled-course-snapshot',universe_version='controlled-course-universe',cutoff_ms=clock()//3600000*3600000,
            published_ms=clock(),data={'synthetic':False,'instruments':{UM:product},'prices':{UM:'100000'},'enabled_markets':['um']}))
    s.activate_ready()
    yield s,clock,controls,s.authenticate_key('one'),s.authenticate_key('teacher')
    db.engine.dispose()


def send(s,clock,user,sequence,weight):
    contract=s.contract(user,'DEV001')
    body={k:contract[k] for k in ('account_id','schema_version','account_mode','strategy_id','strategy_version','rule_version','data_snapshot_id','universe_version','data_cutoff_at')}
    body.update(signal_id='course-test-'+str(sequence),sequence=sequence,generated_at=iso(clock()),valid_from=iso(clock()),
                expires_at=iso(clock()+60000),status='target',targets=[{'instrument_id':UM,'weight':weight}])
    receipt,_=s.submit(user,json.dumps(body),'api');s.run_once()
    return s.detail(user,'DEV001',receipt['signal_id'])


def test_fixed_course_perpetual_long_close_short_reverse_share_one_book_and_teacher_ledger(course_live):
    s,clock,controls,user,teacher=course_live
    for sequence,weight in enumerate(['0.1','0','-0.1','0.1'],1):
        result=send(s,clock,user,sequence,weight)
        assert result['status']=='completed'
        assert result==s.detail(teacher,'DEV001',result['signal_id'])
        for order in result['orders']:
            evidence=s.evidence_for(user,order['execution_snapshot_id'])
            assert evidence['fee_rule']['rate']=='0.0005'
            rules=s.evidence.get(evidence['pm_rules_hash'])
            assert rules['kind']=='pm_public_rule_bundle' and rules['raw']['rule_evidence']
        clock.advance(11000)
    assert controls['book_calls']==4
    assert all('/private/' not in p and '/papi/' not in p and '/sapi/' not in p for p in controls['requests'])
    state=s.summary(user,'DEV001')['state']
    assert dec(state['positions'][UM]['quantity'])>0 and dec(state['fees'])>0
    assert s.readiness()['pm_live_status']=='course_fixed_profile'
    with s.db.transaction() as db:
        assert state==s.state_before(db,db.get(Account,'DEV001'),clock()+1)


def test_live_index_prices_change_without_changing_frozen_profile(course_live):
    s,clock,controls,_,_=course_live
    with s.db.transaction() as db:products=s.latest(db).data['instruments']
    before,marks=s.market.pm_context(products,s.evidence)
    controls['index_price']='0.97';clock.advance(1000)
    after,marks=s.market.pm_context(products,s.evidence)
    assert before['profile_version']==after['profile_version']
    assert risk(initial_state(),products,marks,after,clock())['adjusted_equity_usd']=='9699.03'
    assert controls['book_calls']==0


def test_stale_public_index_never_becomes_fresh_by_loading_course_configuration(course_live):
    s,clock,controls,user,_=course_live;controls['index_age']=60001
    with pytest.raises(Problem,match='EXCHANGE_UNAVAILABLE'):
        send(s,clock,user,1,'0.1')
    assert not s.readiness()['ready']
    with s.db.transaction() as db:
        assert db.get(Account,'DEV001').state['positions']=={}


def test_residual_debt_is_preserved_and_only_that_account_stops_new_targets(env):
    from test_pm_runtime import risk_inputs
    s,clock,_,users=env
    products,bundle,marks,version=risk_inputs(s,clock,cash='-1500',q='0')
    p={'version':'test-only','maximum_negative_usdt':'5000000','auto_exchange_target_fraction':'0.9',
       'insurance_model':'visible_book_keep_residual_debt'}
    s.pm_runtime.execute_action('DEV001',version,'liquidation',products,bundle,marks,p)
    assert s.summary(users['student1@example.test'],'DEV001')['state']['cash']=='-1500'
    assert s.pm_runtime.latest_checkpoint('risk:DEV001')['action']=='residual_debt'
    assert s.readiness()['ready']
    with pytest.raises(Problem,match='RESIDUAL_DEBT_ACCOUNT'):
        submit(s,clock,users['student1@example.test'],sequence=2)


def test_new_products_are_explicitly_outside_the_fixed_bracket_snapshot():
    rules=PublicRules()
    assert rules.product_blockers({'market':'um','symbol':'NEVER_LISTED_TESTUSDT'})==['PM_PRODUCT_OUTSIDE_COURSE_SNAPSHOT']


@pytest.mark.parametrize('symbol,kind',[('ALLUSDT','INDEX'),('BTCDOMUSDT','INDEX'),('PREDICTUSDT','PREMARKET')])
def test_shared_class_fee_covers_index_and_premarket_with_each_own_margin_bracket(symbol,kind):
    rules=PublicRules();now=now_ms()
    product={'market':'um','symbol':symbol,'raw_rules':{'underlyingType':kind}}
    fee=rules.fee(product,now)
    assert fee['rate']=='0.0005' and fee['rule_mode']=='fixed_course_shared_fee'
    assert fee['underlying_type']==kind and fee['profile_id']==rules.profile(now)['id']
    assert rules.product_blockers(product)==[]
    # No BTC leverage or synthetic product parameters are substituted.
    assert next(p for p in rules.get('um_brackets')['values'] if p['symbol']==symbol)['brackets']


def test_extended_fee_scope_does_not_rewrite_old_class_profile_or_include_unknown_types():
    rules=PublicRules();first=rules.course['profiles'][0]
    product={'market':'um','symbol':'ALLUSDT','raw_rules':{'underlyingType':'INDEX'}}
    with pytest.raises(Problem,match='FEE_SCOPE'):rules.fee(product,first['effective_ms'])
    for symbol,kind in [('UNKNOWNUSDT','TRADFI'),('BTCUSDC','COIN')]:
        product.update(symbol=symbol,raw_rules={'underlyingType':kind})
        with pytest.raises(Problem,match='FEE_SCOPE'):rules.fee(product,now_ms())
