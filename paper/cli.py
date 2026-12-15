import argparse
import json
import os
from pathlib import Path
import secrets
import time
from sqlalchemy import select
from .api import create_app
from .common import now_ms
from .collector import sandbox_snapshot, collect_hour
from .market import SandboxMarket, Binance
from .service import TradingService, initial_state, key_hash
from .storage import Database, EvidenceStore, Service, Account, Credential, Order, HourInput, MarketUniverse, Record
from .live_collector import LiveCollector


def build(mode):
    Path("data").mkdir(exist_ok=True)
    url = os.environ.get("PAPER_DATABASE_URL", "sqlite:///data/sandbox.db" if mode == "sandbox" else "sqlite:///data/live.db")
    db = Database(url)
    store = EvidenceStore(os.environ.get("PAPER_EVIDENCE_DIR", "data/sandbox-evidence" if mode == "sandbox" else "data/live-evidence"))
    market = SandboxMarket() if mode == "sandbox" else Binance()
    return TradingService(db, store, market, mode)


def provision_sandbox(service, count=3):
    if service.mode != "sandbox":
        raise RuntimeError("Synthetic accounts require an isolated sandbox database")
    credentials = []
    with service.db.transaction() as db:
        state = service.db.lock(db)
        if state.mode != "sandbox":
            raise RuntimeError("Not a sandbox database")
        for index in range(1, count+1):
            ident = f"DEV{index:03d}"
            if not db.get(Account, ident):
                email = f"student{index}@example.test"
                db.add(Account(id=ident, course="dev-course", email=email, state=initial_state(), created_ms=service.clock()))
                db.flush()
                key = "ptk_" + secrets.token_urlsafe(32)
                db.add(Credential(key_hash=key_hash(key), email=email, role="student", account_id=ident, course="dev-course"))
                credentials.append({"email": email, "key": key, "account_id": ident, "role": "student"})
        for role in ("teacher", "admin"):
            email = role + "@example.test"
            if not db.scalar(select(Credential).where(Credential.email == email)):
                key = "ptk_" + secrets.token_urlsafe(32)
                db.add(Credential(key_hash=key_hash(key), email=email, role=role, account_id=None, course="dev-course"))
                credentials.append({"email": email, "key": key, "role": role})
        if state.status == "not_ready":
            state.status, state.reason = "running", "synthetic sandbox only"
    sandbox_snapshot(service.db, service.clock)
    return credentials


def provision_local_viewers(service):
    """Reuse only existing example.test development logins; no sandbox ledger copy."""
    path = Path('private/sandbox-login.json')
    if not path.exists():
        raise RuntimeError('Local development login file is missing; no real students are automatically imported')
    credentials = json.loads(path.read_text(encoding='utf-8'))['credentials']
    with service.db.transaction() as db:
        if service.db.lock(db).mode != 'live':
            raise RuntimeError('Live viewers require a separate live database')
        for row in credentials:
            if not row['email'].endswith('@example.test') or row['role'] not in ('student', 'teacher', 'admin'):
                raise RuntimeError('Only example.test development identities can be provisioned here')
            account_id = row.get('account_id')
            if row['role'] == 'student' and not db.get(Account, account_id):
                db.add(Account(id=account_id, course='dev-course', email=row['email'], state=initial_state(), intake=0, created_ms=service.clock()))
                db.flush()
            hashed = key_hash(row['key'])
            if not db.get(Credential, hashed):
                db.add(Credential(key_hash=hashed, email=row['email'], role=row['role'], account_id=account_id, course='dev-course'))


