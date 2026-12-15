import json
from copy import deepcopy
import httpx
import pytest
from paper.common import Problem, now_ms, digest
from paper.public_rules import PublicRules, snapshot, BRACKETS_URL
from paper.market import Binance, SANDBOX_INSTRUMENTS
from paper.storage import EvidenceStore
from paper.pm import risk
from paper.service import initial_state

SOURCE='https://www.binance.com/en/futures/trading-parameters/perpetual/portfolio-margin'


def row(kind, values, now):
    # Every number in these rows is an explicit test fixture, not production data.
    return snapshot(kind,SOURCE,{'fixture':True,'values':values},values,now,now+3600000)


def test_anonymous_adapter_rejects_private_paths_and_never_attaches_auth(monkeypatch):
    monkeypatch.setenv('BINANCE_READ_KEY','must-not-be-used')
    monkeypatch.setenv('BINANCE_READ_SECRET','must-not-be-used')
    requests=[]
    def handler(request):
        requests.append(request)
        assert 'X-MBX-APIKEY' not in request.headers and 'Cookie' not in request.headers
        assert 'signature' not in request.url.params and request.method=='GET'
        return httpx.Response(200,json={'symbols':[]},headers={'set-cookie':'account=should-not-propagate'})
    market=Binance(transport=httpx.MockTransport(handler))
    market.exchange_info('um'); market.exchange_info('um')
    for url in ('https://papi.binance.com/papi/v1/um/commissionRate','https://api.binance.com/sapi/v1/capital/config/getall',
                'https://fapi.binance.com/fapi/v1/order','https://www.binance.com/bapi/futures/v1/private/test'):
        with pytest.raises(Problem,match='NONPUBLIC'):market.get(url)
    with pytest.raises(Problem,match='NONPUBLIC'):market.get(BRACKETS_URL,{'signature':'x'})
    assert len(requests)==2


def test_rule_versions_expiry_integrity_and_failed_import_preserve_previous(tmp_path):
    now=now_ms();rules=PublicRules(tmp_path)
    first=row('pm_negative_limit',{'asset':'USDT','maximum_negative':'1000'},now)
    version=rules.install(first,now)
    bad=deepcopy(first);bad['values']['maximum_negative']='999999'
    with pytest.raises(Problem,match='HASH_MISMATCH'):rules.install(bad,now)
    assert rules.get('pm_negative_limit',now)['version']==version
    with pytest.raises(Problem,match='EXPIRED'):rules.get('pm_negative_limit',now+3600000)
    path=tmp_path/'snapshots'/(version+'.json');path.write_text(json.dumps(bad),'utf-8')
    with pytest.raises(Problem,match='HASH_MISMATCH'):rules.get('pm_negative_limit',now)


@pytest.mark.parametrize('url',['https://evil.test/rules','https://www.binance.com/sapi/v2/portfolio/retail/collateralRate',
                               'https://www.binance.com/square/post/123','https://www.binance.com/rules?signature=x'])
def test_nonofficial_or_authenticated_rule_sources_rejected(tmp_path,url):
    now=now_ms();r=row('pm_negative_limit',{'asset':'USDT','maximum_negative':'1000'},now)
    r['source']=url;r['version']=digest({k:v for k,v in r.items() if k!='version'})
    with pytest.raises(Problem,match='INVALID'):PublicRules(tmp_path).install(r,now)


def test_public_bracket_refresh_normalizes_and_rejects_empty_response(tmp_path):
    rules=PublicRules(tmp_path);now=now_ms()
    raw={'brackets':[{'symbol':'BTCUSDT','riskBrackets':[{'bracketSeq':1,'bracketNotionalFloor':0,
         'bracketNotionalCap':100000,'bracketMaintenanceMarginRate':'0.004','cumFastMaintenanceAmount':0,'maxOpenPosLeverage':20}]}]}
    class Source:
        def get(self,url):assert url==BRACKETS_URL;return raw
    version=rules.refresh_brackets(Source(),now)
    saved=rules.get('um_brackets',now)
    assert saved['values'][0]['brackets'][0]['maintMarginRatio']=='0.004'
    raw['brackets']=[]
    with pytest.raises(Problem,match='INVALID'):rules.refresh_brackets(Source(),now+1000)
    assert rules.get('um_brackets',now+1000)['version']==version


