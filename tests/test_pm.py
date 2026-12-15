from copy import deepcopy
import pytest
from paper.common import dec, Problem
from paper.pm import risk, maintenance, check_trade, interest_charge, debt_transition
from paper.alpha_fees import AlphaFees, attach_identities
from paper.market import SANDBOX_INSTRUMENTS
from paper.service import initial_state

NOW = 1796601600000  # deterministic 2026-12-07; arithmetic fixtures, not live acceptance
ALPHA, UM = list(SANDBOX_INSTRUMENTS)


def rules():
    return {'captured_ms':NOW, 'version':'test-fixture',
        'indices':{'USDT':{'price':'1', 'time':NOW}, 'TEST':{'price':'10','time':NOW}},
        'collateral':{'USDT':[{'tierFloor':'0','tierCap':'1000000000','collateralRate':'1'}],
            'TEST':[{'tierFloor':'0','tierCap':'1000','collateralRate':'0.9'},
                    {'tierFloor':'1000','tierCap':'1000000','collateralRate':'0.5'}]},
        'identities':{ALPHA:{'asset':'TEST','evidence_hash':'fixture'}},
        'brackets':{'BTCUSDT':{'notionalCoef':'2','brackets':[
            {'notionalFloor':'0','notionalCap':'100000','maintMarginRatio':'0.01','cum':'0','initialLeverage':20},
            {'notionalFloor':'100000','notionalCap':'1000000','maintMarginRatio':'0.02','cum':'1000','initialLeverage':10}]}}}


def position(cash='10000', quantity='1', entry='100000'):
    s = initial_state()
    s['cash'] = cash
    s['positions'] = {UM:{'quantity':quantity,'average':entry}}
    return s


def calculate(s, r=None, price='100000'):
    return risk(s, SANDBOX_INSTRUMENTS, {UM:{'price':price,'time':NOW}}, r or rules(), NOW)


def test_pm_bracket_boundary_and_returned_coefficient_not_applied_twice():
    r = rules()
    assert maintenance(dec('99999'),r['brackets']['BTCUSDT']) == (dec('999.99'),dec('20'))
    assert maintenance(dec('100000'),r['brackets']['BTCUSDT']) == (dec('1000'),dec('10'))
    assert calculate(position())['initial_margin_usd']=='10000'


def test_progressive_collateral_aggregate_identity_and_usdt_depeg():
    s = position('1000','0.1')
    s['positions'][ALPHA]={'quantity':'200','average':'10'}
    r=rules();r['indices']['USDT']['price']='0.98'
    out=calculate(s,r)
    assert out['collateral_usd']['TEST']=='1400'
    assert out['adjusted_equity_usd']=='2380'
    assert out['maintenance_margin_usd']=='98'


@pytest.mark.parametrize('cash,status', [('1500','warning'),('1500.01','normal'),('1200','reduce_only'),('1050','liquidation'),('1050.01','reduce_only')])
def test_threshold_boundaries(cash,status):
    assert calculate(position(cash))['status']==status


def test_negative_cash_not_discounted_or_double_subtracted_and_reserve():
    r=rules();r['collateral']['USDT'][0]['collateralRate']='0.8'
    out=calculate(position('-2000','0'))
    assert out['adjusted_equity_usd']=='-2000'
    assert out['negative_balance_reserve_usd']=='60'
    assert out['status']=='liquidation'


def test_unknown_alpha_identity_fails_but_verified_ineligible_has_zero_collateral():
    s=initial_state();s['positions'][ALPHA]={'quantity':'100','average':'10'}
    r=rules();r['identities']={}
    with pytest.raises(Problem,match='IDENTITY_UNRESOLVED'): calculate(s,r)
    r['identities'][ALPHA]={'asset':None,'evidence_hash':'fixture'}
    assert calculate(s,r)['adjusted_equity_usd']=='10000'


def test_rules_and_mark_staleness_block_risk():
    r=rules();r['captured_ms']=NOW-300001
    with pytest.raises(Problem,match='RULES_STALE'):calculate(position(),r)
    with pytest.raises(Problem,match='MARK_STALE'):
        risk(position(), SANDBOX_INSTRUMENTS,{UM:{'price':'100000','time':NOW-15001}},rules(),NOW)


def test_reverse_not_reduce_only_and_true_reduction_allowed():
    before=position('1100')
    with pytest.raises(Problem,match='REDUCE_ONLY'):
        check_trade(before,position('1090','-0.5'),SANDBOX_INSTRUMENTS,{UM:{'price':'100000','time':NOW}},rules(),NOW,UM)
    out=check_trade(before,position('1090','0.5'),SANDBOX_INSTRUMENTS,{UM:{'price':'100000','time':NOW}},rules(),NOW,UM)
    assert out['after']['status']=='normal'


def test_spot_exchange_cannot_spend_futures_margin():
    before=position('10000','0.5')
    after=deepcopy(before);after['cash']='10';after['positions'][ALPHA]={'quantity':'999','average':'10'}
    r=rules();r['identities'][ALPHA]={'asset':None,'evidence_hash':'fixture'}
    with pytest.raises(Problem,match='INSUFFICIENT_MAINTENANCE'):
        check_trade(before,after,SANDBOX_INSTRUMENTS,{UM:{'price':'100000','time':NOW}},r,NOW,ALPHA)


def test_daily_interest_and_same_asset_repayment():
    assert interest_charge('-1000','0.0002','1000')==0
    assert interest_charge('-1500','0.0002','1000')==dec('0.1')
    assert interest_charge('50','0.0002','1000')==0
    debt=debt_transition({'cash':'-1500'},{'cash':'-200'})
    assert debt['repaid_by_same_asset_netting']=='1300' and debt['after']=='200'


def test_alpha_official_rate_identity_unknown_chain_and_expiry():
    product=deepcopy(SANDBOX_INSTRUMENTS[ALPHA]);product['base_asset']='ALPHA_1'
    products={ALPHA:product}
    attach_identities(products,[{'alphaId':'ALPHA_1','chainId':'56','contractAddress':'0x123','symbol':'TOKEN'}],'source-sha')
    fees=AlphaFees()
    fee=fees.resolve(product,NOW)
    assert fee['rate']=='0.0001' and fee['charge']=='received' and fee['identity']['evidence_hash']=='source-sha'
    product['alpha_identity']['chain_id']='1'
    with pytest.raises(Problem,match='FEE_NOT_VERIFIED'):fees.resolve(product,NOW)
    product['alpha_identity']['chain_id']='56'
    with pytest.raises(Problem,match='FEE_NOT_VERIFIED'):fees.resolve(product,NOW+40*86400000)


def test_alpha_ambiguous_duplicate_identity_is_not_guessed():
    product=deepcopy(SANDBOX_INSTRUMENTS[ALPHA]);product['base_asset']='ALPHA_1'
    attach_identities({ALPHA:product},[{'alphaId':'ALPHA_1','chainId':'56','contractAddress':c} for c in ['0x1','0x2']],'sha')
    assert 'alpha_identity' not in product


