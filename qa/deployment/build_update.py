from pathlib import Path
from datetime import datetime,timezone
import tarfile,hashlib,json
root=Path(__file__).resolve().parents[2]
release=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
destination=root/'qa/deployment'/('paper-'+release+'.tar.gz')
files=[]
for directory in ['paper','web','config','tests']:
    files.extend(p for p in (root/directory).rglob('*') if p.is_file() and '__pycache__' not in p.parts)
files.extend(root/p for p in ['pyproject.toml','requirements.lock','README.md','assets/theme.js','qa/run_live_flow.py'])
with tarfile.open(destination,'w:gz') as out:
    for path in files: out.add(path,arcname=path.relative_to(root).as_posix())
record={'release':release,'archive':str(destination),'sha256':hashlib.sha256(destination.read_bytes()).hexdigest(),'files':len(files)}
(root/'qa/deployment/update.json').write_text(json.dumps(record,indent=2),encoding='utf-8')
print(json.dumps(record))
