"""Read already-observed official website JS as text, never execute it."""
import json,re,concurrent.futures
from pathlib import Path
import httpx
folder=Path('qa/official-pm-scripts');folder.mkdir(exist_ok=True)
urls=json.loads(Path('qa/official-pm-script-urls.json').read_text())
def read(url):
    try:
        response=httpx.get(url,timeout=15,proxy='http://127.0.0.1:7897')
        response.raise_for_status()
        path=folder/url.rsplit('/',1)[-1];path.write_text(response.text,'utf-8')
        matches=list(re.finditer(r'collateral|negative[Bb]alance|mortgage|interestRate',response.text))
        return {'file':path.name,'bytes':len(response.content),'matches':len(matches),
                'samples':[response.text[max(0,m.start()-90):m.end()+120] for m in matches[:7]]}
    except Exception as exc:return {'url':url,'error':type(exc).__name__}
with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
    for result in pool.map(read,urls):
        if result.get('matches') or result.get('error'): print(json.dumps(result))
