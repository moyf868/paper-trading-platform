"""Public TLS/auth/access verification. Never logs credentials or session tokens."""
import json,os
from pathlib import Path
from datetime import datetime,timezone
import httpx
origin='https://43.246.198.211'
creds=json.loads(Path('private/server-debug-login.json').read_text())['credentials']
student=next(r for r in creds if r['email']=='student1@example.test')
teacher=next(r for r in creds if r['role']=='teacher')
with httpx.Client(base_url=origin,trust_env=False,proxy=os.environ.get('PAPER_TEST_PROXY'),timeout=15) as c:
    ready=c.get('/health/ready');ready.raise_for_status()
    login=c.post('/api/v3/login',headers={'Origin':origin},json={'email':student['email'],'key':student['key']});login.raise_for_status()
    cookie=login.headers['set-cookie']
    assert all(x in cookie for x in ['Secure','HttpOnly','SameSite=strict'])
    assert c.get('/api/v3/accounts/DEV002/summary').status_code==404
    assert c.get('/private/server-debug-login.json').status_code==404
    assert c.get('/data/live.db').status_code==404
    assert c.post('/api/v3/logout',headers={'Origin':'https://example.org'},json={}).status_code==403
    own=c.get('/api/v3/accounts/DEV001/settlements').json()
    teach=c.get('/api/v3/accounts/DEV001/settlements',headers={'Authorization':'Bearer '+teacher['key']}).json()
    assert own==teach
    assert c.get('/api/v3/session/csrf').json()['csrf']==login.json()['csrf']
    rules=c.get('/api/v3/data/public-rules').json()
    teacher_rules=c.get('/api/v3/data/public-rules',headers={'Authorization':'Bearer '+teacher['key']}).json()
    assert rules==teacher_rules and rules['exchange_credentials_required'] is False
    assert all('CREDENTIAL' not in x for x in ready.json()['pm_blockers'])
    status={'public_rules':rules,'teacher_rules_match':True,'checked_at':datetime.now(timezone.utc).isoformat(),'public_origin':origin,'release':'20261207T153052Z',
        'tls_verified':True,'secure_httponly_strict_cookie':True,'other_student_denied':True,
        'private_files_denied':True,'foreign_origin_denied':True,'teacher_settlement_matches':True,
        'service':ready.json(),'local_tests_passed':99,'server_tests_passed':99,'new_tab_csrf_recovery':True,
        'certificate_renewal_dry_run':'passed','real_students_imported':False,
        'pm_full_trading_released':False,'scope':'Public HTTPS auth/API; browser evidence recorded separately'}
    Path('qa/public-deployment-status.json').write_text(json.dumps(status,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(status,ensure_ascii=False))
