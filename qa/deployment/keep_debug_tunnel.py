"""Loopback-only SSH tunnel; pinned server identity and bounded reconnect attempts."""
import subprocess,time,json,urllib.request
from pathlib import Path
root=Path(__file__).resolve().parents[2]
log=root/'data'/'server-debug-tunnel.log'
log.parent.mkdir(exist_ok=True)
try:
    with urllib.request.urlopen('http://127.0.0.1:18080/health/live',timeout=2) as response:
        if json.load(response).get('service')=='hkquant-paper':
            print('Debug endpoint already available: http://127.0.0.1:18080/student')
            raise SystemExit(0)
except (OSError,ValueError):
    pass
base=['ssh','-N','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes',
      '-o','KexAlgorithms=curve25519-sha256','-o','ConnectTimeout=15',
      '-o','ExitOnForwardFailure=yes','-o','ServerAliveInterval=15','-o','ServerAliveCountMax=3',
      '-L','127.0.0.1:18080:127.0.0.1:18080','-L','127.0.0.1:18022:127.0.0.1:22']
proxy='ProxyCommand="C:/Program Files/Git/mingw64/bin/connect.exe" -H 127.0.0.1:7897 %h %p'
with log.open('a',encoding='utf-8') as output:
    for attempt in range(12):
        route=proxy if attempt%3!=2 else 'ProxyCommand=none'
        print('Tunnel attempt',attempt+1,'proxy' if route==proxy else 'direct',file=output,flush=True)
        result=subprocess.run(base+['-o',route,'ubuntu@43.246.198.211'],stdout=output,stderr=output)
        print('Tunnel exit',result.returncode,file=output,flush=True)
        if result.returncode==0:break
        time.sleep(3)
