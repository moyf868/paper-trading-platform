"""Durable real-market collection with scoped, immutable research snapshots."""
from contextlib import contextmanager
from dataclasses import dataclass
from functools import wraps
from itertools import batched
import logging
import secrets
import threading
import time
from sqlalchemy import select, func, update
from sqlalchemy.orm import load_only
from .common import Problem, now_ms, digest
from .market_recovery import MarketFetch, RETRY_SECONDS
from .storage import MarketUniverse, HourInput, CollectionRun, Snapshot, Record, Service, is_sqlite_busy
from .alpha_fees import attach_identities

HOUR = 3600000
HEARTBEAT_SECONDS = 20
# A standalone worker cannot join the in-process queue. Allow its writes
# to drain, keeping the SQLite waits plus backoff below one heartbeat.
WRITE_BACKOFF = (.05, .15, .45, .5, .5, .5)
WRITE_TIMEOUT_MS = 1000
LOG = logging.getLogger(__name__)


class ClaimBusy(Problem):
    """No lease was acquired and no market request was attempted."""


@dataclass
class Repair:
    prior: dict
    manifest: dict
    api_retry_at: int | None = None


@dataclass
class Outcome:
    report: dict
    failure: tuple | None = None
    retry_seconds: float | None = None


def collection_write(operation):
    """Retry only a short, DB-only unit, including its commit, in a fresh session."""
    @wraps(operation)
    def write(self, *args, opportunistic=False, **kwargs):
        backoff = () if opportunistic else WRITE_BACKOFF
        timeout = 0 if opportunistic else WRITE_TIMEOUT_MS
        for attempt in range(len(backoff) + 1):
            try:
                # Mandatory writes queue with the embedded funding worker.
                # An optional repair must still yield immediately on contention.
                with self.db.transaction(busy_timeout_ms=timeout, operation=operation.__name__,
                                         serialize_with_funding=not opportunistic) as db:
                    return operation(self, db, *args, **kwargs)
            except Exception as exc:
                if not self.db.sqlite or not is_sqlite_busy(exc):
                    raise
                if attempt == len(backoff):
                    if operation.__name__ != '_claim':
                        LOG.warning('Collector SQLite busy (operation=%s, attempts=%d, writer=%s)',
                                    operation.__name__, attempt + 1, self.db.sqlite_writer())
                    raise
                if self.stop and self.stop.is_set():
                    raise Problem('COLLECTION_STOPPED', 503) from exc
                time.sleep(backoff[attempt])
    return write


def collection_failure(report):
    """One outcome per round, even when a partial snapshot was publishable."""
    symbol_error = None
    for market, result in reversed(report.get('markets', {}).items()):
        code = result.get('error') or result.get('observation_error')
        if code:
            return code, {'market': market}
        for error in reversed(result.get('errors', [])):
            summary = {'market': market, 'instrument_id': error['instrument_id']}
            if 'cutoff_ms' in error:
                summary['missing_cutoff_ms'] = error['cutoff_ms']
            if error['code'] != 'BINANCE_API_ERROR':
                return error['code'], summary
            # A single rejection must not mask an upstream or metadata outage.
            symbol_error = symbol_error or (error['code'], summary)
    if report.get('public_rules_refresh_error'):
        return report['public_rules_refresh_error'], {'market': 'um'}
    if symbol_error:
        return symbol_error
    if not report['published']:
        return 'COLLECTION_INCOMPLETE', {}
    return None


def usable_publication(manifest):
    return any(p.get('fee_rule') and not p.get('zero_only') and
               ident in manifest['prices'] and ident in manifest['datasets']
               for ident, p in manifest['instruments'].items())


def symbol_api_errors(report):
    """Return instrument IDs only when every error is a symbol API rejection."""
    if report.get('public_rules_refresh_error'):
        return set()
    failed = set()
    for market in report['markets'].values():
        if market.get('error') or market.get('observation_error'):
            return set()
        for error in market.get('errors', []):
            if error['code'] != 'BINANCE_API_ERROR':
                return set()
            failed.add(error['instrument_id'])
    return failed


def isolated_api_errors(report, manifest):
    """Never suppress an unusable publication or a different missing input."""
    failed = symbol_api_errors(report)
    if not failed or not usable_publication(manifest):
        return set()
    covered = manifest['datasets'].keys() & manifest['prices'].keys()
    return failed if manifest['instruments'].keys() <= covered | failed else set()


