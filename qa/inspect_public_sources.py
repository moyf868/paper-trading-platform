"""Inspect anonymous Binance website responses; no cookies or credentials."""
import httpx, re, json
from pathlib import Path
out=Path('qa/public-pages'); out.mkdir(exist_ok=True)
client=httpx.Client(proxy='http://127.0.0.1:7897',timeout=20)
for name,url in {
    'fees':'https://www.binance.com/en/fee/futureFee',
    'pm':'https://www.binance.com/en/futures/trading-parameters/perpetual/portfolio-margin',
}.items():
    r=client.get(url)
    (out/(name+'.html')).write_text(r.text,encoding='utf-8')
    scripts=re.findall(r'<script[^>]+src="([^"]+)',r.text)
    print(json.dumps({'page':name,'status':r.status_code,'bytes':len(r.content),'scripts':scripts[-15:]}))
