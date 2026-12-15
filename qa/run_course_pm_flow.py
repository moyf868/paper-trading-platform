"""Server HTTPS acceptance, example.test account only; no exchange orders.

Web session + CSRF opens a BTC perpetual position; Bearer API closes it.
Records scope honestly: HTTP acceptance, separate browser visual checks.
"""
import json
import time
from datetime import datetime,timezone
from pathlib import Path
import httpx

root=Path('/home/ubuntu/paper-trading-platform')
origin='https://43.246.198.211'
credentials=json.loads((root/'private/sandbox-login.json').read_text())['credentials']
student=next(r for r in credentials if r['email']=='student2@example.test')
teacher=next(r for r in credentials if r['email']=='teacher@example.test')
other=next(r for r in credentials if r['email']=='student1@example.test')
account=student['account_id'];product_id='BINANCE_UM:BTCUSDT:PERP'
def iso(ms):return datetime.fromtimestamp(ms/1000,timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
report={'checked_at':iso(time.time()*1000),'scope':'HTTPS web session + CSRF and Bearer API; browser visuals verified separately',
        'synthetic':False,'account_id':account,'flows':[]}
path=root/'qa/course-pm-acceptance.json'
with httpx.Client(base_url=origin,timeout=40,trust_env=False) as c:
    teacher_headers={'Authorization':'Bearer '+teacher['key']}
    student_headers={'Authorization':'Bearer '+student['key']}
    original=c.get(f'/api/v3/accounts/{account}/summary',headers=teacher_headers);original.raise_for_status()
    original=original.json()
    assert not any(float(p['quantity']) for p in original['state']['positions'].values()),'acceptance requires flat dev account'
    ready=c.get('/health/ready').json();report['readiness_before']=ready
    assert ready['ready'] and not ready['pm_blockers'],ready
    rules=c.get('/api/v3/data/public-rules',headers=teacher_headers).json()
    assert rules['course_profile']['mode']=='fixed_shared_rules'
    report['profile']=rules['course_profile']
    try:
        c.post(f'/api/v3/teacher/accounts/{account}/intake',headers=teacher_headers,json={'enabled':True}).raise_for_status()
        login=c.post('/api/v3/login',json={'email':student['email'],'key':student['key']});login.raise_for_status()
        web_headers={'Origin':origin,'X-Portal-Role':'student','X-CSRF-Token':login.json()['csrf']}
        for channel,weight,headers in [('web','0.05',web_headers),('api','0',student_headers)]:
            contract=c.get(f'/api/v3/accounts/{account}/signal-contract',headers=headers).json()
            products=contract['instruments'];btc=next(p for p in products if p['id']==product_id)
            assert not btc.get('zero_only'),btc.get('unavailable_reasons')
            now=int(time.time()*1000)
            body={k:contract[k] for k in ('account_id','schema_version','account_mode','strategy_id','strategy_version','rule_version','data_snapshot_id','universe_version','data_cutoff_at')}
            body.update(signal_id=f'fixed-pm-{channel}-{now}',sequence=contract['last_sequence']+1,
                        generated_at=iso(now),valid_from=iso(now),expires_at=iso(now+600000),status='target',
                        targets=[{'instrument_id':p['id'],'weight':weight if p['id']==product_id else '0'} for p in products])
            submitted=c.post('/api/v3/signals',headers=headers,json=body)
            assert submitted.status_code==202,submitted.text
            retry=c.post('/api/v3/signals',headers=headers,json=body)
            assert retry.status_code==200 and retry.json()['duplicate']
            for _ in range(60):
                response=c.get(f"/api/v3/accounts/{account}/signals/{body['signal_id']}",headers=headers);response.raise_for_status()
                detail=response.json()
                if detail['status'] not in ('accepted','running'):break
                time.sleep(.5)
            assert detail['status']=='completed',detail
            completed=[o for o in detail['orders'] if o['status']=='completed'];assert len(completed)==1,detail
            order=completed[0];sha=order['execution_snapshot_id']
            assert order['instrument_id']==product_id
            book=c.get('/api/v3/data/order-books/'+sha,headers=headers).json()
            assert book==c.get('/api/v3/data/order-books/'+sha,headers=teacher_headers).json()
            assert c.get('/api/v3/data/order-books/'+sha,headers={'Authorization':'Bearer '+other['key']}).status_code==404
            evidence=c.get('/api/v3/evidence/'+sha,headers=teacher_headers).json()
            assert evidence['endpoint'].startswith('https://fapi.binance.com/')
            assert evidence['fee_rule']['rate']=='0.0005' and evidence['pm_rules_hash']
            assert 'bids' not in evidence and 'asks' not in evidence
            own=c.get(f'/api/v3/accounts/{account}/summary',headers=headers).json()
            accounts=c.get('/api/v3/teacher/courses/dev-course/accounts',headers=teacher_headers).json()
            view=next(a for a in accounts['items'] if a['account_id']==account)
            # Risk timestamp can refresh between requests; financial state must agree.
            assert own['state']==view['state'] and own['valuation']==view['valuation']
            assert detail==c.get(f"/api/v3/accounts/{account}/signals/{body['signal_id']}",headers=teacher_headers).json()
            report['flows'].append({'channel':channel,'signal_id':body['signal_id'],'status':detail['status'],'order':order,
                'state':own['state'],'valuation':own['valuation'],'source_update_id':evidence['source_update_id'],
                'source_endpoint':evidence['endpoint'],'pm_rules_hash':evidence['pm_rules_hash'],
                'teacher_state_matches':True,'teacher_history_matches':True,'teacher_book_matches':True,
                'other_student_denied':True,'idempotency_verified':True,'single_saved_book':True})
            path.write_text(json.dumps(report,ensure_ascii=False,indent=2))
            if channel=='web':time.sleep(max(0,11-(time.time()-now/1000)))
        assert float(own['state']['positions'][product_id]['quantity'])==0
        report['passed']=True
        report['coverage']={m:{'discovered':sum(p['market']==m for p in products),
            'submit_ready':sum(p['market']==m and not p.get('zero_only') for p in products)} for m in ('alpha','um')}
    finally:
        restored=c.post(f'/api/v3/teacher/accounts/{account}/intake',headers=teacher_headers,json={'enabled':original['intake']})
        report['intake_restored']=restored.status_code==200
        report['readiness_after']=c.get('/health/ready').json()
        path.write_text(json.dumps(report,ensure_ascii=False,indent=2))
print(json.dumps({k:report[k] for k in ('passed','account_id','coverage','intake_restored')}))
