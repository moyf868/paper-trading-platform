"""Inspect anonymous official public rule sources; no credentials or account API."""
import json,re,urllib.request
from pathlib import Path
root=Path('qa/public-rules');root.mkdir(parents=True,exist_ok=True)
urls={
 'collateral':'https://api.binance.com/sapi/v2/portfolio/retail/collateralRate',
 'index':'https://api.binance.com/sapi/v1/portfolio/asset-index-price',
 'brackets':'https://fapi.binance.com/fapi/v1/leverageBracket',
 'public-page':'https://www.binance.com/en/futures/trading-parameters/perpetual/portfolio-margin',
 'leverage-page':'https://www.binance.com/en/futures/trading-parameters/perpetual/leverage-margin',
 'fee-page':'https://www.binance.com/en/fee/futureFee'}
for name,url in urls.items():
 try:
  with urllib.request.urlopen(urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0'}),timeout=15) as r:
   body=r.read().decode();(root/(name+'.txt')).write_text(body)
   print(name,r.status,len(body),flush=True)
   if name.endswith('page'):
    scripts=re.findall(r'<script[^>]+src=["\']([^"\']+)',body)
    print('scripts',scripts[-12:],flush=True)
   else: print(body[:250],flush=True)
 except Exception as e: print(name,type(e).__name__,str(e)[:100],flush=True)
