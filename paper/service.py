from copy import deepcopy
import hashlib
import secrets
import time
from sqlalchemy import select
from sqlalchemy.orm import load_only
from .common import Problem, now_ms, iso, timestamp, dec, fmt, digest, decimal_context
from .storage import Account, Credential, Service, Snapshot, Signal, Job, Order, Ledger, Consumption, Record, PMCheckpoint, is_sqlite_busy
from .protocol import parse, validate_new, STRATEGY
from .domain import walk, trade, target_quantity, valuation, validate_book, funding_amount
from .pm import check_trade as pm_check_trade, debt_transition, interest_charge
from .market_recovery import MarketFetch, RECOVERABLE_MARKET_ERRORS, RETRY_SECONDS

EXECUTION_WINDOW_MS = 600_000
SINGLE_QUOTE_TTL_MS = 5_000
WORKER_LEASE_MS = 30_000
SAMPLE_INTERVAL_MS = 1_000
SAMPLE_RETRIES = 3


def key_hash(key):
    return hashlib.sha256(key.encode()).hexdigest()


def initial_state():
    return {"initial_cash": "10000", "cash": "10000", "positions": {}, "realized": "0", "fees": "0", "funding": "0"}


class _PendingOrders:
    """Price against successive proposed balances without publishing any fills."""

    def __init__(self, account, quote_deadline_ms):
        self.account_id = account.id
        self.version = account.version
        self.state = account.state
        self.quote_deadline_ms = quote_deadline_ms
        self.orders = []
        self.fills = []
        self.depth = []

    def commit(self, db, account, now):
        failure = None
        if now > self.quote_deadline_ms:
            failure = "quote_expired"
        elif account.version != self.version:
            failure = "account_changed_before_commit"

        aborted = failure is not None or any(order.status == "failed" for order in self.orders)
        for order in self.orders:
            order.committed_ms = now
            if aborted and order.status != "no_change":
                reason = failure or order.result["failure"] or "batch_aborted"
                order.status = "failed"
                order.result.update(failure=reason, quantity="0", average=None, slippage_bps=None, fee=None)
        db.add_all(self.orders)
        if aborted or not self.fills:
            return

        for fill in self.fills:
            fill.effective_ms = fill.recorded_ms = now
        account.state = self.state
        account.version += len(self.fills)
        db.add_all(self.depth)
        db.add_all(self.fills)


