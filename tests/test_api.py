import json
from fastapi.testclient import TestClient
from sqlalchemy import select
from paper.api import create_app
from paper.storage import Credential
from conftest import body_for


def test_public_https_never_uses_insecure_live_local_cookie(env):
    s,clock,keys,users=env
    s.mode='live'
    cred=keys[0]
    with TestClient(create_app(s,origin='https://43.246.198.211',local_http=True),base_url='https://43.246.198.211') as client:
        response=client.post('/api/v3/login',json={'email':cred['email'],'key':cred['key']})
        assert response.status_code==200
        assert 'Secure' in response.headers['set-cookie'] and 'HttpOnly' in response.headers['set-cookie']


def test_settlement_rows_follow_account_authorization(env):
    s,clock,keys,users=env
    student=next(k for k in keys if k['email']=='student1@example.test')
    with TestClient(create_app(s)) as client:
        headers={'Authorization':'Bearer '+student['key']}
        assert client.get('/api/v3/accounts/DEV001/settlements',headers=headers).status_code==200
        assert client.get('/api/v3/accounts/DEV002/settlements',headers=headers).status_code==404


def test_new_tab_recovers_csrf_without_exposing_session_cookie_or_rotating_token(env):
    s,clock,keys,users=env
    key=next(k for k in keys if k['email']=='student1@example.test')
    app=create_app(s,origin='http://testserver')
    with TestClient(app) as first,TestClient(app) as second:
        login=first.post('/api/v3/login',json={'email':key['email'],'key':key['key']}).json()
        second.cookies.update(first.cookies)
        recovered=second.get('/api/v3/session/csrf').json()
        assert recovered=={'csrf':login['csrf']}
        assert recovered['csrf']!=first.cookies.get('paper_student_session')
        headers={'Origin':'http://testserver','X-CSRF-Token':recovered['csrf']}
        assert second.post('/api/v3/signals',json=body_for(s,clock,users[key['email']]),headers=headers).status_code==202
        assert first.get('/api/v3/session/csrf').json()==recovered
        assert second.get('/api/v3/session/csrf',headers={'Origin':'https://evil.test'}).status_code==403
        assert second.get('/api/v3/session/csrf',headers={'X-Portal-Role':'teacher'}).status_code==401


def test_email_key_session_csrf_and_role_isolation(env):
    s,clock,keys,users=env
    with TestClient(create_app(s,origin='http://testserver')) as client:
        cred=next(k for k in keys if k['email']=='student1@example.test')
        response=client.post('/api/v3/login',json={'email':cred['email'],'key':cred['key']})
        assert response.status_code==200 and 'HttpOnly' in response.headers['set-cookie']
        csrf=response.json()['csrf'];body=body_for(s,clock,users[cred['email']])
        assert client.post('/api/v3/signals',json=body).status_code==403
        assert client.post('/api/v3/signals',json=body,headers={'Origin':'http://evil.test','X-CSRF-Token':csrf}).status_code==403
        assert client.post('/api/v3/signals',json=body,headers={'Origin':'http://testserver','X-CSRF-Token':csrf}).status_code==202
        assert client.get('/api/v3/accounts/DEV002/summary').status_code==404
        assert client.get('/api/v3/teacher/courses/dev-course/accounts').status_code==404
        assert client.get('/private/sandbox-login.json').status_code==404
        assert client.get('/data/sandbox.db').status_code==404
        assert client.get('/student').status_code==200 and client.get('/teacher').status_code==200


def test_api_submission_teacher_observes_fill_and_revocation(env):
    s,clock,keys,users=env
    student=next(k for k in keys if k['email']=='student1@example.test')
    teacher=next(k for k in keys if k['role']=='teacher')
    with TestClient(create_app(s)) as client:
        sh={'Authorization':'Bearer '+student['key']};th={'Authorization':'Bearer '+teacher['key']}
        assert client.post('/api/v3/signals',json=body_for(s,clock,users[student['email']]),headers=sh).status_code==202
        s.run_once()
        detail=client.get('/api/v3/accounts/DEV001/signals/test-1',headers=th).json()
        assert detail['status']=='completed' and detail['source_channel']=='api'
        assert len(client.get('/api/v3/accounts/DEV001/fills',headers=th).json()['items'])==2
        assert client.post('/api/v3/signals',json=body_for(s,clock,users[student['email']]),headers=th).status_code==403
        with s.db.transaction() as db:
            db.scalar(select(Credential).where(Credential.email==student['email'])).active=0
        assert client.get('/api/v3/accounts/DEV001/summary',headers=sh).status_code==401


def test_duplicate_json_unknown_fields_and_request_limit(env):
    s,clock,keys,users=env;key=next(k for k in keys if k['email']=='student1@example.test')
    with TestClient(create_app(s)) as client:
        headers={'Authorization':'Bearer '+key['key']}
        body=body_for(s,clock,users[key['email']]);raw=json.dumps(body)
        assert client.post('/api/v3/signals',content='{"schema_version":"3",'+raw[1:],headers=headers).json()['code']=='DUPLICATE_JSON_KEY'
        assert client.post('/api/v3/signals',json={**body,'unexpected':1},headers=headers).json()['code']=='INVALID_FIELDS'
        body['targets'][0]['weight']=0.1
        assert client.post('/api/v3/signals',json=body,headers=headers).json()['code']=='INVALID_DECIMAL'
        assert client.post('/api/v3/signals',content=b'x'*2_000_001,headers=headers).status_code==413


def test_two_role_sessions_in_one_browser_do_not_overwrite(env):
    s,clock,keys,users=env
    student=next(k for k in keys if k['email']=='student1@example.test')
    teacher=next(k for k in keys if k['role']=='teacher')
    with TestClient(create_app(s,origin='http://testserver')) as browser:
        sr=browser.post('/api/v3/login',json={'email':student['email'],'key':student['key']}).json()
        tr=browser.post('/api/v3/login',json={'email':teacher['email'],'key':teacher['key']}).json()
        sh={'Origin':'http://testserver','X-Portal-Role':'student','X-CSRF-Token':sr['csrf']}
        th={'Origin':'http://testserver','X-Portal-Role':'teacher','X-CSRF-Token':tr['csrf']}
        assert browser.get('/api/v3/me',headers=sh).json()['role']=='student'
        assert browser.get('/api/v3/me',headers=th).json()['role']=='teacher'
        assert browser.post('/api/v3/signals',json=body_for(s,clock,users[student['email']]),headers=sh).status_code==202
        s.run_once()
        assert len(browser.get('/api/v3/accounts/DEV001/fills',headers=th).json()['items'])==2
        assert browser.post('/api/v3/logout',json={},headers=th).status_code==200
        assert browser.get('/api/v3/me',headers=sh).status_code==200
        assert browser.get('/api/v3/me',headers=th).status_code==401
