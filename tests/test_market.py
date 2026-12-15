import httpx
import pytest
from paper.common import Problem, now_ms
from paper.market import Binance
from paper.collector import collect_hour
from paper.storage import Snapshot
from sqlalchemy import select, func


def symbol(name, market='alpha', **overrides):
    return {'symbol':name,'baseAsset':'TOKEN','quoteAsset':'USDT','marginAsset':'USDT','status':'TRADING','contractType':'PERPETUAL',
            'filters':[{'filterType':'LOT_SIZE','minQty':'0.01','maxQty':'100000','stepSize':'0.01'},{'filterType':'MIN_NOTIONAL','minNotional':'5'}],**overrides}


def test_universe_covers_all_tradable_usdt_and_preserves_raw_rules():
    def handle(request):
        assert request.method=='GET'
        if 'alpha-trade' in request.url.path:
            return httpx.Response(200,json={'code':'000000','data':{'symbols':[symbol('ALPHA_1USDT'),symbol('ALPHA_2USDT'),symbol('ALPHA_3USDC',quoteAsset='USDC'),symbol('ALPHA_4USDT',status='HALT')]}})
        return httpx.Response(200,json={'symbols':[symbol('BTCUSDT','um'),symbol('ETHUSDT','um'),symbol('BTCUSDC','um',quoteAsset='USDC',marginAsset='USDC'),symbol('BTC_QUARTER','um',contractType='CURRENT_QUARTER')]})
    client=Binance(transport=httpx.MockTransport(handle))
    instruments,raw=client.universe()
    assert len(instruments)==4
    assert all('raw_rules' in i for i in instruments.values())


def test_public_fee_does_not_query_an_exchange_account():
    client=Binance(transport=httpx.MockTransport(lambda request: (_ for _ in ()).throw(AssertionError('unexpected network'))))
    fee=client.um_fee({'market':'um','symbol':'BTCUSDT','raw_rules':{'underlyingType':'COIN'}})
    assert fee['rate']=='0.0005' and fee['charge']=='quote'
    assert fee['account_tier']=='regular_user_no_BNB_discount'


def test_book_identity_precision_and_time_are_preserved():
    def handle(request):
        return httpx.Response(200,json={'lastUpdateId':9007199254740993,'E':now_ms(),'T':now_ms(),'bids':[['9.99','9999999999.123456789']],'asks':[['10.01','100.00000001']]})
    client=Binance(transport=httpx.MockTransport(handle))
    result=client.book({'id':'BINANCE_UM:TESTUSDT:PERP','symbol':'TESTUSDT','market':'um'})
    assert result['source_update_id']=='9007199254740993'
    assert result['bids'][0][1]=='9999999999.123456789'


def test_anonymous_rate_limit_remains_enforced():
    client=Binance(transport=httpx.MockTransport(lambda request:httpx.Response(429,headers={'Retry-After':'120'})))
    with pytest.raises(Problem) as exc:client.exchange_info('um')
    assert exc.value.code=='BINANCE_RATE_LIMITED' and 'private' not in str(exc.value)
    with pytest.raises(Problem,match='BINANCE_RATE_LIMITED'):client.universe()


def test_incomplete_hour_keeps_previous_ready_manifest(env):
    service,clock,_,_=env
    class Source:
        def universe(self):
            return {'x':{'id':'x','market':'alpha'}},{'raw':'complete-universe'}
        def hourly(self,*args):raise Problem('MISSING_CLOSED_HOUR',503)
        def alpha_observations(self):return [{'marketCap':'123','holderCount':'42'}]
    cutoff=clock()//3600000*3600000
    with service.db.transaction() as db:before=db.scalar(select(func.count()).select_from(Snapshot))
    report=collect_hour(service.db,service.evidence,Source(),cutoff)
    assert not report['published'] and report['missing'][0]['code']=='MISSING_CLOSED_HOUR'
    with service.db.transaction() as db:assert db.scalar(select(func.count()).select_from(Snapshot))==before
