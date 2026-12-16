"""Durable real-market collection. Incomplete markets never become trading snapshots."""
from itertools import batched
import logging
import secrets
import time
from sqlalchemy import select, func
from .common import Problem, now_ms, digest
from .market_recovery import MarketFetch, RETRY_SECONDS
from .storage import MarketUniverse, HourInput, CollectionRun, Snapshot, Record, Service, is_sqlite_busy
from .alpha_fees import attach_identities

HOUR = 3600000


def collection_failure(report):
    """One outcome per round, even when a partial snapshot was publishable."""
    for market, result in reversed(report.get('markets', {}).items()):
        if result.get('errors'):
            last = result['errors'][-1]
            summary = {'market': market, 'instrument_id': last['instrument_id']}
            if 'cutoff_ms' in last:
                summary['missing_cutoff_ms'] = last['cutoff_ms']
            return last['code'], summary
        code = result.get('error') or result.get('observation_error')
        if code:
            return code, {'market': market}
    if report.get('public_rules_refresh_error'):
        return report['public_rules_refresh_error'], {'market': 'um'}
    if not report['published']:
        return 'COLLECTION_INCOMPLETE', {}
    return None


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
        self.active_run = None
        self.fetches = MarketFetch(database, evidence)

    @staticmethod
    def _published_report(db, cutoff, markets, status='complete'):
        # A later failed restart must not hide a successful run for this scope.
        reports = db.scalars(select(CollectionRun.data).where(
            CollectionRun.cutoff_ms == cutoff, CollectionRun.status == status
        ).order_by(CollectionRun.updated_ms.desc()))
        for report in reports:
            if (not report.get('published') or report.get('synthetic') or
                    set(report.get('markets', {})) != set(markets)):
                continue
            sid = report.get('snapshot_id')
            if sid and db.scalar(select(Snapshot.id).where(Snapshot.id == sid, Snapshot.cutoff_ms == cutoff)):
                return report
        return None

    def _repair_inputs(self, cutoff, markets):
        """Reuse the published universe only for isolated product gaps."""
        with self.db.read() as db:
            prior = self._published_report(db, cutoff, markets, 'incomplete')
            if not prior or prior.get('public_rules_refresh_error'):
                return None
            results = prior['markets'].values()
            if (any(r.get('error') or r.get('observation_error') for r in results)
                    or not any(r.get('errors') for r in results)):
                return None
            manifest = db.get(Snapshot, prior['snapshot_id']).data
        if manifest.get('synthetic') is not False or set(manifest.get('market_universes', {})) != set(markets):
            return None
        return prior, manifest

    def publish_stored(self):
        """Recover a contract from fresh durable inputs without extending their timestamps."""
        if not getattr(self.source, 'scoped_snapshots', False):
            return None
        cutoff = self.clock() // HOUR * HOUR
        markets = self.source.enabled_markets
        products, refs = {}, {}
        with self.db.read() as db:
            complete = self._published_report(db, cutoff, markets)
            if complete:
                return complete['snapshot_id']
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
        with self.db.transaction() as db:
            self.db.lock(db)
            complete = self._published_report(db, cutoff, markets)
            if complete:
                return complete['snapshot_id']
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

    def check_lease(self, db, rid):
        self.db.lock(db)
        run = db.get(CollectionRun, rid)
        if not run or run.status != 'collecting':
            raise Problem('COLLECTOR_FENCED', 503)
        return run

    def progress(self, rid, data, status='collecting'):
        with self.db.transaction() as db:
            run = self.check_lease(db, rid)
            run.data, run.status, run.updated_ms = data, status, self.clock()

    def collect(self, cutoff=None, history_hours=24):
        """One pass. Defer retries until after other products and lease release."""
        report, _ = self._attempt(cutoff, history_hours)
        return report

    def _attempt(self, cutoff, history_hours):
        try:
            return self._collect(cutoff, history_hours)
        except Exception as exc:
            if is_sqlite_busy(exc):
                self._fail_run('DATABASE_BUSY')
                raise Problem('DATABASE_BUSY', 503) from exc
            code = exc.code if isinstance(exc, Problem) else 'COLLECTION_INTERNAL_ERROR'
            if code == 'COLLECTION_INTERNAL_ERROR':
                logging.getLogger(__name__).warning('Collection failed (run=%s, type=%s)',
                                                    self.active_run, type(exc).__name__)
            self._fail_run(code)
            if code == 'EVIDENCE_CORRUPT' and self.on_fatal:
                self.on_fatal(code)
            raise

    def _collect(self, cutoff, history_hours):
        cutoff = cutoff or self.clock() // HOUR * HOUR
        if cutoff % HOUR or cutoff > self.clock() or not 1 <= history_hours <= 499:
            raise Problem('INVALID_HOUR_RANGE')
        markets = getattr(self.source, 'enabled_markets', ('alpha', 'um'))
        # A reused complete run has no new failure. Its archived diagnostics
        # may predate the current retry policy and must not be counted again.
        with self.db.read() as db:
            if db.get(Service, 1).mode != 'live':
                raise Problem('REAL_COLLECTION_REQUIRES_LIVE_DATABASE', 503)
            complete = self._published_report(db, cutoff, markets)
            if complete:
                return complete, None
        with self.db.transaction() as db:
            if self.db.lock(db).mode != 'live':
                raise Problem('REAL_COLLECTION_REQUIRES_LIVE_DATABASE', 503)
            # Another collector may have published between the read and claim.
            complete = self._published_report(db, cutoff, markets)
            if complete:
                return complete, None
            for old in db.scalars(select(CollectionRun).where(CollectionRun.status == 'collecting')):
                if self.clock() - old.updated_ms <= 120000:
                    raise Problem('COLLECTOR_ALREADY_RUNNING', 503)
                old.status = 'interrupted'
            rid = secrets.token_hex(16)
            report = {'cutoff_ms': cutoff, 'synthetic': False, 'markets': {}, 'published': False}
            db.add(CollectionRun(id=rid, cutoff_ms=cutoff, started_ms=self.clock(), updated_ms=self.clock(), status='collecting', data=report))
        self.active_run = rid
        instruments, universe_refs = {}, {}
        repair = self._repair_inputs(cutoff, markets)
        if repair:
            prior, manifest = repair
            instruments = manifest['instruments']
            universe_refs = manifest['market_universes']
            if 'public_brackets_version' in prior:
                report['public_brackets_version'] = prior['public_brackets_version']
        elif 'um' in markets and hasattr(self.source, 'public_rules'):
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
                    saved = (products.keys() & manifest['datasets'].keys()) - pending
                    status.update(expected=len(products), processed=len(saved), latest_hours=len(saved))
                    if 'observations_hash' in previous:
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
                if exc.code in ('EVIDENCE_CORRUPT', 'COLLECTOR_FENCED', 'COLLECTION_STOPPED'):
                    raise
                status.update(status='unavailable', error=exc.code)
            self.progress(rid, report)
        # Keep every discovered product. Missing inputs remain zero-only.
        scoped = getattr(self.source, 'scoped_snapshots', False)
        publishable = ('complete', 'incomplete') if scoped else ('complete',)
        snapshot = None
        if all(report['markets'][m]['status'] in publishable for m in markets):
            snapshot = self._prepare_snapshot(cutoff, instruments, universe_refs)
        # Publication and terminal status must survive or roll back together.
        with self.db.transaction() as db:
            run = self.check_lease(db, rid)
            if snapshot:
                self._publish(db, snapshot)
                report.update(published=True, snapshot_id=snapshot.id)
            failure = collection_failure(report)
            run.status = 'incomplete' if failure else 'complete'
            run.data, run.updated_ms = report, self.clock()
        self.active_run = None
        return report, failure

    def _discover(self, rid, market, status):
        raw = self.source.exchange_info(market)
        products = self.source.normalize_universe({market: raw})
        fetched = self.clock()
        sha = self.evidence.put({'kind': 'exchange_info', 'market': market, 'fetched_ms': fetched, 'data': raw})
        uid = 'market-' + digest([market, sha])
        with self.db.transaction() as db:
            self.check_lease(db, rid)
            if not db.scalar(select(MarketUniverse.id).where(MarketUniverse.id == uid)):
                db.add(MarketUniverse(id=uid, market=market, fetched_ms=fetched,
                       data={'instruments': products, 'evidence_hash': sha, 'synthetic': False}))
        if market == 'alpha':
            try:
                observation = self.source.alpha_observations()
                observed_ms = self.clock()
                obs_sha = self.evidence.put({'kind': 'alpha_current_observations', 'observed_ms': observed_ms, 'data': observation})
                attach_identities(products, observation, obs_sha)
                with self.db.transaction() as db:
                    self.check_lease(db, rid)
                    oid = 'alpha-observation:' + digest([obs_sha, observed_ms])
                    if not db.get(Record, oid):
                        db.add(Record(id=oid, kind='alpha_observation', created_ms=observed_ms,
                                      data={'evidence_hash': obs_sha, 'observed_ms': observed_ms}))
                status['observations_hash'] = obs_sha
            except Problem as exc:
                if exc.code in ('EVIDENCE_CORRUPT', 'COLLECTOR_FENCED'):
                    raise
                status['observation_error'] = exc.code
        return products, uid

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
                    with self.db.transaction() as db:
                        run = self.check_lease(db, rid)
                        db.add_all(inputs)
                        run.updated_ms = heartbeat = self.clock()
                    stored.update(row.cutoff_ms for row in inputs)
                    status['stored_hours'] += len(inputs)
        except Problem as exc:
            status['errors'].append({'instrument_id': ident, 'code': exc.code})
            if exc.code in ('BINANCE_RATE_LIMITED', 'BINANCE_LOCATION_RESTRICTED', 'COLLECTION_STOPPED',
                            'COLLECTOR_FENCED', 'EVIDENCE_CORRUPT'):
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

    def _fail_run(self, code):
        if not self.active_run:
            return
        try:
            with self.db.transaction() as db:
                self.db.lock(db)
                run = db.get(CollectionRun, self.active_run)
                if run and run.status == 'collecting':
                    run.status, run.updated_ms = 'failed', self.clock()
                    run.data = {**run.data, 'error': code}
        except Exception:
            pass  # DB outage is visible as missing/stale heartbeat.
        finally:
            self.active_run = None

    def run(self, history_hours=24):
        """Wait a full minute after failure, including across an hour boundary."""
        while not self.stop or not self.stop.is_set():
            cutoff = self.clock() // HOUR * HOUR
            try:
                _, failure = self._attempt(cutoff, history_hours)
            except Exception as exc:
                code = exc.code if isinstance(exc, Problem) else 'COLLECTION_INTERNAL_ERROR'
                failure = code, {}
            if self.stop and self.stop.is_set():
                break
            if failure:
                code, summary = failure
                if code not in ('COLLECTOR_ALREADY_RUNNING', 'COLLECTOR_FENCED', 'COLLECTION_STOPPED', 'EVIDENCE_CORRUPT'):
                    self.fetches.failed('collector', code, self.clock(), cutoff_ms=cutoff, **summary)
                delay = RETRY_SECONDS
            else:
                self.fetches.succeeded('collector')
                delay = max(0, (cutoff + HOUR + 5000 - self.clock()) / 1000)
            if self.stop:
                if self.stop.wait(delay):
                    break
            else:
                time.sleep(delay)
