from contextlib import asynccontextmanager
from pathlib import Path
import hashlib
import os
import secrets
import threading
from fastapi import FastAPI, Request, Query
from fastapi.responses import JSONResponse, FileResponse
from sqlalchemy import select
from .common import Problem, iso, strict_json, now_ms
from .storage import Database, EvidenceStore, LoginSession, Credential, Record
from .service import TradingService, key_hash
from .market import Binance, SandboxMarket
from .data_center import DataCenter, seed_sandbox_klines
from typing import Literal

ROOT = Path(__file__).resolve().parent.parent


def create_app(service=None, origin=None, embedded_worker=False, embedded_collector=False, local_http=False):
    mode = os.environ.get("PAPER_MODE", "live")
    if service is None:
        url = os.environ.get("PAPER_DATABASE_URL", "sqlite:///data/paper.db")
        service = TradingService(Database(url), EvidenceStore(os.environ.get("PAPER_EVIDENCE_DIR", "data/evidence")),
                                 SandboxMarket() if mode == "sandbox" else Binance(), mode)
    mode = service.mode
    origin = origin or os.environ.get("PAPER_ORIGIN", "http://127.0.0.1:8000")
    # live-local may sit behind a TLS reverse proxy; never downgrade its cookies.
    from urllib.parse import urlparse
    parsed_origin = urlparse(origin)
    local_http = bool(local_http and parsed_origin.scheme == 'http' and
                      parsed_origin.hostname in ('127.0.0.1', 'localhost', '::1'))
    stop = threading.Event()

    def worker():
        last_hour = None
        while not stop.is_set():
            try:
                if mode == 'live':
                    service.activate_ready()
                    service.pm_runtime.tick()
                    with service.db.transaction() as db:
                        snapshot = service.latest(db)
                        snapshot_id = snapshot.id if snapshot else None
                    if snapshot_id and snapshot_id != last_hour:
                        service.publish_equity(snapshot_id)
                        last_hour = snapshot_id
                    service.run_once()
                    stop.wait(.2)
                    continue
                current_hour = service.clock() // 3600000
                if current_hour != last_hour:
                    from .collector import sandbox_snapshot
                    snapshot_id = sandbox_snapshot(service.db, service.clock)
                    seed_sandbox_klines(service.db, service.clock)
                    service.publish_equity(snapshot_id)
                    last_hour = current_hour
                service.run_once()
            except Problem as exc:
                if exc.status==503 and exc.code not in ('EXCHANGE_UNAVAILABLE','LIVE_INPUTS_NOT_READY'):
                    service.trip(exc.code)
            except Exception:
                service.trip('BACKGROUND_WORKER_FAILED')
            stop.wait(.2)

    @asynccontextmanager
    async def lifespan(app):
        thread = None
        collection_thread = None
        if embedded_worker:
            if mode == 'sandbox':
                service.restart_boundary()
            thread = threading.Thread(target=worker, daemon=True)
            thread.start()
        if embedded_collector:
            if mode != 'live':
                raise RuntimeError('Real collector requires a live database')
            from .live_collector import LiveCollector
            collector = LiveCollector(service.db, service.evidence, service.market, stop=stop)
            collection_thread = threading.Thread(target=collector.run, daemon=True)
            collection_thread.start()
        yield
        stop.set()
        if thread:
            thread.join(timeout=3)
        if collection_thread:
            collection_thread.join(timeout=12)

    app = FastAPI(title="HKQuant Paper Trading", version="0.1.0", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.service = service

    @app.exception_handler(Problem)
    async def problem_handler(request, exc):
        headers = {"Retry-After": str(exc.details["retry_after"])} if exc.status == 429 and "retry_after" in exc.details else {}
        return JSONResponse({"code": exc.code, "request_id": getattr(request.state, "request_id", secrets.token_hex(8)),
                             "server_time": iso(service.clock()), **exc.details}, status_code=exc.status, headers=headers)

    @app.middleware("http")
    async def security(request, call_next):
        request.state.request_id = secrets.token_hex(8)
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            if request.headers.get("origin") and request.headers["origin"] != origin:
                return JSONResponse({"code": "ORIGIN_REJECTED"}, status_code=403)
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 2_000_000:
                    return JSONResponse({"code": "BODY_TOO_LARGE"}, status_code=413)
            request._body = bytes(body)
        response = await call_next(request)
        response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                                 "X-Frame-Options": "DENY", "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"})
        return response

    def principal(request):
        auth = request.headers.get("authorization", "")
        if auth.startswith("Bearer "):
            request.state.channel = "api"
            return service.authenticate_key(auth[7:])
        portal_role = request.headers.get("x-portal-role", "student")
        if portal_role not in ("student", "teacher"):
            raise Problem("INVALID_PORTAL", 403)
        cookie_name = "paper_" + portal_role + "_session"
        token = request.cookies.get(cookie_name)
        if not token or len(token) > 200:
            raise Problem("LOGIN_REQUIRED", 401)
        with service.db.transaction() as db:
            session = db.get(LoginSession, key_hash(token))
            if not session or session.expires_ms <= service.clock():
                raise Problem("LOGIN_REQUIRED", 401)
            key = db.get(Credential, session.key_hash)
            if not key or not key.active:
                raise Problem("LOGIN_REQUIRED", 401)
            if (portal_role == "student") != (key.role == "student"):
                raise Problem("WRONG_PORTAL_ROLE", 403)
            if request.method not in ("GET", "HEAD"):
                csrf = request.headers.get("x-csrf-token", "")
                if request.headers.get("origin") != origin or not secrets.compare_digest(key_hash(csrf), session.csrf_hash):
                    raise Problem("CSRF_REJECTED", 403)
            request.state.channel = "web"
            return {"key_hash": key.key_hash, "email": key.email, "role": key.role, "account_id": key.account_id, "course": key.course}

    @app.get("/health/live")
    def live():
        return {"service": "hkquant-paper", "version": "0.1.0", "mode": mode}

    @app.get("/health/ready")
    def ready():
        result = service.readiness()
        return JSONResponse(result, status_code=200 if result["ready"] else 503)

    @app.post("/api/v3/login")
    async def login(request: Request):
        body = strict_json(await request.body())
        if set(body) != {"email", "key"} or not isinstance(body["email"], str) or len(body["email"]) > 254 or not isinstance(body["key"], str):
            raise Problem("INVALID_LOGIN")
        ip_hash = hashlib.sha256((request.client.host if request.client else "unknown").encode()).hexdigest()
        with service.db.transaction() as db:
            service.db.lock(db)
            attempts = list(db.scalars(select(Record).where(Record.kind == "login_attempt", Record.created_ms > service.clock() - 60000)))
            if sum(r.data["ip_hash"] == ip_hash for r in attempts) >= 30:
                raise Problem("LOGIN_RATE_LIMIT", 429, retry_after=60)
            db.add(Record(id=secrets.token_hex(16), kind="login_attempt", created_ms=service.clock(), data={"ip_hash": ip_hash}))
        user = service.authenticate_key(body["key"], body["email"])
        token = secrets.token_urlsafe(32)
        csrf = key_hash('paper-csrf-v1:'+token)
        with service.db.transaction() as db:
            db.add(LoginSession(token_hash=key_hash(token), key_hash=user["key_hash"], csrf_hash=key_hash(csrf), expires_ms=service.clock() + 8 * 3600000))
        response = JSONResponse({"role": user["role"], "account_id": user["account_id"], "course_id": user["course"], "csrf": csrf, "mode": mode})
        cookie_name = "paper_student_session" if user["role"] == "student" else "paper_teacher_session"
        response.set_cookie(cookie_name, token, httponly=True, secure=mode != "sandbox" and not local_http, samesite="strict", max_age=8*3600, path="/")
        return response

    @app.get('/api/v3/session/csrf')
    def session_csrf(request: Request):
        principal(request)
        if request.state.channel!='web':
            raise Problem('WEB_SESSION_REQUIRED',401)
        if request.headers.get('origin',origin)!=origin:
            raise Problem('ORIGIN_REJECTED',403)
        role=request.headers.get('x-portal-role','student')
        token=request.cookies.get('paper_'+role+'_session')
        csrf=key_hash('paper-csrf-v1:'+token)
        with service.db.transaction() as db:
            session=db.get(LoginSession,key_hash(token))
            if not secrets.compare_digest(key_hash(csrf),session.csrf_hash):
                # Legacy random tokens cannot be recovered from their hashes.
                # Require one normal re-login; never weaken CSRF checks.
                raise Problem('SESSION_RELOGIN_REQUIRED',401)
        return {'csrf':csrf}

    @app.post("/api/v3/logout")
    def logout(request: Request):
        principal(request)
        cookie_name = "paper_" + request.headers.get("x-portal-role", "student") + "_session"
        with service.db.transaction() as db:
            session = db.get(LoginSession, key_hash(request.cookies.get(cookie_name, "")))
            if session:
                db.delete(session)
        response = JSONResponse({"logged_out": True})
        response.delete_cookie(cookie_name)
        return response

    @app.get("/api/v3/me")
    def me(request: Request):
        user = principal(request)
        return {"email": user["email"], "role": user["role"], "account_id": user["account_id"], "course_id": user["course"], "mode": mode}

    @app.get("/api/v3/accounts/{ident}/signal-contract")
    def contract(request: Request, ident: str):
        return service.contract(principal(request), ident)

    @app.post("/api/v3/signals")
    async def submit(request: Request):
        user = principal(request)
        result, status = service.submit(user, await request.body(), request.state.channel)
        return JSONResponse(result, status_code=status)

    @app.get("/api/v3/accounts/{ident}/summary")
    def summary(request: Request, ident: str):
        return service.summary(principal(request), ident)

    @app.get("/api/v3/accounts/{ident}/signals")
    def signals(request: Request, ident: str, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
        return service.signals(principal(request), ident, offset, limit)

    @app.get("/api/v3/accounts/{ident}/signals/{signal_id}")
    def detail(request: Request, ident: str, signal_id: str):
        return service.detail(principal(request), ident, signal_id)

    @app.get("/api/v3/accounts/{ident}/fills")
    def fills(request: Request, ident: str, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
        return service.fills(principal(request), ident, offset, limit)

    @app.get("/api/v3/accounts/{ident}/settlements")
    def settlements(request: Request, ident: str, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
        return service.settlements(principal(request),ident,offset,limit)

    @app.get("/api/v3/accounts/{ident}/equity")
    def equity(request: Request, ident: str, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
        user = principal(request)
        with service.db.transaction() as db:
            service.readable(db)
            service.authorize(db, user, ident)
            # Revision-aware API: preserve all report versions; UI chooses latest per cutoff.
            rows = [r for r in db.scalars(select(Record).where(Record.kind == "hourly_equity").order_by(Record.created_ms.desc(), Record.id)) if r.data["account_id"] == ident]
            return {"items": [{"id": r.id, "published_at": iso(r.created_ms), **r.data} for r in rows[offset:offset+limit]]}

    @app.get("/api/v3/evidence/{sha}")
    def evidence(request: Request, sha: str):
        return service.evidence_for(principal(request), sha)

    data_center = DataCenter(service)

    @app.get('/api/v3/data/public-rules')
    def public_rules(request: Request):
        user=principal(request)
        with service.db.transaction() as db:
            data_center.guard(db,user)
        if service.mode!='live':
            return {'architecture':'explicit_test_fixtures','exchange_credentials_required':False,'items':[]}
        return service.market.public_rules.status(service.clock())

    @app.get('/api/v3/data/summary')
    def data_summary(request: Request):
        return data_center.summary(principal(request))

    @app.get('/api/v3/data/klines')
    def data_klines(request: Request, instrument_id: str, kind: Literal['trade', 'mark'] = 'trade',
                    hours: int = Query(24, ge=1, le=168), end_ms: int | None = Query(None, ge=0)):
        return data_center.klines(principal(request), instrument_id, kind, hours, end_ms)

    @app.get('/api/v3/data/order-books')
    def data_books(request: Request, account_id: str | None = None, instrument_id: str | None = None,
                   status: Literal['completed', 'failed'] | None = None,
                   offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100)):
        return data_center.books(principal(request), account_id, instrument_id, status, offset, limit)

    @app.get('/api/v3/data/order-books/{sha}')
    def data_book(request: Request, sha: str):
        return data_center.book(principal(request), sha)

    @app.get("/api/v3/teacher/courses/{course}/accounts")
    def accounts(request: Request, course: str):
        return service.course_accounts(principal(request), course)

    @app.post("/api/v3/teacher/accounts/{ident}/intake")
    async def intake(request: Request, ident: str):
        body = strict_json(await request.body())
        if set(body) != {"enabled"} or type(body["enabled"]) is not bool:
            raise Problem("INVALID_INTAKE_REQUEST")
        service.set_intake(principal(request), ident, body["enabled"])
        return {"enabled": body["enabled"]}

    @app.post("/api/v3/admin/service")
    async def service_status(request: Request):
        body = strict_json(await request.body())
        if set(body) != {"status", "reason"}:
            raise Problem("INVALID_SERVICE_REQUEST")
        return service.set_status(principal(request), body["status"], body["reason"])

    @app.get("/student")
    @app.get("/teacher")
    def portal():
        return FileResponse(ROOT / "web" / "portal.html")

    @app.get("/web/{name}")
    def web_asset(name: str):
        if name not in ("portal.js", "portal.css", "theme.js", "data-center.js"):
            raise Problem("NOT_FOUND", 404)
        return FileResponse(ROOT / ("assets" if name == "theme.js" else "web") / name)

    return app