def missing_ranges(start, cutoff, stored):
    """Request contiguous gaps only, in Binance's bounded range sizes."""
    while start < cutoff:
        if start + HOUR in stored:
            start += HOUR
            continue
        end = start + HOUR
        limit = min(cutoff, start + 499 * HOUR)
        while end < limit and end + HOUR not in stored:
            end += HOUR
        yield start, end
        start = end


class LiveCollector:
    def __init__(self, database, evidence, source, clock=now_ms, stop=None, *, on_fatal=None):
        self.db, self.evidence, self.source, self.clock, self.stop = database, evidence, source, clock, stop
        self.on_fatal = on_fatal
        self._unfinished = None
        self._busy_cutoff = None
        self.fetches = MarketFetch(database, evidence)

    @staticmethod
    def _publication_version(db, cutoff):
        # Snapshots are append-only. A repair can resolve a historical gap
        # without changing the snapshot ID, so count terminal runs as well.
        ids = tuple(db.scalars(select(Snapshot.id).where(Snapshot.cutoff_ms == cutoff)
                               .order_by(Snapshot.published_ms.desc(), Snapshot.id.desc())))
        runs = db.scalar(select(func.count(CollectionRun.id)).where(
            CollectionRun.cutoff_ms == cutoff, CollectionRun.status.in_(('complete', 'incomplete'))
        )) if ids else 0
        return ids, runs

    @staticmethod
    def _publication(db, cutoff, markets, version):
        """Return a reusable report or a repair plan for an actual publication."""
        ids, _ = version
        if not ids:
            return None, None
        scope = set(markets)
        completed, partial = {}, {}
        recent = []
        reports = db.execute(select(CollectionRun.status, CollectionRun.updated_ms, CollectionRun.data).where(
            CollectionRun.cutoff_ms == cutoff, CollectionRun.status.in_(('complete', 'incomplete'))
        ).order_by(CollectionRun.updated_ms.desc(), CollectionRun.started_ms.desc(), CollectionRun.id.desc()))
        for status, updated, report in reports:
            if (not report.get('published') or report.get('synthetic') or
                    set(report.get('markets', {})) != scope):
                continue
            sid = report.get('snapshot_id')
            if status == 'complete':
                completed.setdefault(sid, report)
            else:
                partial.setdefault(sid, (updated, report))
                if len(recent) < 2 and sid in ids:
                    recent.append(report)

        # publish_stored() and older publishers can leave no matching run.
        # A later failed restart must not hide a completed hour.
        for sid in sorted(ids, key=lambda key: key not in completed):
            manifest = db.get(Snapshot, sid).data
            products = manifest.get('instruments', {})
            if (manifest.get('synthetic') is not False or not products or
                    {p.get('market') for p in products.values()} != scope or
                    set(manifest.get('enabled_markets', markets)) != scope or
                    set(manifest.get('market_universes', markets)) != scope):
                continue
            covered = manifest.get('datasets', {}).keys() & manifest.get('prices', {}).keys()
            updated, prior = partial.get(sid, (None, None))
            prior = completed.get(sid, prior)
            if not prior:
                prior = {'published': True, 'synthetic': False, 'snapshot_id': sid,
                         'cutoff_ms': cutoff, 'markets': {}}
                for market in markets:
                    group = {i for i, p in products.items() if p['market'] == market}
                    latest = len(group & covered)
                    prior['markets'][market] = {
                        'expected': len(group), 'processed': latest, 'latest_hours': latest,
                        'stored_hours': 0, 'errors': [],
                        'status': 'complete' if latest == len(group) else 'incomplete'}
            # An incomplete run can have all the latest prices but still owe a
            # historical gap, an observation or a public rules refresh.
            if products.keys() <= covered and (sid in completed or not collection_failure(prior)):
                return prior, None
            if manifest.get('market_universes') and 'datasets' in manifest and 'prices' in manifest:
                repair = Repair(prior, manifest)
                failed = isolated_api_errors(prior, manifest)
                if failed and updated is not None:
                    # A partly successful repair can change the snapshot ID.
                    # Match repeated rejections by hour, market scope and symbol.
                    if (len(recent) == 2 and recent[0]['snapshot_id'] == sid
                            and failed <= symbol_api_errors(recent[1])):
                        return prior, None
                    repair.api_retry_at = updated + RETRY_SECONDS * 1000
                return None, repair
        return None, None

    def publish_stored(self):
        """Recover a contract from fresh durable inputs without extending their timestamps."""
        if not getattr(self.source, 'scoped_snapshots', False):
            return None
        try:
            return self._recover_snapshot()
        except Exception as exc:
            if not (is_sqlite_busy(exc) or isinstance(exc, Problem) and exc.code == 'DATABASE_BUSY'):
                raise
            # live-local runs this optional step before starting the worker
            # and the normal collector loop. Let the loop try again.
            LOG.warning('SQLite busy during startup snapshot recovery, deferring to collector')
            return None

    def _recover_snapshot(self):
        cutoff = self.clock() // HOUR * HOUR
        markets = self.source.enabled_markets
        products, refs = {}, {}
        with self.db.read() as db:
            version = self._publication_version(db, cutoff)
            reusable, repair = self._publication(db, cutoff, markets, version)
            if reusable or repair:
                return (reusable or repair.prior)['snapshot_id']
            for market in markets:
                universe = db.scalar(select(MarketUniverse).where(MarketUniverse.market == market)
                                     .order_by(MarketUniverse.fetched_ms.desc()).limit(1))
                if not universe or not 0 <= self.clock() - universe.fetched_ms <= HOUR:
                    return None
                products.update(universe.data['instruments'])
                refs[market] = universe.id
            observation = db.scalar(select(Record).where(Record.kind == 'alpha_observation')
                                    .order_by(Record.created_ms.desc()).limit(1))
        if observation and 0 <= self.clock() - observation.created_ms <= HOUR:
            sha = observation.data['evidence_hash']
            attach_identities({i: p for i, p in products.items() if p['market'] == 'alpha'},
                              self.evidence.get(sha)['data'], sha)
        snapshot = self._prepare_snapshot(cutoff, products, refs)
        if not any(not p['zero_only'] for p in products.values()):
            return None
        return self._publish_stored(snapshot, markets, version)

    @collection_write
    def _publish_stored(self, db, snapshot, markets, version):
        self.db.lock(db)
        current = self._publication_version(db, snapshot.cutoff_ms)
        if current != version:
            reusable, repair = self._publication(db, snapshot.cutoff_ms, markets, current)
            if reusable or repair:
                return (reusable or repair.prior)['snapshot_id']
        if any(not run.lease_expired(self.clock()) for run in
               db.scalars(select(CollectionRun).where(CollectionRun.status == 'collecting'))):
            return None
        self._publish(db, snapshot)
        return snapshot.id

    def _prepare_snapshot(self, cutoff, products, refs):
        # Rule validation, fee resolution and hashing can be expensive on the
        # full universe. None of them require the SQLite writer or service lock.
        with self.db.read() as db:
            rows = db.execute(select(HourInput.instrument_id, HourInput.valuation_close, HourInput.evidence_hash)
                              .where(HourInput.cutoff_ms == cutoff))
            inputs = {row.instrument_id: row for row in rows if row.instrument_id in products}
        prices = {ident: row.valuation_close for ident, row in inputs.items()}
        datasets = {ident: row.evidence_hash for ident, row in inputs.items()}
        if getattr(self.source, 'scoped_snapshots', False):
            pm_reasons = self.source.pm_blockers() if hasattr(self.source, 'pm_blockers') else ['UM_SERVER_VALIDATION_PENDING']
            for ident, product in products.items():
                reasons = [] if ident in prices else ['MISSING_CLOSED_HOUR']
                product.pop('fee_rule', None)
                if product['market'] == 'alpha':
                    try:
                        product['fee_rule'] = self.source.alpha_fees.resolve(product, self.clock())
                    except Problem as exc:
                        reasons.append(exc.code)
                else:
                    reasons.extend(pm_reasons)
                    if hasattr(self.source, 'public_rules'):
                        rules = self.source.public_rules
                        reasons.extend(rules.product_blockers(product))
                        if rules.course:
                            product['pm_profile_version'] = rules.course['version']
                        try:
                            product['fee_rule'] = self.source.um_fee(product)
                        except Problem as exc:
                            reasons.append(exc.code)
                product.update(zero_only=bool(reasons), unavailable_reasons=reasons)
        elif len(datasets) != len(products):
            return None
        uid = 'universe-' + digest(products)
        sid = 'hour-' + digest([cutoff, uid, datasets])
        return Snapshot(id=sid, universe_version=uid, cutoff_ms=cutoff, data={
            'instruments': products, 'prices': prices, 'datasets': datasets,
            'market_universes': refs, 'enabled_markets': list(refs), 'synthetic': False})

    def _publish(self, db, snapshot):
        if not db.scalar(select(Snapshot.id).where(Snapshot.id == snapshot.id)):
            snapshot.published_ms = self.clock()
            db.add(snapshot)

    def check_lease(self, db, rid, **changes):
        # Lock just this run. A fenced owner can neither renew nor write inputs.
        result = db.execute(update(CollectionRun).where(
            CollectionRun.id == rid, CollectionRun.status == 'collecting'
        ).values(updated_ms=self.clock(), **changes))
        if result.rowcount != 1:
            raise Problem('COLLECTOR_FENCED', 503)

    @collection_write
    def progress(self, db, rid, data=None, status='collecting'):
        if data is None:
            self.check_lease(db, rid)
        else:
            self.check_lease(db, rid, data=data, status=status)

    @contextmanager
    def _keep_alive(self, rid):
        # Network calls, evidence fsync and rule validation can each outlast
        # a batch. The heartbeat owns a separate session and never writes data.
        done = threading.Event()

        def heartbeat():
            while not done.wait(HEARTBEAT_SECONDS):
                if self.stop and self.stop.is_set():
                    return
                try:
                    self.progress(rid)
                except Problem as exc:
                    if exc.code == 'COLLECTOR_FENCED':
                        return
                    LOG.warning('Collector heartbeat failed (run=%s, code=%s)', rid, exc.code)
                except Exception as exc:
                    LOG.warning('Collector heartbeat failed (run=%s, type=%s)', rid, type(exc).__name__)

        thread = threading.Thread(target=heartbeat, name='collector-heartbeat', daemon=True)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join()

    def collect(self, cutoff=None, history_hours=24):
        """One pass. Defer retries until after other products and lease release."""
        return self._attempt(cutoff, history_hours).report

    def _check_active_lease(self, db):
        # Avoid reserving the writer just to reject a concurrent collector.
        # The authoritative lease check still runs under the claim lock.
        active = select(CollectionRun).where(CollectionRun.status == 'collecting').options(
            load_only(CollectionRun.id, CollectionRun.started_ms, CollectionRun.updated_ms))
        for old in db.scalars(active):
            if self._unfinished and old.id == self._unfinished[0]:
                continue
            if not old.lease_expired(self.clock()):
                raise Problem('COLLECTOR_ALREADY_RUNNING', 503)

    def _try_claim(self, cutoff, version, repair):
        # A usable publication can wait for a gap in writer activity. Only
        # mandatory collection gets the full bounded timeout and retry budget.
        opportunistic = self.db.sqlite and repair is not None and usable_publication(repair.manifest)
        try:
            if opportunistic:
                return self._claim(cutoff, version, opportunistic=True)
            return self._claim(cutoff, version)
        except Exception as exc:
            if not (is_sqlite_busy(exc) or isinstance(exc, Problem) and exc.code == 'DATABASE_BUSY'):
                raise
            if self._busy_cutoff != cutoff:
                self._busy_cutoff = cutoff
                LOG.warning('Collector SQLite busy (operation=_claim, attempts=%d, cutoff_ms=%d, writer=%s)',
                            1 if opportunistic else len(WRITE_BACKOFF) + 1, cutoff, self.db.sqlite_writer())
            raise ClaimBusy('DATABASE_BUSY', 503) from exc

    def _attempt(self, cutoff, history_hours):
        rid = None
        try:
            cutoff = cutoff or self.clock() // HOUR * HOUR
            if cutoff % HOUR or cutoff > self.clock() or not 1 <= history_hours <= 499:
                raise Problem('INVALID_HOUR_RANGE')
            markets = getattr(self.source, 'enabled_markets', ('alpha', 'um'))
            while True:
                with self.db.read() as db:
                    if db.get(Service, 1).mode != 'live':
                        raise Problem('REAL_COLLECTION_REQUIRES_LIVE_DATABASE', 503)
                    version = self._publication_version(db, cutoff)
                    reusable, repair = self._publication(db, cutoff, markets, version)
                    if reusable:
                        return Outcome(reusable)
                    if repair and repair.api_retry_at is not None:
                        remaining = (repair.api_retry_at - self.clock()) / 1000
                        if remaining > 0:
                            return Outcome(repair.prior, retry_seconds=remaining)
                    self._check_active_lease(db)
                try:
                    claimed = self._try_claim(cutoff, version, repair)
                except ClaimBusy:
                    if repair and repair.api_retry_at is not None:
                        return Outcome(repair.prior)
                    raise
                if claimed is not None:
                    rid, report = claimed
                    break
                # Another publication won the race. Plan again outside the writer.
            self._unfinished = None
            with self._keep_alive(rid):
                return self._collect(rid, report, markets, history_hours, repair)
        except Exception as exc:
            code = exc.code if isinstance(exc, Problem) else 'COLLECTION_INTERNAL_ERROR'
            if is_sqlite_busy(exc):
                code = 'DATABASE_BUSY'
            if rid:
                try:
                    self._fail_run(rid, code)
                except Exception:
                    # The same writer may still be busy. On the next round
                    # retire only our own abandoned lease, under the claim lock.
                    self._unfinished = rid, code
                    LOG.warning('Could not finalize collector failure (run=%s, code=%s)', rid, code)
            if code == 'DATABASE_BUSY' and not isinstance(exc, ClaimBusy):
                raise Problem(code, 503) from exc
            if code == 'COLLECTION_INTERNAL_ERROR':
                LOG.warning('Collection failed (run=%s, type=%s)', rid, type(exc).__name__)
            if code == 'EVIDENCE_CORRUPT' and self.on_fatal:
                self.on_fatal(code)
            raise

    @collection_write
    def _claim(self, db, cutoff, version):
        if self.db.lock(db).mode != 'live':
            raise Problem('REAL_COLLECTION_REQUIRES_LIVE_DATABASE', 503)
        if self._publication_version(db, cutoff) != version:
            return None
        for old in db.scalars(select(CollectionRun).where(CollectionRun.status == 'collecting').with_for_update()):
            now = self.clock()
            if self._unfinished and old.id == self._unfinished[0]:
                old.status, old.updated_ms = 'failed', now
                old.data = {**old.data, 'error': self._unfinished[1]}
                continue
            if not old.lease_expired(now):
                raise Problem('COLLECTOR_ALREADY_RUNNING', 503)
            old.data = {**old.data, 'last_heartbeat_ms': old.updated_ms}
            old.status, old.updated_ms = 'interrupted', now
        rid, now = secrets.token_hex(16), self.clock()
        report = {'cutoff_ms': cutoff, 'synthetic': False, 'markets': {}, 'published': False}
        db.add(CollectionRun(id=rid, cutoff_ms=cutoff, started_ms=now, updated_ms=now,
                             status='collecting', data=report))
        return rid, report

    def _collect(self, rid, report, markets, history_hours, repair):
        cutoff = report['cutoff_ms']
        instruments, universe_refs = {}, {}
        if repair:
            prior, manifest = repair.prior, repair.manifest
            instruments = manifest['instruments']
            universe_refs = manifest['market_universes']
            if 'public_brackets_version' in prior:
                report['public_brackets_version'] = prior['public_brackets_version']
        if ('um' in markets and hasattr(self.source, 'public_rules') and
                (not repair or prior.get('public_rules_refresh_error'))):
            try:
                report['public_brackets_version'] = self.source.public_rules.refresh_brackets(self.source)
            except Problem as exc:
                report['public_rules_refresh_error'] = exc.code
            self.progress(rid, report)
        for market in markets:
            status = {'status': 'discovering', 'expected': 0, 'processed': 0, 'stored_hours': 0, 'latest_hours': 0, 'errors': []}
            report['markets'][market] = status
            try:
                if repair:
                    previous = prior['markets'][market]
                    products = {i: p for i, p in instruments.items() if p['market'] == market}
                    pending = {error['instrument_id'] for error in previous.get('errors', [])}
                    saved = (products.keys() & manifest['datasets'].keys() & manifest['prices'].keys()) - pending
                    status.update(expected=len(products), processed=len(saved), latest_hours=len(saved))
                    if market == 'alpha' and previous.get('observation_error'):
                        self._observe(rid, products, status)
                    elif 'observations_hash' in previous:
                        status['observations_hash'] = previous['observations_hash']
                    products = {i: p for i, p in products.items() if i not in saved}
                else:
                    self.progress(rid, report)
                    products, uid = self._discover(rid, market, status)
                    instruments.update(products)
                    universe_refs[market] = uid
                    status['expected'] = len(products)
                status['status'] = 'collecting'
                self.progress(rid, report)
                last_progress = self.clock()
                for ident in sorted(products):
                    self._collect_product(rid, products[ident], cutoff, history_hours, status)
                    status['processed'] += 1
                    if self.clock() - last_progress >= 5000:
                        self.progress(rid, report)
                        last_progress = self.clock()
                status['status'] = 'complete' if status['latest_hours'] == status['expected'] else 'incomplete'
            except Problem as exc:
                if exc.code in ('EVIDENCE_CORRUPT', 'COLLECTOR_FENCED', 'COLLECTION_STOPPED', 'DATABASE_BUSY'):
                    raise
                status.update(status='unavailable', error=exc.code)
            self.progress(rid, report)
        # Keep every discovered product. Missing inputs remain zero-only.
        scoped = getattr(self.source, 'scoped_snapshots', False)
        publishable = ('complete', 'incomplete') if scoped else ('complete',)
        snapshot = None
        if all(report['markets'][m]['status'] in publishable for m in markets):
            snapshot = self._prepare_snapshot(cutoff, instruments, universe_refs)
        if snapshot:
            report.update(published=True, snapshot_id=snapshot.id)
        failure = collection_failure(report)
        self._finish(rid, report, snapshot, 'incomplete' if failure else 'complete')
        if failure and snapshot and isolated_api_errors(report, snapshot.data):
            # Keep the errors and zero-only flags in the durable publication.
            # A second rejection waits for normal gap backfill next hour.
            if repair and repair.api_retry_at is not None:
                return Outcome(report)
            return Outcome(report, retry_seconds=RETRY_SECONDS)
        return Outcome(report, failure)

    @collection_write
    def _finish(self, db, rid, report, snapshot, status):
        # Publication and terminal status must survive or roll back together.
        self.check_lease(db, rid, data=report, status=status)
        if snapshot:
            self._publish(db, snapshot)

    def _discover(self, rid, market, status):
        raw = self.source.exchange_info(market)
        products = self.source.normalize_universe({market: raw})
        fetched = self.clock()
        sha = self.evidence.put({'kind': 'exchange_info', 'market': market, 'fetched_ms': fetched, 'data': raw})
        uid = 'market-' + digest([market, sha])
        self._store_source(rid, MarketUniverse(id=uid, market=market, fetched_ms=fetched,
                           data={'instruments': products, 'evidence_hash': sha, 'synthetic': False}))
        if market == 'alpha':
            self._observe(rid, products, status)
        return products, uid

    def _observe(self, rid, products, status):
        try:
            observation = self.source.alpha_observations()
            observed_ms = self.clock()
            obs_sha = self.evidence.put({'kind': 'alpha_current_observations', 'observed_ms': observed_ms, 'data': observation})
            attach_identities(products, observation, obs_sha)
            oid = 'alpha-observation:' + digest([obs_sha, observed_ms])
            self._store_source(rid, Record(id=oid, kind='alpha_observation', created_ms=observed_ms,
                               data={'evidence_hash': obs_sha, 'observed_ms': observed_ms}))
            status['observations_hash'] = obs_sha
        except Problem as exc:
            if exc.code in ('EVIDENCE_CORRUPT', 'COLLECTOR_FENCED', 'COLLECTION_STOPPED', 'DATABASE_BUSY'):
                raise
            status['observation_error'] = exc.code

    @collection_write
    def _store_source(self, db, rid, row):
        self.check_lease(db, rid)
        model = type(row)
        if not db.scalar(select(model.id).where(model.id == row.id)):
            db.add(row)

    @collection_write
    def _store_hours(self, db, rid, inputs):
        self.check_lease(db, rid)
        db.add_all(inputs)

    def _collect_product(self, rid, instrument, cutoff, history_hours, status):
        if self.stop and self.stop.is_set():
            raise Problem('COLLECTION_STOPPED', 503)
        ident = instrument['id']
        with self.db.read() as db:
            earliest = db.scalar(select(func.min(HourInput.cutoff_ms)).where(HourInput.instrument_id == ident))
            start = cutoff - history_hours * HOUR
            if earliest is not None:
                start = min(start, earliest - HOUR)
            stored = set(db.scalars(select(HourInput.cutoff_ms).where(
                HourInput.instrument_id == ident, HourInput.cutoff_ms > start, HourInput.cutoff_ms <= cutoff)))
        heartbeat = self.clock()
        try:
            for beginning, end in missing_ranges(start, cutoff, stored):
                if self.stop and self.stop.is_set():
                    raise Problem('COLLECTION_STOPPED', 503)
                rows = self.source.hourly_range(instrument, beginning, end)
                hours = range(beginning + HOUR, end + 1, HOUR)
                gaps = [t for t in hours if t not in rows]
                if gaps:
                    status['errors'].append({'instrument_id': ident, 'code': 'MISSING_CLOSED_HOUR',
                                             'cutoff_ms': gaps[-1], 'missing_hours': len(gaps)})
                for batch in batched(hours, 32):
                    inputs = self._prepare_hours(instrument, batch, rows, status)
                    # A long backfill can span many empty ranges. Keep the
                    # lease current even when there is nothing to insert.
                    if not inputs and self.clock() - heartbeat < 30000:
                        continue
                    self._store_hours(rid, inputs)
                    heartbeat = self.clock()
                    stored.update(row.cutoff_ms for row in inputs)
                    status['stored_hours'] += len(inputs)
        except Problem as exc:
            status['errors'].append({'instrument_id': ident, 'code': exc.code})
            if exc.code in ('BINANCE_RATE_LIMITED', 'BINANCE_LOCATION_RESTRICTED', 'COLLECTION_STOPPED',
                            'COLLECTOR_FENCED', 'EVIDENCE_CORRUPT', 'DATABASE_BUSY'):
                raise
        if cutoff in stored:
            status['latest_hours'] += 1

    def _prepare_hours(self, instrument, batch, rows, status):
        """Persist evidence before opening the bounded index transaction."""
        ident = instrument['id']
        um = instrument['market'] == 'um'
        inputs = []
        for hour in batch:
            if hour not in rows:
                continue
            data = rows[hour]
            if um and 'mark_kline' not in data:
                status['errors'].append({'instrument_id': ident, 'cutoff_ms': hour, 'code': 'MISSING_MARK_HOUR'})
                continue
            sha = self.evidence.put({'kind': 'hour_input', 'instrument_id': ident, 'cutoff_ms': hour,
                                     'synthetic': False, 'data': data})
            price = data['mark_kline' if um else 'trade_kline'][4]
            inputs.append(HourInput(id=digest([ident, hour]), instrument_id=ident, cutoff_ms=hour,
                                    captured_ms=self.clock(), evidence_hash=sha,
                                    valuation_close=str(price), has_mark=int(um)))
        return inputs

    @collection_write
    def _fail_run(self, db, rid, code):
        run = db.get(CollectionRun, rid, with_for_update=True)
        if run and run.status == 'collecting':
            run.status, run.updated_ms = 'failed', self.clock()
            run.data = {**run.data, 'error': code}

    def run(self, history_hours=24):
        """Real fetch failures retry after a minute. Optional work yields to the next hour."""
        while not self.stop or not self.stop.is_set():
            cutoff = self.clock() // HOUR * HOUR
            result = None
            try:
                result = self._attempt(cutoff, history_hours)
                failure = result.failure
            except ClaimBusy:
                # No fetch took place. Preserve any real failure streak.
                failure = None
            except Exception as exc:
                code = exc.code if isinstance(exc, Problem) else 'COLLECTION_INTERNAL_ERROR'
                failure = code, {}
            if self.stop and self.stop.is_set():
                break
            delay = RETRY_SECONDS
            if failure:
                code, summary = failure
                if code not in ('COLLECTOR_ALREADY_RUNNING', 'COLLECTOR_FENCED', 'COLLECTION_STOPPED', 'EVIDENCE_CORRUPT'):
                    self.fetches.failed('collector', code, self.clock(), cutoff_ms=cutoff, **summary)
            elif result is not None:
                self.fetches.succeeded('collector')
                delay = max(0, (cutoff + HOUR + 5000 - self.clock()) / 1000)
                if result.retry_seconds is not None:
                    delay = min(delay, result.retry_seconds)
            if self.stop:
                if self.stop.wait(delay):
                    break
            else:
                time.sleep(delay)
