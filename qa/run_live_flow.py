"""Local HTTP acceptance against REAL Alpha. Writes only example.test demo balances.

No browser claim; verifies cookie+CSRF web path and Bearer API with identical ledger.
"""
import json
import os
import sys
import time
from pathlib import Path
import httpx
from paper.common import now_ms, iso

origin=os.environ.get('PAPER_TEST_ORIGIN','http://127.0.0.1:8000')
credentials=json.loads(Path(os.environ.get('PAPER_TEST_CREDENTIALS','private/sandbox-login.json')).read_text())['credentials']
student=next(r for r in credentials if r['email']=='student1@example.test')
teacher=next(r for r in credentials if r['email']=='teacher@example.test')
other=next(r for r in credentials if r['email']=='student2@example.test')
channel=sys.argv[1]
assert channel in ('web','api')
with httpx.Client(base_url=origin,timeout=20,trust_env=False,proxy=os.environ.get('PAPER_TEST_PROXY') or None) as client:
    ready=client.get('/health/ready').json()
    if not ready['ready']:
        print(json.dumps({'ready':False,'blockers':ready['blockers']}));sys.exit(2)
    auth={'Authorization':'Bearer '+teacher['key']}
    enabled=client.post('/api/v3/teacher/accounts/'+student['account_id']+'/intake',headers=auth,json={'enabled':True})
    assert enabled.status_code==200, enabled.text
    if channel=='web':
        login=client.post('/api/v3/login',json={'email':student['email'],'key':student['key']})
        assert login.status_code==200
        headers={'Origin':origin,'X-Portal-Role':'student','X-CSRF-Token':login.json()['csrf']}
    else:
        headers={'Authorization':'Bearer '+student['key']}
    account=student['account_id']
    contract=client.get(f'/api/v3/accounts/{account}/signal-contract',headers=headers).json()
    products=contract['instruments']
    candidate=next(p for p in products if not p.get('zero_only') and p['market']=='alpha')
    now=now_ms()
    body={k:contract[k] for k in ('account_id','schema_version','account_mode','strategy_id','strategy_version','rule_version','data_snapshot_id','universe_version','data_cutoff_at')}
    body.update(signal_id=f'real-alpha-{channel}-{now}',sequence=contract['last_sequence']+1,
        generated_at=iso(now),valid_from=iso(now),expires_at=iso(now+600000),status='target',
        targets=[{'instrument_id':p['id'],'weight':('0.01' if channel=='web' else '0.02') if p['id']==candidate['id'] else '0'} for p in products])
    response=client.post('/api/v3/signals',headers=headers,json=body)
    assert response.status_code==202, response.text
    retry=client.post('/api/v3/signals',headers=headers,json=body)
    assert retry.status_code==200 and retry.json()['duplicate']
    for _ in range(60):
        detail_response=client.get(f"/api/v3/accounts/{account}/signals/{body['signal_id']}",headers=headers)
        assert detail_response.status_code==200, detail_response.text
        detail=detail_response.json()
        if detail['status'] not in ('accepted','running'):break
        time.sleep(.25)
    assert detail['status']=='completed', detail
    orders=[o for o in detail['orders'] if o['status']=='completed']
    assert len(orders)==1
    order=orders[0];sha=order['execution_snapshot_id']
    book=client.get('/api/v3/data/order-books/'+sha,headers=headers).json()
    teacher_book=client.get('/api/v3/data/order-books/'+sha,headers=auth).json()
    assert book==teacher_book
    assert client.get('/api/v3/data/order-books/'+sha,headers={'Authorization':'Bearer '+other['key']}).status_code==404
    own=client.get(f'/api/v3/accounts/{account}/summary',headers=headers).json()
    all_students=client.get('/api/v3/teacher/courses/dev-course/accounts',headers=auth).json()
    teacher_view=next(r for r in all_students['items'] if r['account_id']==account)
    assert own==teacher_view and own['valuation'] is not None
    teacher_detail=client.get(f"/api/v3/accounts/{account}/signals/{body['signal_id']}",headers=auth).json()
    assert detail==teacher_detail
    evidence=client.get('/api/v3/evidence/'+sha,headers=auth).json()
    assert evidence['endpoint'].startswith('https://www.binance.com/')
    assert evidence['fee_rule']['rate']=='0.0001' and evidence['fee_rule']['identity']['chain_id']=='56'
    assert 'bids' not in evidence and 'asks' not in evidence
    report={'checked_at':iso(now_ms()),'scope':'local HTTP web cookie+CSRF / Bearer API; not browser UI automation',
        'synthetic':False,'channel':channel,'signal_id':body['signal_id'],'receipt':detail['status'],
        'account_id':account,'instrument_id':candidate['id'],'order':order,'valuation':own['valuation'],
        'source_update_id':evidence['source_update_id'],'source_endpoint':evidence['endpoint'],
        'fee_rule':evidence['fee_rule'],'teacher_summary_matches':True,'teacher_history_matches':True,
        'teacher_book_matches':True,'other_student_denied':True,'idempotent_retry':True,
        'single_saved_book':True,'saved_side':evidence['trial']['side'],'levels':len(evidence['trial']['levels'])}
    prefix=os.environ.get('PAPER_TEST_REPORT_PREFIX','real-alpha')
    Path('qa/'+prefix+'-'+channel+'-acceptance.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:report[k] for k in ('channel','signal_id','receipt','instrument_id','valuation','teacher_summary_matches')},ensure_ascii=False))
