"""Install one hash-verified release, test first, snapshot DB, restart or rollback."""
from pathlib import Path
import subprocess,sqlite3,tarfile,hashlib,json,sys,os,time,urllib.request
root=Path('/home/ubuntu/paper-trading-platform')
release,sha=sys.argv[1:3]
if not release.isalnum(): raise SystemExit('invalid release')
archive=Path('/home/ubuntu')/('paper-'+release+'.tar.gz')
assert hashlib.sha256(archive.read_bytes()).hexdigest()==sha
destination=root/'releases'/release
destination.mkdir()
with tarfile.open(archive) as source:source.extractall(destination,filter='data')
for name in ('private','data'):(destination/name).symlink_to(root/name,target_is_directory=True)
python=str(root/'venv/bin/python')
env={**os.environ,'PAPER_MARKETS':'alpha,um'}
subprocess.run([python,'-m','pytest','-q','--junitxml='+str(root/'qa'/('tests-'+release+'.xml'))],cwd=destination,env=env,check=True)
unit=Path('/etc/systemd/system/hkquant-paper-debug.service')
old=unit.read_text()
backup=root/'backups'/release
backup.mkdir(parents=True)
(backup/'service.txt').write_text(old)
subprocess.run(['sudo','systemctl','stop','hkquant-paper-debug'],check=True)
try:
    with sqlite3.connect(root/'data/live.db') as src,sqlite3.connect(backup/'live.db') as dst:src.backup(dst)
    # Immutable evidence stays at its existing content-addressed paths; record its
    # inventory. DB backup is NOT claimed as a tested full off-host restore.
    (backup/'evidence-inventory.txt').write_text('\n'.join(str(p.relative_to(root/'data/evidence')) for p in (root/'data/evidence').rglob('*.json.gz')))
    lines=[]
    for line in old.splitlines():
        if line.startswith('EnvironmentFile=') and line.endswith('/private/binance-read.env'): continue
        lines.append('WorkingDirectory='+str(destination) if line.startswith('WorkingDirectory=') else line)
    candidate=root/'qa/service.next'
    candidate.write_text('\n'.join(lines)+'\n')
    subprocess.run(['sudo','install','-m','644',str(candidate),str(unit)],check=True)
    subprocess.run(['sudo','systemctl','daemon-reload'],check=True)
    subprocess.run(['sudo','systemctl','start','hkquant-paper-debug'],check=True)
    for attempt in range(20):
        try:
            with urllib.request.urlopen('http://127.0.0.1:18080/health/live',timeout=2) as response:
                assert json.load(response)['service']=='hkquant-paper'
            break
        except Exception:
            if attempt==19:raise
            time.sleep(1)
except BaseException:
    subprocess.run(['sudo','install','-m','644',str(backup/'service.txt'),str(unit)],check=True)
    subprocess.run(['sudo','systemctl','daemon-reload'],check=True)
    subprocess.run(['sudo','systemctl','restart','hkquant-paper-debug'],check=True)
    raise
print(json.dumps({'release':release,'sha256':sha,'deployed':True,'database_backup':str(backup/'live.db')}),flush=True)
