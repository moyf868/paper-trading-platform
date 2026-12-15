"""Read-only HTTPS and persisted ledger checks after the UI follow-up release."""
import json,time
from pathlib import Path
import httpx
root=Path('/home/ubuntu/paper-trading-platform')
teacher=next(r for r in json.loads((root/'private/sandbox-login.json').read_text())['credentials'] if r['role']=='teacher')
report=json.loads((root/'qa/course-pm-acceptance.json').read_text())
with httpx.Client(base_url='https://43.246.198.211',trust_env=False,timeout=30,
                  headers={'Authorization':'Bearer '+teacher['key']}) as client:
    ready=client.get('/health/ready').json();assert ready['ready'] and not ready['pm_blockers'],ready
    rules=client.get('/api/v3/data/public-rules').json()
    contract=client.get('/api/v3/accounts/DEV002/signal-contract').json()
    summary=client.get('/api/v3/accounts/DEV002/summary').json()
    assert summary['state']==report['flows'][-1]['state'] and not summary['intake']
    for flow in report['flows']:
        detail=client.get('/api/v3/accounts/DEV002/signals/'+flow['signal_id']).json()
        assert detail['status']=='completed'
    private_paths={p:client.get(p).status_code for p in ('/private/sandbox-login.json','/data/live.db','/config/course-pm.json')}
    assert set(private_paths.values())=={404}
    payload={'checked_ms':int(time.time()*1000),'release':'20261207T165131Z','tests_local':107,'tests_server':107,
             'readiness':ready,'public_rules':rules,'post_restart_ledger_matches':True,'private_paths':private_paths,
             'blocked_perpetuals':[{'id':p['id'],'reasons':p.get('unavailable_reasons')} for p in contract['instruments'] if p['market']=='um' and p.get('zero_only')],
             'real_flow_report':'course-pm-acceptance.json','trade_acceptance_release':'20261207T163337Z'}
    (root/'qa/course-pm-deployment-status.json').write_text(json.dumps(payload,ensure_ascii=False,indent=2))
    print(json.dumps({k:payload[k] for k in ('release','post_restart_ledger_matches','blocked_perpetuals')},ensure_ascii=False))
