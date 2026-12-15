"""Real public books, simulated ledger: index and premarket open/close acceptance."""
import json,time
from pathlib import Path
from datetime import datetime,timezone
import httpx

root=Path('/home/ubuntu/paper-trading-platform');origin='https://43.246.198.211'
credentials=json.loads((root/'private/sandbox-login.json').read_text())['credentials']
student=next(r for r in credentials if r['email']=='student2@example.test')
teacher=next(r for r in credentials if r['email']=='teacher@example.test')
other=next(r for r in credentials if r['email']=='student1@example.test')
account=student['account_id']
expected={f'BINANCE_UM:{symbol}:PERP':kind for symbol,kind in [('ALLUSDT','INDEX'),('BTCDOMUSDT','INDEX'),('PREDICTUSDT','PREMARKET')]}
def iso(ms):return datetime.fromtimestamp(ms/1000,timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
report={'checked_at':iso(time.time()*1000),'release':'20261207T172140Z','account_id':account,
        'scope':'real Binance books; simulated orders over HTTPS web session and Bearer API; no exchange orders',
        'synthetic':False,'flows':[]}
path=root/'qa/special-perpetuals-acceptance.json'
with httpx.Client(base_url=origin,timeout=40,trust_env=False) as c:
    th={'Authorization':'Bearer '+teacher['key']};sh={'Authorization':'Bearer '+student['key']}
    ready=c.get('/health/ready').json();assert ready['ready'] and not ready['pm_blockers'],ready
    original=c.get(f'/api/v3/accounts/{account}/summary',headers=th).json()
    assert not any(float(p['quantity']) for p in original['state']['positions'].values()),'requires flat development account'
    report['initial_state']=original['state']
    try:
        c.post(f'/api/v3/teacher/accounts/{account}/intake',headers=th,json={'enabled':True}).raise_for_status()
        login=c.post('/api/v3/login',json={'email':student['email'],'key':student['key']});login.raise_for_status()
        wh={'Origin':origin,'X-Portal-Role':'student','X-CSRF-Token':login.json()['csrf']}
        for channel,weight,headers in [('web','0.01',wh),('api','0',sh)]:
            contract=c.get(f'/api/v3/accounts/{account}/signal-contract',headers=headers).json();products=contract['instruments']
            assert all(not p.get('zero_only') for p in products if p['id'] in expected)
            assert len([p for p in products if p['id'] in expected])==3
            now=int(time.time()*1000)
            body={k:contract[k] for k in ('account_id','schema_version','account_mode','strategy_id','strategy_version','rule_version','data_snapshot_id','universe_version','data_cutoff_at')}
            body.update(signal_id=f'special-um-{channel}-{now}',sequence=contract['last_sequence']+1,
                generated_at=iso(now),valid_from=iso(now),expires_at=iso(now+600000),status='target',
                targets=[{'instrument_id':p['id'],'weight':weight if p['id'] in expected else '0'} for p in products])
            response=c.post('/api/v3/signals',headers=headers,json=body);assert response.status_code==202,response.text
            retry=c.post('/api/v3/signals',headers=headers,json=body)
            assert retry.status_code==200 and retry.json()['duplicate']
            for _ in range(90):
                response=c.get(f"/api/v3/accounts/{account}/signals/{body['signal_id']}",headers=headers);response.raise_for_status()
                detail=response.json()
                if detail['status'] not in ('accepted','running'):break
                time.sleep(.5)
            flow={'signal_id':body['signal_id'],'channel':channel,'status':detail['status'],'orders':detail['orders']}
            report['flows'].append(flow);path.write_text(json.dumps(report,ensure_ascii=False,indent=2))
            assert detail['status']=='completed',detail
            orders=[o for o in detail['orders'] if o['status']=='completed'];assert len(orders)==3,detail
            proofs=[]
            for order in orders:
                ident=order['instrument_id'];assert ident in expected
                sha=order['execution_snapshot_id']
                evidence=c.get('/api/v3/evidence/'+sha,headers=headers).json()
                fee=evidence['fee_rule']
                assert fee['rate']=='0.0005' and fee['profile_id']=='hkquant-pm-20261208-v2'
                assert fee['rule_mode']=='fixed_course_shared_fee' and fee['underlying_type']==expected[ident]
                assert evidence['pm_rules_hash'] and evidence['endpoint'].startswith('https://fapi.binance.com/')
                assert 'bids' not in evidence and 'asks' not in evidence
                own_book=c.get('/api/v3/data/order-books/'+sha,headers=headers).json()
                assert own_book==c.get('/api/v3/data/order-books/'+sha,headers=th).json()
                assert c.get('/api/v3/data/order-books/'+sha,headers={'Authorization':'Bearer '+other['key']}).status_code==404
                proofs.append({'instrument_id':ident,'evidence_hash':sha,'source_update_id':evidence['source_update_id'],
                    'fee_rate':fee['rate'],'underlying_type':fee['underlying_type'],'profile_id':fee['profile_id'],
                    'single_saved_book':True,'teacher_book_matches':True,'other_student_denied':True})
            own=c.get(f'/api/v3/accounts/{account}/summary',headers=headers).json()
            teacher_view=c.get(f'/api/v3/accounts/{account}/summary',headers=th).json()
            assert own['state']==teacher_view['state'] and own['valuation']==teacher_view['valuation']
            assert detail==c.get(f"/api/v3/accounts/{account}/signals/{body['signal_id']}",headers=th).json()
            flow.update(proofs=proofs,state=own['state'],teacher_state_matches=True,teacher_history_matches=True,idempotent_retry=True)
            if channel=='web':time.sleep(max(0,11-(time.time()-now/1000)))
        assert not any(float(p['quantity']) for p in own['state']['positions'].values())
        report.update(passed=True,final_state=own['state'],perpetual_discovered=sum(p['market']=='um' for p in products),
            perpetual_ready=sum(p['market']=='um' and not p.get('zero_only') for p in products),
            rule_profile=c.get('/api/v3/data/public-rules',headers=th).json()['course_profile'])
    finally:
        restored=c.post(f'/api/v3/teacher/accounts/{account}/intake',headers=th,json={'enabled':original['intake']})
        report['intake_restored']=restored.status_code==200
        report['readiness_after']=c.get('/health/ready').json()
        path.write_text(json.dumps(report,ensure_ascii=False,indent=2))
print(json.dumps({k:report[k] for k in ('passed','perpetual_discovered','perpetual_ready','intake_restored')}))