def main():
    parser = argparse.ArgumentParser(description="HKQuant paper trading; never places exchange orders")
    parser.add_argument("command", choices=["init", "sandbox", "live-local", "serve", "worker", "collect-hour", "collector", "verify-evidence", 'probe', 'pm-check', 'public-rules-check', 'public-rules-refresh', 'public-rules-import'])
    parser.add_argument('--file',type=Path,help='Versioned official public rule snapshot JSON; contains no credentials')
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--cutoff-ms", type=int)
    parser.add_argument('--history-hours', type=int, default=24)
    args = parser.parse_args()
    if args.command.startswith('public-rules-'):
        from .public_rules import PublicRules
        rules=PublicRules()
        if args.command=='public-rules-import':
            if not args.file: parser.error('--file is required')
            rules.install(json.loads(args.file.read_text('utf-8')))
        elif args.command=='public-rules-refresh':
            rules.refresh_brackets(Binance(public_rules=rules))
        print(json.dumps(rules.status(),ensure_ascii=False,indent=2))
        return
    if not 1 <= args.history_hours <= 499:
        parser.error('--history-hours must be between 1 and 499')
    mode = "sandbox" if args.command == "sandbox" else 'live' if args.command == 'live-local' else os.environ.get("PAPER_MODE", "live")
    if mode not in ("sandbox", "live"):
        parser.error("PAPER_MODE must be sandbox or live")
    if args.command == 'live-local':
        os.environ.setdefault('PAPER_MARKETS', 'alpha')
    service = build(mode)
    if args.command in ("init", "sandbox", "live-local"):
        service.db.initialize(mode)
    if args.command == "init":
        print(json.dumps({"initialized": True, "mode": mode, "live_trading_ready": False}))
        return
    if args.command == 'probe':
        from .diagnostics import probe_binance
        print(json.dumps(probe_binance(service)), flush=True)
        return
    if args.command == 'pm-check':
        from .diagnostics import probe_pm
        report = probe_pm(service)
        Path('qa').mkdir(exist_ok=True)
        Path('qa/pm-server-check.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps({'status':report['status'],'error':report.get('error'),'report':'qa/pm-server-check.json'}),flush=True)
        return
    if args.command == "sandbox":
        if args.host not in ("127.0.0.1", "localhost", "::1"):
            parser.error("Sandbox must bind to loopback")
        credentials = provision_sandbox(service)
        if credentials:
            Path("private").mkdir(exist_ok=True)
            path = Path("private/sandbox-login.json")
            if path.exists():
                previous = json.loads(path.read_text(encoding="utf-8"))
                credentials = previous.get("credentials", []) + credentials
            path.write_text(json.dumps({"synthetic_only": True, "credentials": credentials}, indent=2), encoding="utf-8")
        print("Synthetic sandbox. Login credentials: private/sandbox-login.json (not served over HTTP).", flush=True)
    if args.command == 'live-local':
        if args.host not in ('127.0.0.1', 'localhost', '::1'):
            parser.error('live-local must bind to loopback')
        provision_local_viewers(service)
        LiveCollector(service.db, service.evidence, service.market).publish_stored()
        print('Real Binance data; isolated live database; existing example.test logins. Trading remains gated by readiness.', flush=True)
    if args.command in ("serve", "sandbox", 'live-local'):
        if mode == "sandbox" and args.host not in ("127.0.0.1", "localhost", "::1"):
            parser.error("Sandbox must bind to loopback")
        import uvicorn
        if args.command in ("serve", 'live-local'):
            service.restart_boundary()
        uvicorn.run(create_app(service, origin=os.environ.get("PAPER_ORIGIN", f"http://127.0.0.1:{args.port}"), embedded_worker=args.command in ('sandbox','live-local'),
                              embedded_collector=args.command == 'live-local', local_http=args.command == 'live-local'), host=args.host, port=args.port, access_log=False)
    elif args.command == "worker":
        while True:
            try:
                service.activate_ready()
                if mode=='live':
                    service.pm_runtime.tick()
                service.run_once()
            except Exception as exc:
                from .common import Problem
                if not isinstance(exc,Problem) or exc.code not in ('EXCHANGE_UNAVAILABLE','LIVE_INPUTS_NOT_READY'):
                    service.trip(exc.code if isinstance(exc,Problem) else 'BACKGROUND_WORKER_FAILED')
            time.sleep(.2)
    elif args.command in ("collect-hour", "collector"):
        if mode == 'live':
            collector = LiveCollector(service.db, service.evidence, service.market)
            if args.command == 'collector':
                collector.run(args.history_hours)
            else:
                result = collector.collect(args.cutoff_ms, args.history_hours)
                print(json.dumps(result), flush=True)
            return
        while True:
            cutoff = args.cutoff_ms or now_ms() // 3600000 * 3600000
            if mode == "sandbox":
                ident = sandbox_snapshot(service.db)
                service.publish_equity(ident)
                result = {"published": True, "snapshot_id": ident, "synthetic": True}
            else:
                result = collect_hour(service.db, service.evidence, service.market, cutoff)
            print(json.dumps(result), flush=True)
            if args.command == "collect-hour":
                break
            # Retry incomplete collection after a minute; refresh at every new hour.
            last = cutoff
            while now_ms() // 3600000 * 3600000 == last and result.get("published"):
                time.sleep(5)
            if not result.get("published"):
                time.sleep(30)
    elif args.command == "verify-evidence":
        references = set()
        with service.db.transaction() as db:
            references.update(db.scalars(select(Order.evidence_hash).where(Order.evidence_hash.is_not(None))))
            references.update(db.scalars(select(HourInput.evidence_hash)))
            for row in db.scalars(select(MarketUniverse)):
                references.add(row.data['evidence_hash'])
            for row in db.scalars(select(Record).where(Record.kind == 'alpha_observation')):
                references.add(row.data['evidence_hash'])
        for sha in references:
            service.evidence.get(sha)
        print(json.dumps({"verified_references": len(references), "scope": "saved execution books, live hours, catalogs and Alpha observations; hash integrity only, not restore validation"}))


if __name__ == "__main__":
    main()
