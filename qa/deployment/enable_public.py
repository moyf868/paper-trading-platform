from pathlib import Path
import subprocess
root=Path('/home/ubuntu/paper-trading-platform')
release=root/'releases/20261207T073215Z'
api=release/'paper/api.py'
backup=root/'qa/api.before-https.py'
if not backup.exists(): backup.write_bytes(api.read_bytes())
api.with_suffix('.py.next').replace(api)
unit=Path('/etc/systemd/system/hkquant-paper-debug.service')
backup=root/'qa/service.before-https.txt'
if not backup.exists(): backup.write_bytes(unit.read_bytes())
text=unit.read_text().replace('PAPER_ORIGIN=http://127.0.0.1:18080','PAPER_ORIGIN=https://43.246.198.211')
unit.write_text(text)
conf=Path('/www/server/panel/vhost/nginx/hkquant-paper.conf')
conf.write_text(conf.read_text().replace('/api/auth/login','/api/v3/login'))
subprocess.run(['/www/server/nginx/sbin/nginx','-t'],check=True)
subprocess.run(['/www/server/nginx/sbin/nginx','-s','reload'],check=True)
subprocess.run(['systemctl','daemon-reload'],check=True)
subprocess.run(['systemctl','restart','hkquant-paper-debug'],check=True)
