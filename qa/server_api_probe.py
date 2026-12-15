"""Read-only public API probe, runnable via SSH stdin without installing packages."""
import json, time, os, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from datetime import datetime, timezone

alpha='https://www.binance.com/bapi/defi/v1/public/alpha-trade/'
um='https://fapi.binance.com/fapi/v1/'
end=int(time.time()*1000)//3600000*3600000
window='&interval=1h&limit=1&startTime='+str(end-3600000)+'&endTime='+str(end-1)
cases=[('alpha_exchange',alpha+'get-exchange-info'),('alpha_kline',alpha+'klines?symbol=ALPHA_1005USDT'+window),
       ('alpha_book',alpha+'fullDepth?symbol=ALPHA_1005USDT&limit=1000'),('um_exchange',um+'exchangeInfo'),
       ('um_kline',um+'klines?symbol=BTCUSDT'+window),('um_mark_kline',um+'markPriceKlines?symbol=BTCUSDT'+window),
       ('um_book',um+'depth?symbol=BTCUSDT&limit=1000'),('um_funding',um+'fundingRate?symbol=BTCUSDT&limit=1')]

def check(case):
    name,url=case;out={'name':name,'url':url};start=time.monotonic()
    try:
        with urllib.request.urlopen(url,timeout=15) as response:
            out['http_status']=response.status
            data=json.loads(response.read(),parse_float=str)
        if isinstance(data,dict) and 'code' in data:
            out['api_code']=str(data['code'])
            if str(data['code']) not in ('0','000000'):
                out['ok']=False;return out
            data=data.get('data',data)
        out['ok']=True
        if name.endswith('exchange'):
            out['tradable_usdt_products']=sum(s.get('status')=='TRADING' and s.get('quoteAsset')=='USDT' and
                (name.startswith('alpha') or s.get('contractType')=='PERPETUAL' and s.get('marginAsset')=='USDT') for s in data['symbols'])
        elif name.endswith('book'):
            out.update(best_bid=data['bids'][0][0],best_ask=data['asks'][0][0],bid_levels=len(data['bids']),ask_levels=len(data['asks']),source_update_id=str(data['lastUpdateId']))
            out['uncrossed']=Decimal(out['best_bid'])<Decimal(out['best_ask'])
        elif 'kline' in name:
            out['rows']=len(data)
            out['closed_hour_matches']=bool(data and int(data[0][0])==end-3600000 and int(data[0][6])==end-1)
        else:
            out['latest_event']=data[-1] if data else None
    except urllib.error.HTTPError as exc:
        out.update(ok=False,http_status=exc.code)
    except Exception as exc:
        out.update(ok=False,error_type=type(exc).__name__,error=str(exc))
    out['elapsed_seconds']=round(time.monotonic()-start,3)
    return out

with ThreadPoolExecutor(max_workers=3) as pool:
    results=list(pool.map(check,cases))
print(json.dumps({'checked_at':datetime.now(timezone.utc).isoformat(),'execution_location':'deployment_server',
    'read_only':True,'signals_submitted':0,'pm_read_key_in_environment':bool(os.environ.get('BINANCE_READ_KEY')),
    'pm_read_secret_in_environment':bool(os.environ.get('BINANCE_READ_SECRET')),'results':results}))