def test_historical_interest_requires_exact_date_not_latest_available_rate(tmp_path):
    now=now_ms();midnight=now//86400000*86400000;rules=PublicRules(tmp_path)
    rules.install(row('pm_interest',[{'asset':'USDT','vip_level':0,'effective_ms':midnight,'daily_rate':'0.0001'}],now),now)
    assert rules.interest(midnight)['rate']=='0.0001'
    with pytest.raises(Problem,match='DATE_MISSING'):rules.interest(midnight-86400000)


def test_public_context_uses_contract_identity_and_preserves_all_input_versions(tmp_path):
    now=now_ms();rules=PublicRules(tmp_path/'rules');alpha,um=list(SANDBOX_INSTRUMENTS)
    products=deepcopy(SANDBOX_INSTRUMENTS)
    products[alpha]['alpha_identity']={'chain_id':'56','contract_address':'0xAbC','cex_asset':'WRONG_TICKER'}
    fixtures={
        'pm_collateral':[{'asset':a,'collateralInfo':[{'tierFloor':'0','tierCap':'1000000000','collateralRate':'1'}]} for a in ('USDT','COIN')],
        'pm_identities':[{'chain_id':'56','contract_address':'0xabc','asset':'COIN','verified':True}],
        'pm_indices':[{'asset':a,'assetIndexPrice':p,'time':now} for a,p in [('USDT','0.98'),('COIN','10')]],
        'um_brackets':[{'symbol':'BTCUSDT','brackets':[{'notionalFloor':'0','notionalCap':'1000000','maintMarginRatio':'0.01','cum':'0','initialLeverage':20}]}],
    }
    for kind,values in fixtures.items():rules.install(row(kind,values,now),now)
    store=EvidenceStore(tmp_path/'evidence');bundle=rules.pm_context(products,store,now)
    state=initial_state();state['positions'][alpha]={'quantity':'10','average':'10'}
    assert risk(state,products,{},bundle,now)['adjusted_equity_usd']=='9900'
    assert len(bundle['rule_versions'])==4
    evidence=store.get(bundle['identities'][alpha]['evidence_hash'])
    assert evidence['snapshot']['values'][0]['asset']=='COIN'
    products[alpha]['alpha_identity']['contract_address']='0xdef'
    unresolved=rules.pm_context(products,store,now)
    with pytest.raises(Problem,match='IDENTITY_UNRESOLVED'):risk(state,products,{},unresolved,now)
    with pytest.raises(Problem,match='INDEX_STALE'):rules.pm_context(products,store,now+60001)


def test_public_rule_status_does_not_require_credentials_or_guess_missing_rules(tmp_path):
    rules=PublicRules(tmp_path);status=rules.status()
    assert status['exchange_credentials_required'] is False
    assert next(r for r in status['items'] if r['kind']=='pm_collateral')['reason']=='PUBLIC_RULE_MISSING'
    market=Binance(public_rules=rules)
    assert not any('CREDENTIAL' in x for x in market.pm_blockers())
    with pytest.raises(Problem,match='FEE_SCOPE'):rules.fee({'market':'um','symbol':'TESTUSDT','raw_rules':{'underlyingType':'INDEX'}},now_ms())


def test_public_rule_status_shared_by_authenticated_roles_only(env):
    from fastapi.testclient import TestClient
    from paper.api import create_app
    service,_,keys,_=env
    with TestClient(create_app(service)) as client:
        assert client.get('/api/v3/data/public-rules').status_code==401
        results=[client.get('/api/v3/data/public-rules',headers={'Authorization':'Bearer '+k['key']}) for k in keys]
        assert all(r.status_code==200 for r in results)
        assert all(r.json()['exchange_credentials_required'] is False for r in results)
