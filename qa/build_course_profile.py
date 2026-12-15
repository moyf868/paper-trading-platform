"""Build the shared course profile from the archived anonymous official responses.

No network and no exchange credentials. Bootstrap only. Later changes must append
a version to the existing timeline rather than recreating its start date.
"""
import json
from pathlib import Path
from paper.common import digest, now_ms
from paper.public_rules import snapshot, validate

root=Path(__file__).resolve().parents[1]
if (root/'config/course-pm.json').exists():
    raise SystemExit('Course profile already exists; append a revision without rewriting its history.')
inputs=root/'qa/course-public-inputs'
out=root/'config/course-pm-snapshots';out.mkdir(exist_ok=True)
def read(kind):
    record=json.loads((inputs/(kind+'.json')).read_text('utf-8'))
    assert record['status']==200 and record['raw']['code']=='000000'
    return record
def save(kind,record,values):
    row=snapshot(kind,record['source'],record['raw'],values,record['captured_ms'],record['captured_ms']+86400000)
    validate(row,now_ms())
    (out/(row['version']+'.json')).write_text(json.dumps(row,ensure_ascii=False,separators=(',',':')),'utf-8')
    return row['version']

retail=read('retail')
collateral=[{'asset':asset,'collateralInfo':r['collaterals']} for r in retail['raw']['data'] for asset in r['assetNames']]
eligible={r['asset'] for r in collateral}
alpha=read('alpha')
# Retain the exact official Alpha identity/cex mapping fields, excluding decorative
# artwork and unrelated market statistics. This is a projected public response.
alpha['raw']={**alpha['raw'],'data':[{k:r.get(k) for k in ('alphaId','chainId','contractAddress','cexCoinName','listingCex','denomination')}
                                    for r in alpha['raw']['data']]}
by_key={}
for r in alpha['raw']['data']:
    chain=str(r['chainId']);contract=r['contractAddress']
    if chain in ('56','1','8453','42161','146'):contract=contract.lower()
    asset=r['cexCoinName'] if r['listingCex'] and r['cexCoinName'] in eligible and str(r['denomination'])=='1' else None
    key=(chain,contract)
    if key in by_key and by_key[key]['asset']!=asset:raise ValueError('ambiguous official asset mapping')
    by_key[key]={'chain_id':chain,'contract_address':contract,'asset':asset,'verified':True,
                 'basis':'official_cexCoinName_and_chain_contract' if asset else 'outside_course_eligibility_or_unit_scope'}
interest=read('interest')
usdt=next(r for r in interest['raw']['data'] if r['assetName']=='USDT')
vip0=next(r for r in usdt['specs'] if r['vipLevel']=='0')
# Preserve the entire USDT VIP table, including the observed absence of a custom
# override. All classrooms use the public VIP0 row, never an authenticated tier.
interest['raw']={**interest['raw'],'data':[usdt]}
negative=read('negative')
limit=next(r for r in negative['raw']['data'] if r['asset']=='USDT')
negative['raw']={**negative['raw'],'data':[limit]}
assert next(r for r in limit['vipCoeffList'] if r['vipLevel']=='0')['coeff']=='1.00000000'
snapshots={
    'pm_collateral':save('pm_collateral',retail,collateral),
    'pm_identities':save('pm_identities',alpha,list(by_key.values())),
    'pm_interest':save('pm_interest',interest,[{'asset':'USDT','vip_level':0,'daily_rate':vip0['dailyInterestRate'],
            'effective_ms':interest['captured_ms']//86400000*86400000}]),
    'pm_negative_limit':save('pm_negative_limit',negative,{'asset':'USDT','maximum_negative':limit['negativeBalanceLimit']}),
}
fee=json.loads((root/'config/public-rules.json').read_text('utf-8'))['snapshots']['um_fees']
brackets=json.loads((inputs/'brackets.json').read_text('utf-8'))
for row in (fee,brackets):
    validate(row,now_ms())
    (out/(row['version']+'.json')).write_text(json.dumps(row,ensure_ascii=False,separators=(',',':')),'utf-8')
    snapshots[row['kind']]=row['version']
profile={'schema':'course-pm-v1','mode':'fixed_shared_rules',
         'alpha_fee_version':digest(json.loads((root/'config/alpha-fees.json').read_text('utf-8'))),'profiles':[{
    'id':'hkquant-pm-20261208-v1','effective_ms':now_ms(),'snapshots':snapshots,
    'policy':{'model':'fixed-course-pm-linear-v1','vip_level':0,'interest_free_usdt':limit['threshold'],
              'auto_exchange_interval_ms':600000,'auto_exchange_target_fraction':'0.9',
              'asset_order':'descending_collateral_ratio_then_instrument_id',
              'unlisted_collateral':'zero_until_new_course_snapshot',
              'liquidation_execution':'ioc_visible_book_then_retry',
              'insurance_model':'visible_book_keep_residual_debt',
              'source':'https://www.binance.com/en/support/faq/detail/c1df531bb7c44ea2a10919a74fd84f5e',
              'liquidation_source':'https://www.binance.com/en/support/faq/detail/d0c3558829fa41eabeeaf3c32dbe1dad',
              'simulation_boundary':'Visible books only; residual debt is preserved and blocks new targets; no exchange insurance fund or ADL is invented.'}}]}
profile['version']=digest(profile)
(root/'config/course-pm.json').write_text(json.dumps(profile,ensure_ascii=False,indent=2)+'\n','utf-8')
print(json.dumps({'profile_id':profile['profiles'][0]['id'],'version':profile['version'],
    'collateral_assets':len(collateral),'alpha_identities':len(by_key),'mapped_alpha':sum(r['asset'] is not None for r in by_key.values()),
    'daily_interest':vip0['dailyInterestRate'],'maximum_negative':limit['negativeBalanceLimit']}))