class TradingService:
    def __init__(self, database, evidence, market, mode="live", clock=now_ms):
        if mode == 'live' and getattr(market, 'synthetic', False):
            raise Problem('SYNTHETIC_SOURCE_FORBIDDEN', 503)
        self.db, self.evidence, self.market, self.mode, self.clock = database, evidence, market, mode, clock
        self.fetches = MarketFetch(database, evidence)
        from .pm_runtime import PMRuntime
        self.pm_runtime = PMRuntime(self)

    def running(self, db):
        state = self.db.lock(db)
        if not state or state.mode != self.mode or state.status != "running":
            raise Problem("EXCHANGE_UNAVAILABLE", 503)
        if self.mode == 'live':
            blockers = self.live_blockers(db)
            if blockers:
                raise Problem('LIVE_INPUTS_NOT_READY', 503, blockers=blockers)
        return state

    def live_blockers(self, db):
        return self._snapshot_blockers(self.latest(db))

    def _snapshot_blockers(self, snapshot):
        if not snapshot or snapshot.data.get('synthetic') is not False or not 0 <= self.clock()-snapshot.cutoff_ms <= 4500000:
            return ['RESEARCH_SNAPSHOT_MISSING_OR_STALE']
        if not any(i.get('fee_rule') and not i.get('zero_only') for i in snapshot.data['instruments'].values()):
            return ['NO_PRODUCT_WITH_VERIFIED_INPUTS']
        return []

    def _can_activate(self, db, state):
        if state.mode != self.mode:
            return False
        if state.status == 'not_ready':
            return not self.live_blockers(db)
        return (state.status == 'outage' and state.reason in RECOVERABLE_MARKET_ERRORS
                and not self.live_blockers(db) and not self._operator_outage(db, state))

    def activate_ready(self):
        """Reconcile startup and old upstream outages under the service lock."""
        if self.mode != 'live':
            return
        # The worker polls five times a second. Only reserve a writer for a
        # possible transition, then recheck every condition under the lock.
        with self.db.read() as db:
            if not self._can_activate(db, db.get(Service, 1)):
                return
        with self.db.transaction(operation='activate_ready') as db:
            state = self.db.lock(db)
            if not self._can_activate(db, state):
                return
            if state.status == 'not_ready':
                state.status, state.reason = 'running', 'verified_inputs_ready; see product-specific readiness'
                db.add(Record(id=secrets.token_hex(16), kind='service_audit', created_ms=self.clock(),
                              data={'actor':'startup', 'status':'running', 'reason':state.reason, 'epoch':state.epoch}))
            else:
                self._set_status(db, state, 'system/auto_resume', 'running', 'inputs_ready_after_' + state.reason)

    @staticmethod
    def _operator_outage(db, state):
        # Legacy rows may have no audit. Restarts increment the epoch without
        # replacing the outage, so use the latest matching status transition.
        audits = db.scalars(select(Record.data).where(Record.kind == 'service_audit'))
        last = max(audits, key=lambda row: row['epoch'], default=None)
        return (last is not None and last['status'] == 'outage' and last['reason'] == state.reason
                and last['actor'] != 'system')

    def readable(self, db):
        """Allow inspecting collected live inputs before trading is ready."""
        state = self.db.lock(db)
        if not state or state.mode != self.mode or state.status == 'outage':
            raise Problem('EXCHANGE_UNAVAILABLE', 503)
        return state

    def latest(self, db):
        return db.scalar(select(Snapshot).order_by(Snapshot.cutoff_ms.desc(), Snapshot.published_ms.desc()).limit(1))

    def readiness(self):
        try:
            with self.db.read() as db:
                state = db.get(Service, 1)
                snapshot = self.latest(db)
        except Exception as exc:
            if not is_sqlite_busy(exc):
                raise
            # A failed probe says nothing about the durable service state.
            return {"mode": self.mode, "status": "unknown", "ready": False,
                    "blockers": ["DATABASE_BUSY"], "server_time": iso(self.clock()),
                    "synthetic": self.mode == "sandbox"}

        blockers = []
        if self.mode == "live":
            blockers = self._snapshot_blockers(snapshot)
        elif not snapshot or self.clock() - snapshot.cutoff_ms > 4500000:
            blockers.append("RESEARCH_SNAPSHOT_MISSING_OR_STALE")
        if state.status != "running":
            blockers.append("SERVICE_" + state.status.upper())
        products = snapshot.data['instruments'].values() if snapshot else []
        check_pm = self.mode == 'live' and hasattr(self.market, 'pm_blockers')
        pm_blockers = self.market.pm_blockers() if check_pm else []
        return {"mode": self.mode, "status": state.status, "ready": not blockers,
                'enabled_markets': snapshot.data.get('enabled_markets', ['alpha','um']) if snapshot else list(getattr(self.market,'enabled_markets',[])),
                'tradable_products': sum(not i.get('zero_only', False) for i in products),
                'unavailable_products': sum(bool(i.get('zero_only')) for i in products),
                'pm_live_status': ('blocked' if pm_blockers else 'course_fixed_profile') if check_pm else 'sandbox',
                'pm_blockers': pm_blockers,
                "blockers": blockers, "service_epoch": state.epoch, "server_time": iso(self.clock()),
                "synthetic": self.mode == "sandbox"}

    def authenticate_key(self, key, email=None):
        if not isinstance(key, str) or len(key) > 200:
            raise Problem("INVALID_CREDENTIALS", 401)
        with self.db.read() as db:
            credential = db.get(Credential, key_hash(key))
            if not credential or not credential.active or email is not None and credential.email != email.strip().lower():
                raise Problem("INVALID_CREDENTIALS", 401)
            return {"key_hash": credential.key_hash, "email": credential.email, "role": credential.role,
                    "account_id": credential.account_id, "course": credential.course}

    def authorize(self, db, principal, ident, write=False):
        credential = db.get(Credential, principal["key_hash"])
        if not credential or not credential.active:
            raise Problem("INVALID_CREDENTIALS", 401)
        account = db.get(Account, ident)
        if not account or account.course != principal["course"] or (principal["role"] == "student" and principal["account_id"] != ident):
            raise Problem("ACCOUNT_NOT_FOUND", 404)
        if write and (principal["role"] != "student" or principal["account_id"] != ident):
            raise Problem("STUDENT_ONLY", 403)
        return account

    @staticmethod
    def _hourly_boundary(db, account_id, now):
        # The 60th newest receipt also handles accounts already over quota at rollout.
        return db.scalar(
            select(Signal.received_ms).where(
                Signal.account_id == account_id, Signal.received_ms > now - 3_600_000
            ).order_by(Signal.received_ms.desc()).offset(59).limit(1)
        )

    def contract(self, principal, ident):
        with self.db.read() as db:
            self.running(db)
            account = self.authorize(db, principal, ident)
            snapshot = self.latest(db)
            if not snapshot or self.clock() - snapshot.cutoff_ms > 4500000:
                raise Problem("RESEARCH_NOT_READY", 503)
            boundary = self._hourly_boundary(db, account.id, self.clock())
            next_allowed = account.accepted_ms + 10000
            if boundary is not None:
                next_allowed = max(next_allowed, boundary + 3_600_000)
            instruments = deepcopy(snapshot.data["instruments"])
            for held, position in account.state["positions"].items():
                if dec(position["quantity"]) and held not in instruments:
                    instruments[held] = {"id": held, "delisted": True, "zero_only": True}
            return {"account_id": ident, "schema_version": "3", "account_mode": "portfolio_margin",
                    'enabled_markets': snapshot.data.get('enabled_markets', ['alpha','um']),
                    'execution_scope': 'public_inputs_and_fixed_course_pm; per_product_readiness' if self.mode=='live' else 'sandbox',
                    'pm_blockers': self.market.pm_blockers() if self.mode=='live' and hasattr(self.market,'pm_blockers') else [],
                    "strategy_id": STRATEGY[0], "strategy_version": STRATEGY[1], "rule_version": STRATEGY[2],
                    "last_sequence": account.sequence, "next_allowed_at": iso(next_allowed),
                    "data_snapshot_id": snapshot.id, "data_cutoff_at": iso(snapshot.cutoff_ms),
                    "snapshot_published_at": iso(snapshot.published_ms), "universe_version": snapshot.universe_version,
                    "instruments": list(instruments.values()), "intake": bool(account.intake),
                    "initial_cash": "10000", "minimum_interval_seconds": 10, "execution_delay_ms": 0,
                    "max_validity_seconds": 3600, "max_research_age_seconds": 4500, "synthetic": self.mode == "sandbox"}

    def receipt(self, signal, duplicate=False):
        return {"id": signal.id, "signal_id": signal.signal_id, "account_id": signal.account_id,
                "sequence": signal.sequence, "status": signal.status, "duplicate": duplicate,
                "received_at": iso(signal.received_ms), "source_channel": signal.channel}

    def submit(self, principal, raw, channel="api"):
        with self.db.transaction(operation='submit') as db:
            service = self.running(db)
            body, sha = parse(raw)
            account = self.authorize(db, principal, body["account_id"], write=True)
            old = db.scalar(select(Signal).where(Signal.account_id == account.id, Signal.signal_id == body["signal_id"]))
            if old:
                if old.body_hash != sha:
                    raise Problem("IDEMPOTENCY_CONFLICT", 409)
                return self.receipt(old, True), 200
            if not account.intake:
                raise Problem("INTAKE_CLOSED", 403)
            risk_row=db.get(PMCheckpoint,'risk:'+account.id)
            active_risk=risk_row.data if risk_row else None
            if active_risk and active_risk.get('action')=='residual_debt':
                raise Problem('PM_RESIDUAL_DEBT_ACCOUNT',422)
            if active_risk and active_risk.get('action') and not active_risk.get('finished'):
                raise Problem('PM_RISK_ACTION_IN_PROGRESS',409)
            now = self.clock()
            allowed = account.accepted_ms + 10000 if account.accepted_ms else now
            code = "MIN_SIGNAL_INTERVAL"
            boundary = self._hourly_boundary(db, account.id, now)
            if boundary is not None and boundary + 3_600_000 > allowed:
                allowed = boundary + 3_600_000
                code = "SIGNAL_HOURLY_LIMIT"
            if allowed > now:
                raise Problem(code, 429, next_allowed_at=iso(allowed),
                              retry_after=(allowed - now + 999) // 1000)
            snapshot = db.get(Snapshot, body["data_snapshot_id"]) if body["data_snapshot_id"] else None
            validate_new(body, account, snapshot, self.latest(db), now)
            if self.mode=='live' and body['status']=='target':
                current = self.latest(db)
                missing = [i for i,p in account.state['positions'].items() if dec(p['quantity']) and
                           (i not in current.data['prices'] or current.data['instruments'].get(i,{}).get('zero_only'))]
                if missing:
                    raise Problem('HELD_PRODUCT_INPUTS_NOT_READY', 422, instrument_ids=missing)
            signal = Signal(id=secrets.token_hex(16), account_id=account.id, signal_id=body["signal_id"], sequence=body["sequence"],
                            body=body, raw=raw.decode("utf-8") if isinstance(raw, bytes) else raw, body_hash=sha, channel=channel,
                            received_ms=now, status="accepted" if body["status"] == "target" else "not_generated")
            db.add(signal)
            db.flush()
            account.sequence, account.accepted_ms = body["sequence"], now
            if body["status"] == "target":
                account.generation += 1
                for old_job in db.scalars(select(Job).where(Job.account_id == account.id, Job.status.in_(["pending", "running"]))):
                    old_job.status = "superseded"
                    db.get(Signal, old_job.id).status = "superseded"
                db.add(Job(id=signal.id, account_id=account.id, service_epoch=service.epoch,
                           execution_epoch=account.execution_epoch, generation=account.generation,
                           deadline_ms=min(timestamp(body["expires_at"]), now + EXECUTION_WINDOW_MS), status="pending", plan={}))
            return self.receipt(signal), 202 if body["status"] == "target" else 201

    def set_status(self, principal, status, reason):
        if principal["role"] != "admin":
            raise Problem("ADMIN_ONLY", 403)
        if status not in ("outage", "running") or not isinstance(reason, str) or not 1 <= len(reason) <= 500:
            raise Problem("INVALID_SERVICE_STATE")
        with self.db.transaction() as db:
            state = self.db.lock(db)
            if status == "running" and self.mode != "sandbox" and self.live_blockers(db):
                raise Problem('LIVE_INPUTS_NOT_READY', 503, blockers=self.live_blockers(db))
            # Allow maintenance or a fatal fault to take over a recoverable
            # outage before the worker has had a chance to resume it.
            takeover = (status == state.status == 'outage' and state.reason in RECOVERABLE_MARKET_ERRORS
                        and not self._operator_outage(db, state)
                        and (principal['email'] != 'system' or reason not in RECOVERABLE_MARKET_ERRORS))
            if state.status != status or takeover:
                self._set_status(db, state, principal['email'], status, reason)
            return {"status": state.status, "service_epoch": state.epoch}

    def _set_status(self, db, state, actor, status, reason):
        state.epoch += 1
        state.status, state.reason = status, reason
        for job in db.scalars(select(Job).where(Job.status.in_(["pending", "running"]))):
            job.status = "aborted"
            db.get(Signal, job.id).status = "aborted"
        db.add(Record(id=secrets.token_hex(16), kind="service_audit", created_ms=self.clock(),
                      data={"actor": actor, "status": status, "reason": reason, "epoch": state.epoch}))

    def trip(self, reason):
        return self.set_status({"role": "admin", "email": "system"}, "outage", reason)

    def restart_boundary(self):
        """Single API instance startup: invalidate all unfinished pre-restart plans."""
        with self.db.transaction() as db:
            state = self.db.lock(db)
            if state.mode != self.mode:
                raise RuntimeError("Database mode mismatch")
            state.epoch += 1
            if self.mode == "live" and state.status != 'outage':
                state.status, state.reason = "not_ready", "startup_reconciliation_required"
            for job in db.scalars(select(Job).where(Job.status.in_(["pending", "running"]))):
                job.status = "aborted"
                db.get(Signal, job.id).status = "aborted"
            db.add(Record(id=secrets.token_hex(16), kind="restart_audit", created_ms=self.clock(), data={"service_epoch": state.epoch, "mode": self.mode}))

    def set_intake(self, principal, ident, enabled):
        if principal["role"] not in ("teacher", "admin"):
            raise Problem("TEACHER_ONLY", 403)
        with self.db.transaction() as db:
            self.running(db)
            account = self.authorize(db, principal, ident)
            account.intake = int(enabled)
            db.add(Record(id=secrets.token_hex(16), kind="intake_audit", created_ms=self.clock(), data={"actor": principal["email"], "account_id": ident, "enabled": enabled}))

    def claim(self):
        if self.db.sqlite:
            with self.db.read() as db:
                work = db.scalar(select(Job.id).where(
                    (Job.status == 'pending') |
                    ((Job.status == 'running') & (Job.lease_ms <= self.clock()))
                ).limit(1))
                if work is None:
                    self.running(db)
                    return None
        with self.db.transaction(operation='worker.claim') as db:
            state = self.running(db)
            now = self.clock()
            # A crashed worker's sampled books must never be replaced on retry.
            for old in db.scalars(select(Job).where(Job.status == "running", Job.lease_ms <= now)):
                old.status = "abandoned"
                db.get(Signal, old.id).status = "incomplete"
            job = db.scalar(select(Job).where(Job.status == "pending").order_by(Job.deadline_ms, Job.id).limit(1))
            if not job:
                return None
            account = db.get(Account, job.account_id)
            if job.deadline_ms <= now or job.service_epoch != state.epoch or job.generation != account.generation or job.execution_epoch != account.execution_epoch:
                job.status = "expired"
                db.get(Signal, job.id).status = "expired"
                return None
            account.worker_fence += 1
            job.fence, job.status = account.worker_fence, "running"
            job.lease_ms = min(job.deadline_ms, now + WORKER_LEASE_MS)
            signal = db.get(Signal, job.id)
            snapshot = db.get(Snapshot, signal.body["data_snapshot_id"])
            job.plan = {"stage": "sampling", "start_version": account.version}
            return {"id": job.id, "fence": job.fence, "account": deepcopy(account.state),
                    "deadline_ms": job.deadline_ms,
                    "renew_at_ms": min(job.deadline_ms, now + WORKER_LEASE_MS // 2),
                    "body": deepcopy(signal.body), "instruments": deepcopy(snapshot.data["instruments"])}

    def _renew_lease(self, claimed, *, force=False):
        # Check ownership and expiry before extending a live worker's lease.
        now = self.clock()
        if not force and now < claimed["renew_at_ms"]:
            return
        with self.db.transaction(operation='worker.renew') as db:
            job, _ = self.check_job(db, claimed)
            job.lease_ms = min(job.deadline_ms, now + WORKER_LEASE_MS)
            claimed["renew_at_ms"] = min(job.deadline_ms, now + WORKER_LEASE_MS // 2)

    def check_job(self, db, claimed):
        service = self.running(db)
        job = db.get(Job, claimed["id"])
        account = db.get(Account, job.account_id)
        now = self.clock()
        if job.status != "running" or job.fence != claimed["fence"] or account.worker_fence != claimed["fence"] or job.service_epoch != service.epoch or job.execution_epoch != account.execution_epoch or job.generation != account.generation or job.lease_ms <= now or job.deadline_ms <= now:
            raise Problem("EXECUTION_FENCED", 409)
        return job, account

    @decimal_context
    def run_once(self):
        claimed = self.claim()
        if not claimed:
            return False
        try:
            self.execute(claimed)
        except Problem as error:
            if (error.status == 503 and error.code not in RECOVERABLE_MARKET_ERRORS
                    and error.code not in ('EXCHANGE_UNAVAILABLE', 'MARKET_FETCH_COOLDOWN')):
                self.trip(error.code)
            elif error.code == "EXECUTION_FENCED":
                with self.db.transaction() as db:
                    self.db.lock(db)
                    job = db.get(Job, claimed["id"])
                    if job.status == "running" and job.fence == claimed["fence"]:
                        job.status = "expired"
                        db.get(Signal, job.id).status = "incomplete"
            elif error.code != "EXCHANGE_UNAVAILABLE":
                with self.db.transaction() as db:
                    self.db.lock(db)
                    job = db.get(Job, claimed["id"])
                    if job.status == "running" and job.fence == claimed["fence"]:
                        job.status = "failed"
                        job.plan = {**job.plan, "failure": error.code.lower()}
                        db.get(Signal, job.id).status = "failed"
        except Exception as exc:
            # Leave a busy job fenced for expiry. Its quotes must never be replayed.
            if not is_sqlite_busy(exc):
                self.trip("EXECUTION_INTERNAL_ERROR")
            raise
        return True

    def _execution_pm_context(self, claimed, batch=False):
        bundle, marks = self._fetch_sample(
            claimed, 'execution.pm_context', lambda: self.market.pm_context(claimed['instruments'], self.evidence), batch)
        return {'bundle': bundle, 'marks': marks}

    def _fetch_sample(self, claimed, scope, operation, batch):
        # Count the outcome once. Single books and post-plan refreshes stay single-shot.
        if not batch:
            self._renew_lease(claimed)
            return self.fetches.fetch(scope, self.clock, operation)
        return self.fetches.fetch(scope, self.clock, lambda: self._batch_sample(claimed, operation))

    def _batch_sample(self, claimed, operation):
        # Pace 1000-level requests before book() starts its freshness timer.
        wait_ms = claimed.get("next_sample_ms", 0) - self.clock()
        for attempt in range(SAMPLE_RETRIES + 1):
            self._renew_lease(claimed)
            while wait_ms > 0:
                chunk = min(wait_ms, WORKER_LEASE_MS // 3)
                time.sleep(chunk / 1000)
                wait_ms -= chunk
                # A newer signal can supersede this one even in the final short wait.
                self._renew_lease(claimed, force=attempt > 0 and wait_ms == 0)
            if self.mode == 'live':
                claimed["next_sample_ms"] = self.clock() + SAMPLE_INTERVAL_MS
            try:
                return operation()
            except Problem as exc:
                # Retry only a missing or rejected sample, never a valid book.
                if attempt == SAMPLE_RETRIES:
                    raise
                if exc.code == 'BINANCE_RATE_LIMITED':
                    wait_ms = max(SAMPLE_INTERVAL_MS, exc.details.get('retry_after', RETRY_SECONDS) * 1000)
                elif exc.code in ('STALE_BOOK', 'CROSSED_BOOK') or (
                    exc.code == 'BINANCE_API_ERROR' and str(exc.details.get('upstream_code')) == '-1021'
                ):
                    wait_ms = SAMPLE_INTERVAL_MS * 2**attempt
                else:
                    raise
                if self.clock() + wait_ms >= claimed["deadline_ms"]:
                    raise

    @decimal_context
    def execute(self, claimed):
        instruments = claimed["instruments"]
        weights = {row["instrument_id"]: dec(row["weight"]) for row in claimed["body"]["targets"]}
        needed = sorted({i for i, w in weights.items() if w} | {i for i, p in claimed["account"]["positions"].items() if dec(p["quantity"])})
        books, prices, fees = {}, {}, {}
        # Resolve fees before acquiring the single execution book per product.
        for ident in needed:
            if ident not in instruments:
                raise Problem('DELISTED_EXECUTION_RULE_MISSING', 503)
            fees[ident] = self.market.fee(instruments[ident])
        batch = len(needed) > 1
        for ident in needed:
            try:
                books[ident] = self._fetch_sample(claimed, 'book.' + ident,
                                                  lambda: self.market.book(instruments[ident]), batch)
            except Problem as exc:
                if hasattr(exc, 'rejected_book'):
                    self.save_rejected_book(claimed, instruments[ident], exc.rejected_book, fees[ident], exc.code)
                raise
            validate_book(books[ident])
            prices[ident] = fmt((dec(books[ident]["best_bid"]) + dec(books[ident]["best_ask"])) / 2) if "best_bid" in books[ident] else fmt((dec(books[ident]["bids"][0][0]) + dec(books[ident]["asks"][0][0])) / 2)
        # Fetch short-lived PM marks after the batch, close to the risk checks.
        context = None
        if self.mode == 'live' and any(instruments[i]['market']=='um' for i in needed):
            context = self._execution_pm_context(claimed, batch)
        claimed['pm_context'] = context
        equity = dec(valuation(claimed["account"], instruments, prices)["equity"])
        if equity <= 0 and any(weights.values()):
            raise Problem("INVALID_EQUITY")
        targets = {i: target_quantity(equity, weights[i], dec(prices[i]), dec(instruments[i]["step"])) if weights.get(i) else dec("0") for i in needed}
        def sort_order(i):
            old = dec(claimed["account"]["positions"].get(i, {"quantity": "0"})["quantity"])
            reduce = old * targets[i] >= 0 and abs(targets[i]) < abs(old)
            return (0 if reduce else 1, i)
        ordered = sorted(needed, key=sort_order)
        with self.db.transaction(operation='worker.plan') as db:
            job, account = self.check_job(db, claimed)
            job.plan = {"stage": "planned", "equity": fmt(equity), "references": prices,
                        "targets": {i: fmt(q) for i, q in targets.items()}, "order": ordered,
                        "rules": instruments, 'pm_rules_hash': context['bundle']['evidence_hash'] if context else None,
                        "valuation_mode": "synthetic_midpoint_fixture" if self.mode=='sandbox' else 'single_real_execution_book_midpoint'}
            # Validated batch books share the existing signal/job deadline.
            # Lease renewals cannot move that deadline or replace a book.
            if batch:
                claimed["pending_orders"] = _PendingOrders(account, job.deadline_ms)
        for ident in ordered:
            self._renew_lease(claimed)
            # Refresh risk inputs ahead of the 15s mark limit, keeping each execution book.
            if context and self.clock() - context['bundle']['captured_ms'] >= 10_000:
                context = claimed['pm_context'] = self._execution_pm_context(claimed)
            self.execute_order(claimed, instruments[ident], books[ident], targets[ident], fees[ident])
        with self.db.transaction(operation='worker.finish') as db:
            job, account = self.check_job(db, claimed)
            if batch:
                claimed["pending_orders"].commit(db, account, self.clock())
                db.flush()
                # Roll back the whole batch if writing the rows used up the lease.
                self.check_job(db, claimed)
            failed = db.scalar(select(Order.id).where(Order.signal_pk == job.id, Order.status == "failed").limit(1))
            job.status = "done"
            db.get(Signal, job.id).status = "incomplete" if failed else "completed"

    def save_rejected_book(self, claimed, instrument, book, fee, reason):
        """Keep minimal original validation evidence; no quantities are priced or filled."""
        ident = instrument['id']
        oid = digest([claimed['id'], ident])
        evidence = {k:v for k,v in book.items() if k not in ('bids','asks')}
        evidence.update(parser='book-evidence-v1', order_id=oid, signal_pk=claimed['id'],
            quality=reason, stored_ms=self.clock(), fee_rule=fee,
            validation_quotes={'bid':book.get('bids',[])[:1], 'ask':book.get('asks',[])[:1]},
            trial={'levels':[], 'allocations':[], 'side':'unpriced', 'reference':None,
                   'depth_sufficient':False, 'requested_quantity':'0','observed_level_count':0})
        sha = self.evidence.put(evidence)
        with self.db.transaction() as db:
            job, account = self.check_job(db, claimed)
            if not db.get(Order,oid):
                db.add(Order(id=oid,signal_pk=job.id,account_id=account.id,instrument_id=ident,
                    evidence_hash=sha,status='failed',committed_ms=self.clock(),result={
                        'quantity':'0','failure':reason.lower(),'average':None,'fee':None,'risk_model':'input_rejected'}))

    @decimal_context
    def execute_order(self, claimed, instrument, book, target, fee):
        if "pending_orders" in claimed:
            self._prepare_order(claimed["pending_orders"], claimed, instrument, book, target, fee)
            return

        # Single-product targets and PM system actions still commit per book.
        oid = digest([claimed["id"], instrument["id"]])
        with self.db.read() as db:
            _, account = self.check_job(db, claimed)
            if db.get(Order, oid):
                return
            pending = _PendingOrders(account, book["received_ms"] + SINGLE_QUOTE_TTL_MS)
        self._prepare_order(pending, claimed, instrument, book, target, fee)
        with self.db.transaction(operation='worker.commit_order') as db:
            _, account = self.check_job(db, claimed)
            if not db.get(Order, oid):
                pending.commit(db, account, self.clock())

    def _prepare_order(self, pending, claimed, instrument, book, target, fee):
        ident = instrument["id"]
        oid = digest([claimed["id"], ident])
        before = pending.state
        q = dec(before["positions"].get(ident, {"quantity": "0"})["quantity"])
        unrounded_delta = target - q
        # Asset-denominated fees can leave dust. Report the residual explicitly.
        step = dec(instrument["step"])
        delta = (unrounded_delta / step).to_integral_value(rounding="ROUND_DOWN") * step
        if not delta:
            pending.orders.append(Order(id=oid, signal_pk=claimed["id"], account_id=pending.account_id,
                instrument_id=ident, evidence_hash=None, status="no_change",
                result={"target_quantity": fmt(target), "quantity": "0",
                        "reference": fmt((dec(book["asks"][0][0]) + dec(book["bids"][0][0])) / 2),
                        "source_update_id": book["source_update_id"], "dust_quantity": fmt(unrounded_delta)}))
            return
        side = "asks" if delta > 0 else "bids"
        cid = digest([pending.account_id, ident, book["endpoint"], book["source_update_id"], side])
        # Each instrument occurs once. Any competing fill also changes the
        # account version, which is checked under the writer lock at commit.
        with self.db.read() as db:
            consumed_row = db.get(Consumption, cid)
        consumed = consumed_row.data.copy() if consumed_row else {}
        trial = walk(book, delta, consumed)
        failure = None
        proposed, fill = None, None
        risk_report = None
        liquidation = claimed.get('system_action') == 'liquidation' and instrument['market'] == 'um'
        if self.clock() > pending.quote_deadline_ms:
            failure = "quote_expired"
        elif abs(delta) < dec(instrument["min_qty"]) or abs(delta) > dec(instrument["max_qty"]):
            failure = "invalid_lot"
        elif not trial["depth_sufficient"]:
            failure = "depth_insufficient"
        elif dec(trial["notional"]) < dec(instrument["min_notional"]) and not liquidation:
            failure = "min_notional"
        else:
            try:
                proposed, fill = trade(before, instrument, delta, dec(trial["average"]), fee)
                if liquidation:
                    rate = instrument.get('raw_rules',{}).get('liquidationFee')
                    if rate is None or not dec(str(rate)) >= 0 or dec(str(rate)) >= 1:
                        raise Problem('PM_LIQUIDATION_FEE_MISSING',503)
                    clearance = abs(delta)*dec(trial['average'])*dec(str(rate))
                    proposed['cash']=fmt(dec(proposed['cash'])-clearance)
                    proposed['liquidation_fees']=fmt(dec(proposed.get('liquidation_fees','0'))+clearance)
                    fill['liquidation_fee_usdt']=fmt(clearance)
                if claimed.get('pm_context') and not claimed.get('system_action'):
                    ctx = claimed['pm_context']
                    risk_report = pm_check_trade(before, proposed, claimed['instruments'], ctx['marks'], ctx['bundle'], self.clock(), ident)
            except Problem as error:
                if error.status == 503:
                    raise
                failure = error.code.lower()
        # Persist ONE trimmed book outside the account transaction, then reference it atomically.
        evidence = {"parser": "book-evidence-v1", "order_id": oid, "signal_pk": claimed["id"], "instrument_id": ident,
                    "endpoint": book["endpoint"], "limit": book["limit"], "source_update_id": book["source_update_id"],
                    "requested_ms": book["requested_ms"], "received_ms": book["received_ms"], "source_ms": book.get("source_ms"),
                    "stored_ms": self.clock(), "quality": "validated_sorted_positive_uncrossed", "trial": trial, "fee_rule": fee,
                    'pm_risk': risk_report, 'system_action':claimed.get('system_action'),
                    'policy':claimed.get('policy'),
                    'pm_rules_hash': claimed['pm_context']['bundle']['evidence_hash'] if claimed.get('pm_context') else None}
        sha = self.evidence.put(evidence)
        result = {"target_quantity": fmt(target), "requested_quantity": fmt(delta), "failure": failure,
                  "unrounded_difference": fmt(unrounded_delta), "rounding_residual": fmt(unrounded_delta-delta),
                  "quantity": "0" if failure else fmt(delta), "trial_reference": trial["reference"],
                  "average": None if failure else trial["average"], "slippage_bps": None if failure else trial["slippage_bps"],
                  "fee": None if failure else fill, 'pm_risk': risk_report,
                  'system_action':claimed.get('system_action'),
                  "risk_model": "sandbox_fixture_only_not_pm" if self.mode=='sandbox' else 'ordinary-pm-linear-v1' if claimed.get('pm_context') else 'cash_funded_alpha_no_credit'}
        pending.orders.append(Order(id=oid, signal_pk=claimed["id"], account_id=pending.account_id,
                                    instrument_id=ident, evidence_hash=sha,
                                    status="failed" if failure else "completed", result=result))
        if failure:
            return
        pending.state = proposed
        for row in trial["allocations"]:
            consumed[row["price"]] = fmt(dec(row["prior_consumed"]) + dec(row["trial_quantity"]))
        if consumed_row is None:
            consumed_row = Consumption(id=cid)
        consumed_row.data = consumed
        pending.depth.append(consumed_row)
        pending.fills.append(Ledger(id=oid, account_id=pending.account_id, event_key="fill:" + oid, kind="fill",
            data={"instrument_id": ident, "fill": fill, "evidence_hash": sha, "before": before, "after": proposed,
                  "allocations": trial["allocations"], "account_version": pending.version + len(pending.fills) + 1,
                  'debt_transition': debt_transition(before, proposed), 'risk_model': result['risk_model'],
                  'system_action':claimed.get('system_action')}))

    @decimal_context
    def summary_in(self, db, account):
        snapshot = self.latest(db)
        missing = [i for i,p in account.state['positions'].items() if dec(p['quantity']) and (not snapshot or i not in snapshot.data['prices'])]
        report = valuation(account.state, snapshot.data["instruments"], snapshot.data["prices"]) if snapshot and not missing else None
        risk_row=db.get(PMCheckpoint,'risk:'+account.id)
        pm_status=risk_row.data | {'checked_at':iso(risk_row.updated_ms)} if risk_row else None
        return {"account_id": account.id, "email": account.email, "course_id": account.course, "state": account.state,
                'pm_status':pm_status,
                "valuation": report, "valuation_at": iso(snapshot.cutoff_ms) if snapshot else None,
                "valuation_stale": bool(missing) or not snapshot or self.clock() - snapshot.cutoff_ms > 4500000,
                'missing_valuations': missing, 'negative_cash_debt': fmt(max(-dec(account.state['cash']), dec('0'))),
                "intake": bool(account.intake), "version": account.version, "last_sequence": account.sequence}

    def summary(self, principal, ident):
        with self.db.read() as db:
            self.readable(db)
            return self.summary_in(db, self.authorize(db, principal, ident))

    @decimal_context
    def course_accounts(self, principal, course):
        if principal["role"] not in ("teacher", "admin") or principal["course"] != course:
            raise Problem("COURSE_NOT_FOUND", 404)
        with self.db.read() as db:
            self.readable(db)
            accounts = [self.summary_in(db, a) for a in db.scalars(select(Account).where(Account.course == course).order_by(Account.id))]
            aggregates = {}
            for account in accounts:
                for ident, position in account["state"]["positions"].items():
                    quantity = dec(position["quantity"])
                    if not quantity:
                        continue
                    total = aggregates.setdefault(ident, {"long": dec("0"), "short": dec("0"), "count": 0})
                    total["long" if quantity > 0 else "short"] += abs(quantity)
                    total["count"] += 1
            return {"items": accounts, "count": len(accounts), "positions_aggregate": [
                {"instrument_id": ident, "long": fmt(v["long"]), "short": fmt(v["short"]), "net": fmt(v["long"]-v["short"]), "accounts": v["count"]}
                for ident, v in sorted(aggregates.items())]}

    def signals(self, principal, ident, offset=0, limit=50):
        with self.db.read() as db:
            self.readable(db)
            self.authorize(db, principal, ident)
            rows = db.scalars(select(Signal).where(Signal.account_id == ident).order_by(Signal.received_ms.desc(), Signal.id).offset(offset).limit(limit))
            return {"items": [self.receipt(row) for row in rows]}

    def detail(self, principal, ident, signal_id):
        with self.db.read() as db:
            self.readable(db)
            self.authorize(db, principal, ident)
            row = db.scalar(select(Signal).where(Signal.account_id == ident, Signal.signal_id == signal_id))
            if not row:
                raise Problem("SIGNAL_NOT_FOUND", 404)
            job = db.get(Job, row.id)
            orders = db.scalars(select(Order).where(Order.signal_pk == row.id).order_by(Order.committed_ms, Order.id))
            return {**self.receipt(row), "body": row.body, "raw_body": row.raw, "plan": job.plan if job else None,
                    "orders": [{"id": o.id, "instrument_id": o.instrument_id, "status": o.status, "result": o.result, "execution_snapshot_id": o.evidence_hash} for o in orders]}

    def fills(self, principal, ident, offset=0, limit=50):
        with self.db.read() as db:
            self.readable(db)
            self.authorize(db, principal, ident)
            rows = db.scalars(select(Ledger).where(Ledger.account_id == ident, Ledger.kind == "fill").order_by(Ledger.effective_ms.desc(), Ledger.id).offset(offset).limit(limit))
            return {"items": [{"id": r.id, "effective_at": iso(r.effective_ms), **r.data} for r in rows]}

    def settlements(self, principal, ident, offset=0, limit=50):
        with self.db.read() as db:
            self.readable(db)
            self.authorize(db,principal,ident)
            rows=db.scalars(select(Ledger).where(Ledger.account_id==ident,Ledger.kind!='fill')
                .order_by(Ledger.effective_ms.desc(),Ledger.recorded_ms.desc(),Ledger.id).offset(offset).limit(limit))
            return {'items':[{'id':r.id,'kind':r.kind,'effective_at':iso(r.effective_ms),
                             'recorded_at':iso(r.recorded_ms),**r.data} for r in rows]}

    def evidence_for(self, principal, sha):
        with self.db.read() as db:
            self.readable(db)
            order = db.scalar(select(Order).where(Order.evidence_hash == sha))
            if not order:
                raise Problem("EVIDENCE_NOT_FOUND", 404)
            self.authorize(db, principal, order.account_id)
        return self.evidence.get(sha)

    @decimal_context
    def state_before(self, db, account, cutoff):
        # Replay facts by effective time. Funding corrections do not overwrite later fill snapshots.
        state = initial_state()
        events = list(db.scalars(select(Ledger).where(Ledger.account_id == account.id, Ledger.effective_ms < cutoff)))
        events.sort(key=lambda e: (e.effective_ms, 0 if e.kind == "funding" else 1, e.data.get("account_version", e.data.get("revision", 0)), e.id))
        for event in events:
            if event.kind == "fill":
                before, after = event.data["before"], event.data["after"]
                state["cash"] = fmt(dec(state["cash"]) + dec(after["cash"]) - dec(before["cash"]))
                ident = event.data["instrument_id"]
                state["positions"][ident] = deepcopy(after["positions"][ident])
                for field in ("fees", "realized", "liquidation_fees"):
                    if field in after or field in state:
                        state[field] = fmt(dec(state.get(field,'0')) + dec(after.get(field,'0')) - dec(before.get(field,'0')))
            elif event.kind == "funding":
                amount = dec(event.data["amount"])
                state["cash"], state["funding"] = fmt(dec(state["cash"]) + amount), fmt(dec(state["funding"]) + amount)
            elif event.kind == 'interest':
                amount = dec(event.data['amount'])
                state['cash'] = fmt(dec(state['cash'])-amount)
                state['interest'] = fmt(dec(state.get('interest','0'))+amount)
        return state

    def state_at_interest(self, db, account, effective):
        state=self.state_before(db,account,effective)
        # Funding at exactly midnight settles before daily interest; fills stamped
        # midnight and earlier revisions of that day's interest are excluded.
        for row in db.scalars(select(Ledger).where(Ledger.account_id==account.id,
                              Ledger.kind=='funding',Ledger.effective_ms==effective)):
            state['cash']=fmt(dec(state['cash'])+dec(row.data['amount']))
        return state

    @decimal_context
    def apply_interest(self, event):
        """UTC daily negative-balance charge; same source/day retries cannot charge twice."""
        effective = event['effective_ms']
        if effective % 86400000 or effective > self.clock() or event['vip_level'] != 0 or not event.get('source'):
            raise Problem('INVALID_PM_INTEREST_EVENT')
        sha = self.evidence.put({'kind':'pm_daily_interest_rule', 'event':event})
        with self.db.transaction(operation='apply_interest') as db:
            self.running(db)
            source_id = 'interest-source:'+str(effective)
            prior = db.get(Record, source_id)
            if prior and prior.data['evidence_hash'] != sha:
                raise Problem('INTEREST_SOURCE_CONFLICT', 409)
            if not prior:
                db.add(Record(id=source_id, kind='interest_source', created_ms=self.clock(), data={'evidence_hash':sha}))
            for account in db.scalars(select(Account).where(Account.created_ms < effective)):
                base_key = 'interest:USDT:'+str(effective)
                historical = self.state_at_interest(db, account, effective)
                correct = interest_charge(historical['cash'], event['rate'], event['free_threshold'])
                prior_charges=list(db.scalars(select(Ledger).where(Ledger.account_id==account.id,
                    Ledger.kind=='interest',Ledger.effective_ms==effective)))
                paid=sum((dec(row.data['amount']) for row in prior_charges),dec('0'))
                amount=correct-paid
                if not amount:
                    continue
                key=base_key+':'+str(len(prior_charges)+1)
                before = deepcopy(account.state)
                state = deepcopy(before)
                state['cash'] = fmt(dec(state['cash'])-amount)
                state['interest'] = fmt(dec(state.get('interest','0'))+amount)
                account.state, account.version = state, account.version+1
                db.add(Ledger(id=secrets.token_hex(16), account_id=account.id, event_key=key, kind='interest',
                    effective_ms=effective, recorded_ms=self.clock(), data={'amount':fmt(amount),
                    'base_event':base_key,'correct_total':fmt(correct),'revision':len(prior_charges)+1,
                    'cash_at_midnight':historical['cash'], 'evidence_hash':sha, 'account_version':account.version,
                    'debt_transition':debt_transition(before, state)}))

    def _funding_applied(self, db, source_key, event_id):
        self.running(db)
        # Source and all adjustments commit together. The seven-day replay
        # can recognize an immutable, committed revision without a writer.
        prior = db.get(Record, source_key)
        if prior and digest(prior.data) != event_id:
            raise Problem("FUNDING_REVISION_CONFLICT", 409)
        return prior is not None

    def _funding_changes(self, db, accounts, event, event_id, key):
        prior = {}
        for ident, data in db.execute(select(Ledger.account_id, Ledger.data).where(
                Ledger.kind == "funding", Ledger.effective_ms == event["effective_ms"])):
            if data["base_event"] == key:
                prior.setdefault(ident, []).append(data)

        changes = {}
        for account in accounts:
            related = prior.get(account.id, [])
            if related and max(row["revision"] for row in related) >= event["revision"]:
                if any(row["revision"] == event["revision"] and row["source_event"] != event_id for row in related):
                    raise Problem("FUNDING_REVISION_CONFLICT", 409)
                continue
            history = self.state_before(db, account, event["effective_ms"])
            quantity = dec(history["positions"].get(event["instrument_id"], {"quantity": "0"})["quantity"])
            if not quantity and not related:
                continue
            correct = funding_amount(quantity, dec(event["mark_price"]), dec(event["rate"]))
            adjustment = correct - sum((dec(row["amount"]) for row in related), dec("0"))
            state = deepcopy(account.state)
            state["cash"] = fmt(dec(state["cash"]) + adjustment)
            state["funding"] = fmt(dec(state["funding"]) + adjustment)
            changes[account.id] = state, {
                "base_event": key, "source_event": event_id, "revision": event["revision"],
                "quantity_before": fmt(quantity), "amount": fmt(adjustment),
                "debt_transition": debt_transition(account.state, state)}
        return changes

    @decimal_context
    def apply_funding(self, event):
        required = {"instrument_id", "effective_ms", "rate", "mark_price", "revision", "source"}
        if set(event) != required or type(event["revision"]) is not int or event["revision"] < 1 or event["effective_ms"] > self.clock() or dec(event["mark_price"]) <= 0:
            raise Problem("INVALID_FUNDING_EVENT")
        event_id = digest(event)
        source_key = "funding-source:" + digest([event["instrument_id"], event["effective_ms"], event["revision"]])
        key = f"funding:{event['instrument_id']}:{event['effective_ms']}"
        eligible = select(Account).where(Account.created_ms < event["effective_ms"])
        for _ in range(3):
            if self.db.sqlite:
                with self.db.read() as db:
                    if self._funding_applied(db, source_key, event_id):
                        return
                    accounts = list(db.scalars(eligible))
                    versions = {a.id: a.version for a in accounts}
                    changes = self._funding_changes(db, accounts, event, event_id, key)

            with self.db.transaction(operation='apply_funding') as db:
                if self._funding_applied(db, source_key, event_id):
                    return
                if self.db.sqlite:
                    accounts = list(db.scalars(eligible.options(load_only(Account.id, Account.version))))
                    # Every ledger append advances the account version. On a
                    # race release the writer before replaying the new history.
                    if versions != {a.id: a.version for a in accounts}:
                        continue
                else:
                    accounts = list(db.scalars(eligible))
                    changes = self._funding_changes(db, accounts, event, event_id, key)
                db.add(Record(id=source_key, kind="funding_source", created_ms=self.clock(), data=event))
                for account in accounts:
                    if account.id not in changes:
                        continue
                    account.state, data = changes[account.id]
                    account.version += 1
                    db.add(Ledger(id=secrets.token_hex(16), account_id=account.id,
                                  event_key=key + ":" + str(event["revision"]), kind="funding",
                                  effective_ms=event["effective_ms"], recorded_ms=self.clock(), data=data))
                return
        # Leave the source and settlement cursor untouched for the next worker tick.
        raise Problem("DATABASE_BUSY", 503)

    def _equity_reports(self, db, snapshot_id):
        snapshot = db.get(Snapshot, snapshot_id)
        if not snapshot:
            raise Problem("SNAPSHOT_NOT_FOUND", 404)
        versions, reports = {}, {}
        for account in db.scalars(select(Account).where(Account.created_ms < snapshot.cutoff_ms)):
            versions[account.id] = account.version
            state = self.state_before(db, account, snapshot.cutoff_ms)
            ledger_ids = list(db.scalars(select(Ledger.id).where(
                Ledger.account_id == account.id, Ledger.effective_ms < snapshot.cutoff_ms).order_by(Ledger.id)))
            report = {"account_id": account.id, "cutoff_ms": snapshot.cutoff_ms, "snapshot_id": snapshot.id,
                      "ledger_hash": digest(ledger_ids), "algorithm": "equity-v1", "state": state,
                      **valuation(state, snapshot.data["instruments"], snapshot.data["prices"])}
            rid = "equity:" + digest(report)
            reports[rid] = report
        return snapshot.cutoff_ms, versions, reports

    @staticmethod
    def _exclude_published_equity(db, reports):
        for rid in db.scalars(select(Record.id).where(Record.id.in_(list(reports)))):
            del reports[rid]

    def publish_equity(self, snapshot_id):
        # PM settlement revisits historical snapshots even without corrections.
        # Keep replay and unchanged reports off SQLite's only writer.
        versions = None
        if self.db.sqlite:
            with self.db.read() as db:
                self.running(db)
                cutoff, versions, reports = self._equity_reports(db, snapshot_id)
                self._exclude_published_equity(db, reports)
            if not reports:
                return
        with self.db.transaction(operation='publish_equity') as db:
            self.running(db)
            # Every ledger append advances its account version atomically.
            # Recompute under the lock on a race or on the original PostgreSQL path.
            if versions is None or versions != dict(db.execute(select(Account.id, Account.version).where(
                    Account.created_ms < cutoff)).all()):
                _, _, reports = self._equity_reports(db, snapshot_id)
            self._exclude_published_equity(db, reports)
            for rid, report in reports.items():
                db.add(Record(id=rid, kind="hourly_equity", created_ms=self.clock(), data=report))
