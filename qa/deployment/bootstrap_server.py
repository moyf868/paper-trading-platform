"""Explicit, isolated debug deployment. No existing website/database is changed."""
import hashlib,json,os,pathlib,secrets,subprocess,sys,tarfile
os.umask(0o077)
ROOT=pathlib.Path('/home/ubuntu/paper-trading-platform')
RELEASE=ROOT/'releases'/'20261207T073215Z'
ARCHIVE=pathlib.Path('/home/ubuntu/paper-20261207T073215Z.tar.gz')
EXPECTED='41c46d38ca5b642da39c1effd6dd0fe67b49354a95e408d52ed4d450ac14b205'

def run(*args,**kwargs):
    print('RUN',args[0], ' '.join(str(a) for a in args[1:]),flush=True)
    subprocess.run([str(a) for a in args],check=True,**kwargs)

assert hashlib.sha256(ARCHIVE.read_bytes()).hexdigest()==EXPECTED
ROOT.mkdir(exist_ok=True)
RELEASE.mkdir(parents=True,exist_ok=True)
with tarfile.open(ARCHIVE) as tar:
    for m in tar.getmembers():
        assert m.isfile() and not m.issym() and not m.islnk()
        assert (RELEASE/m.name).resolve().is_relative_to(RELEASE.resolve())
    tar.extractall(RELEASE)
for name in ['data','private','qa','tooling']:
    (ROOT/name).mkdir(exist_ok=True)
for name in ['data','private']:
    link=RELEASE/name
    if not link.exists():link.symlink_to(ROOT/name,target_is_directory=True)
env={**os.environ,'UV_PYTHON_INSTALL_DIR':str(ROOT/'python'),'UV_CACHE_DIR':str(ROOT/'cache'),
     'PYTHONPATH':str(ROOT/'tooling'),'PYTHONUNBUFFERED':'1'}
run(sys.executable,'-m','pip','install','--disable-pip-version-check','--target',ROOT/'tooling','uv==0.13.13')
run(sys.executable,'-m','uv','python','install','3.12',env=env)
run(sys.executable,'-m','uv','venv','--python','3.12',ROOT/'venv',env=env)
python=ROOT/'venv'/'bin'/'python'
run(sys.executable,'-m','uv','pip','install','--python',python,'-r',RELEASE/'requirements.lock',env=env)
run(python,'-m','pytest','-q','--disable-warnings','--tb=short','--junitxml='+str(ROOT/'qa'/'server-tests.xml'),cwd=RELEASE)
login=ROOT/'private'/'sandbox-login.json'
if not login.exists():
    rows=[{'email':f'student{i}@example.test','key':'ptk_'+secrets.token_urlsafe(32),'account_id':f'DEV{i:03d}','role':'student'} for i in range(1,4)]
    rows += [{'email':role+'@example.test','key':'ptk_'+secrets.token_urlsafe(32),'role':role} for role in ['teacher','admin']]
    login.write_text(json.dumps({'environment':'server_debug_real_market','credentials':rows},indent=2))
    login.chmod(0o600)
unit='''[Unit]
Description=HKQuant Paper Trading - isolated real-market debug
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=ubuntu
Group=ubuntu
WorkingDirectory={release}
Environment=PYTHONUNBUFFERED=1
Environment=PAPER_MARKETS=alpha,um
Environment=PAPER_ORIGIN=http://127.0.0.1:18080
Environment=PAPER_DATABASE_URL=sqlite:///{root}/data/live.db
Environment=PAPER_EVIDENCE_DIR={root}/data/evidence
ExecStart={python} -m paper.cli live-local --host 127.0.0.1 --port 18080
Restart=on-failure
RestartSec=5
TimeoutStopSec=30
UMask=0077
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
'''.format(release=RELEASE,root=ROOT,python=python)
target=pathlib.Path('/etc/systemd/system/hkquant-paper-debug.service')
if target.exists():
    assert target.read_text()==unit,'Existing service differs; refuse to replace'
else:
    staging=ROOT/'hkquant-paper-debug.service';staging.write_text(unit)
    run('sudo','-n','install','-m','644',staging,target)
run('sudo','-n','systemctl','daemon-reload')
run('sudo','-n','systemctl','enable','--now','hkquant-paper-debug.service')
run('systemctl','status','hkquant-paper-debug.service','--no-pager')
(ROOT/'qa'/'deployment.json').write_text(json.dumps({'release':str(RELEASE),'archive_sha256':EXPECTED,
    'service':'hkquant-paper-debug.service','listen':'127.0.0.1:18080','database':'sqlite_debug',
    'real_student_accounts_imported':False,'status':'started_waiting_for_collection'},indent=2))
print('DEPLOYMENT_STARTED',flush=True)
