"""Run with sudo on the target host. Add one vhost; preserve existing sites."""
from pathlib import Path
import subprocess
import sys

IP = '43.246.198.211'
ROOT = Path('/home/ubuntu/paper-trading-platform')
VHOST = Path('/www/server/panel/vhost/nginx/hkquant-paper.conf')
WEBROOT = Path('/var/lib/hkquant-acme')

def run(*args):
    subprocess.run(args, check=True)

def install_vhost(text):
    old = VHOST.read_bytes() if VHOST.exists() else None
    VHOST.write_text(text)
    try:
        run('/www/server/nginx/sbin/nginx', '-t')
    except BaseException:
        if old is None:
            VHOST.unlink()
        else:
            VHOST.write_bytes(old)
        raise
    run('/www/server/nginx/sbin/nginx', '-s', 'reload')

HTTP = '''server {
    listen 80;
    server_name 43.246.198.211;
    location ^~ /.well-known/acme-challenge/ { root /var/lib/hkquant-acme; }
    location / { return 308 https://43.246.198.211$request_uri; }
}
'''

if sys.argv[1] == 'challenge':
    (WEBROOT/'.well-known/acme-challenge').mkdir(parents=True, exist_ok=True)
    (WEBROOT/'.well-known/acme-challenge/hkquant-check').write_text('hkquant-paper-acme-ready\n')
    install_vhost(HTTP)
elif sys.argv[1] == 'certificate':
    if not Path('/opt/hkquant-certbot/bin/certbot').exists():
        run(str(ROOT/'tooling/bin/uv'), 'venv', '--python', str(ROOT/'venv/bin/python'), '/opt/hkquant-certbot')
        run(str(ROOT/'tooling/bin/uv'), 'pip', 'install', '--python', '/opt/hkquant-certbot/bin/python', 'certbot>=5.4,<6')
    common = ['/opt/hkquant-certbot/bin/certbot', 'certonly', '--non-interactive', '--agree-tos',
              '--register-unsafely-without-email', '--preferred-profile', 'shortlived', '--webroot',
              '--webroot-path', str(WEBROOT), '--ip-address', IP, '--cert-name', 'hkquant-paper-ip']
    run(*common, '--staging', '--config-dir', '/etc/hkquant-acme-staging',
        '--work-dir', '/var/lib/hkquant-acme-staging', '--logs-dir', '/var/log/hkquant-acme-staging')
    run(*common)
    install_vhost(HTTP + '''
limit_req_zone $binary_remote_addr zone=paper_login:10m rate=10r/m;
server {
    listen 443 ssl;
    server_name 43.246.198.211;
    ssl_certificate /etc/letsencrypt/live/hkquant-paper-ip/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/hkquant-paper-ip/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    client_max_body_size 2m;
    access_log off;
    location = /api/v3/login {
        limit_req zone=paper_login burst=10 nodelay;
        limit_req_status 429;
        proxy_pass http://127.0.0.1:18080;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $remote_addr;
    }
    location / {
        proxy_pass http://127.0.0.1:18080;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_read_timeout 30s;
    }
}
''')
    hook = Path('/etc/letsencrypt/renewal-hooks/deploy/hkquant-nginx')
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text('#!/bin/sh\n/www/server/nginx/sbin/nginx -t && /www/server/nginx/sbin/nginx -s reload\n')
    hook.chmod(0o755)
    Path('/etc/systemd/system/hkquant-cert-renew.service').write_text('''[Unit]
Description=Renew HKQuant short-lived IP certificate
[Service]
Type=oneshot
ExecStart=/opt/hkquant-certbot/bin/certbot renew --quiet
''')
    Path('/etc/systemd/system/hkquant-cert-renew.timer').write_text('''[Unit]
Description=Check HKQuant IP certificate renewal every four hours
[Timer]
OnCalendar=*-*-* 00,04,08,12,16,20:00:00
RandomizedDelaySec=300
Persistent=true
[Install]
WantedBy=timers.target
''')
    run('systemctl', 'daemon-reload')
    run('systemctl', 'enable', '--now', 'hkquant-cert-renew.timer')
    run('/opt/hkquant-certbot/bin/certbot', 'renew', '--dry-run')
else:
    raise SystemExit('Use challenge or certificate')
