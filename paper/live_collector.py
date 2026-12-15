"""Durable real-market collection. Incomplete markets never become trading snapshots."""
from copy import deepcopy
import secrets
import time
from sqlalchemy import select, func
from .common import Problem, now_ms, digest
from .storage import MarketUniverse, HourInput, CollectionRun, Snapshot, Record
from .alpha_fees import attach_identities

HOUR = 3600000


class LiveCollector:
    def __init__(self, database, evidence, source, clock=now_ms, stop=None):
        self.db, self.evidence, self.source, self.clock, self.stop = database, evidence, source, clock, stop
        self.active_run = None

    def publish_stored(self):
        """Recover a contract from durable, still-fresh real inputs on process restart.

        Does not extend their timestamps or fill gaps. A subsequent successful discovery
        publishes a newer universe. Useful when an upstream discovery call is slow.
        """
        if not getattr(self.source, 'scoped_snapshots', False):
            return None
        cutoff = self.clock()//HOUR*HOUR
        with self.db.transaction() as db:
            self.db.lock(db)
            products, refs = {}, {}
            markets = self.source.enabled_markets
            for market in markets:
                universe = db.scalar(select(MarketUniverse).where(MarketUniverse.market==market).order_by(MarketUniverse.fetched_ms.desc()).limit(1))
                if not universe or not 0 <= self.clock()-universe.fetched_ms <= HOUR:
                    return None
                products.update(deepcopy(universe.data['instruments']))
                refs[market] = universe.id
            observation = db.scalar(select(Record).where(Record.kind=='alpha_observation').order_by(Record.created_ms.desc()).limit(1))
            if observation and 0 <= self.clock()-observation.created_ms <= HOUR:
                sha = observation.data['evidence_hash']
                attach_identities({i:p for i,p in products.items() if p['market']=='alpha'}, self.evidence.get(sha)['data'], sha)
            rows = list(db.scalars(select(HourInput).where(HourInput.cutoff_ms==cutoff, HourInput.instrument_id.in_(products))))
            prices = {r.instrument_id:r.valuation_close for r in rows}
            datasets = {r.instrument_id:r.evidence_hash for r in rows}
            pm_reasons=self.source.pm_blockers() if hasattr(self.source,'pm_blockers') else ['UM_SERVER_VALIDATION_PENDING']
            for ident, product in products.items():
                reasons = []
                if ident not in prices:
                    reasons.append('MISSING_CLOSED_HOUR')
                if product['market']=='alpha':
                    try:
                        product['fee_rule'] = self.source.alpha_fees.resolve(product,self.clock())
                    except Problem as exc:
                        reasons.append(exc.code)
                else:
                    reasons.extend(pm_reasons)
                    if hasattr(self.source,'public_rules'):
                        reasons.extend(self.source.public_rules.product_blockers(product))
                        if self.source.public_rules.course:product['pm_profile_version']=self.source.public_rules.course['version']
                        try: product['fee_rule']=self.source.um_fee(product)
                        except Problem as exc: reasons.append(exc.code)
                product.update(zero_only=bool(reasons),unavailable_reasons=reasons)
            if not any(not p['zero_only'] for p in products.values()):
                return None
            uid = 'universe-'+digest(products)
            sid = 'hour-'+digest([cutoff,uid,datasets])
            if not db.get(Snapshot,sid):
                db.add(Snapshot(id=sid,universe_version=uid,cutoff_ms=cutoff,published_ms=self.clock(),data={
                    'instruments':products,'prices':prices,'datasets':datasets,'market_universes':refs,
                    'enabled_markets':list(markets),'synthetic':False}))
            return sid

    def check_lease(self, db, rid):
        self.db.lock(db)
        run = db.get(CollectionRun, rid)
        if not run or run.status != 'collecting':
            raise Problem('COLLECTOR_FENCED', 503)
        return run

    def retry(self, operation):
        # Only historical/public collection can retry. Execution books never use this.
        for attempt in range(3):
            try:
                return operation()
            except Problem as exc:
                if exc.code not in ('BINANCE_NETWORK_UNAVAILABLE', 'BINANCE_HTTP_ERROR') or attempt == 2:
                    raise
                if self.stop and self.stop.wait(1 + attempt):
                    raise Problem('COLLECTION_STOPPED', 503)
                if not self.stop:
                    time.sleep(1 + attempt)

    def progress(self, rid, data, status='collecting'):
        with self.db.transaction() as db:
            run = self.check_lease(db, rid)
            run.data, run.status, run.updated_ms = deepcopy(data), status, self.clock()

    def collect(self, cutoff=None, history_hours=24):
        cutoff = cutoff or self.clock() // HOUR * HOUR
        if cutoff % HOUR or cutoff > self.clock() or not 1 <= history_hours <= 499:
            raise Problem('INVALID_HOUR_RANGE')
        with self.db.transaction() as db:
            if self.db.lock(db).mode != 'live':
                raise Problem('REAL_COLLECTION_REQUIRES_LIVE_DATABASE', 503)
            for old in db.scalars(select(CollectionRun).where(CollectionRun.status == 'collecting')):
                if self.clock() - old.updated_ms <= 120000:
                    raise Problem('COLLECTOR_ALREADY_RUNNING', 503)
                old.status = 'interrupted'
            rid = secrets.token_hex(16)
            report = {'cutoff_ms': cutoff, 'synthetic': False, 'markets': {}, 'published': False}
            db.add(CollectionRun(id=rid, cutoff_ms=cutoff, started_ms=self.clock(), updated_ms=self.clock(), status='collecting', data=report))
        self.active_run = rid
        instruments, universe_refs = {}, {}
        markets = getattr(self.source, 'enabled_markets', ('alpha', 'um'))
        if 'um' in markets and hasattr(self.source,'public_rules'):
            try:
                report['public_brackets_version']=self.source.public_rules.refresh_brackets(self.source)
            except Problem as exc:
                report['public_rules_refresh_error']=exc.code
            self.progress(rid,report)
        for market in markets:
            status = {'status': 'discovering', 'expected': 0, 'processed': 0, 'stored_hours': 0, 'latest_hours': 0, 'errors': []}
            report['markets'][market] = status
            self.progress(rid, report)
            try:
                raw = self.retry(lambda: self.source.exchange_info(market))
                products = self.source.normalize_universe({market: raw})
                fetched = self.clock()
                sha = self.evidence.put({'kind': 'exchange_info', 'market': market, 'fetched_ms': fetched, 'data': raw})
                uid = 'market-' + digest([market, sha])
                with self.db.transaction() as db:
                    self.check_lease(db, rid)
                    if not db.get(MarketUniverse, uid):
                        db.add(MarketUniverse(id=uid, market=market, fetched_ms=fetched,
                               data={'instruments': products, 'evidence_hash': sha, 'synthetic': False}))
                instruments.update(products)
                universe_refs[market] = uid
                status.update(status='collecting', expected=len(products))
                self.progress(rid, report)
                if market == 'alpha':
                    try:
                        observation = self.retry(self.source.alpha_observations)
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
                        status['observation_error'] = exc.code
                for ident, instrument in sorted(products.items()):
                    if self.stop and self.stop.is_set():
                        raise Problem('COLLECTION_STOPPED', 503)
                    with self.db.transaction() as db:
                        earliest = db.scalar(select(func.min(HourInput.cutoff_ms)).where(HourInput.instrument_id == ident))
                        # First install warms 24h. Later runs revisit gaps and catch up
                        # from persisted coverage; cap each request at 499 bars.
                        start = min(cutoff-history_hours*HOUR, earliest-HOUR) if earliest else cutoff-history_hours*HOUR
                        stored = set(db.scalars(select(HourInput.cutoff_ms).where(HourInput.instrument_id == ident, HourInput.cutoff_ms > start, HourInput.cutoff_ms <= cutoff)))
                    missing = [t for t in range(start+HOUR, cutoff+1, HOUR) if t not in stored]
                    try:
                        # Split long downtime into bounded requests, without dropping old gaps.
                        while missing:
                            beginning = missing[0]-HOUR
                            end = min(cutoff, beginning+499*HOUR)
                            rows = self.retry(lambda: self.source.hourly_range(instrument, beginning, end))
                            for hour, data in sorted(rows.items()):
                                if hour in stored:
                                    continue
                                if instrument['market'] == 'um' and 'mark_kline' not in data:
                                    status['errors'].append({'instrument_id': ident, 'cutoff_ms': hour, 'code': 'MISSING_MARK_HOUR'})
                                    continue
                                sha = self.evidence.put({'kind': 'hour_input', 'instrument_id': ident, 'cutoff_ms': hour, 'synthetic': False, 'data': data})
                                hid = digest([ident, hour])
                                price = data['mark_kline' if market == 'um' else 'trade_kline'][4]
                                with self.db.transaction() as db:
                                    self.check_lease(db, rid)
                                    if not db.get(HourInput, hid):
                                        db.add(HourInput(id=hid, instrument_id=ident, cutoff_ms=hour, captured_ms=self.clock(),
                                                        evidence_hash=sha, valuation_close=str(price), has_mark=int(market=='um')))
                                stored.add(hour)
                                status['stored_hours'] += 1
                            missing = [t for t in missing if t > end]
                        if cutoff in stored:
                            status['latest_hours'] += 1
                        else:
                            status['errors'].append({'instrument_id': ident, 'code': 'MISSING_CLOSED_HOUR'})
                    except Problem as exc:
                        status['errors'].append({'instrument_id': ident, 'code': exc.code})
                        if exc.code in ('BINANCE_RATE_LIMITED', 'BINANCE_LOCATION_RESTRICTED', 'COLLECTION_STOPPED'):
                            raise
                    status['processed'] += 1
                    self.progress(rid, report)
                status['status'] = 'complete' if status['latest_hours'] == len(products) else 'incomplete'
            except Problem as exc:
                status.update(status='unavailable', error=exc.code)
            self.progress(rid, report)
        # All discovered products stay in the contract. Explicitly unavailable rows
        # are zero-only; they are never silently dropped or filled using stale bars.
        scoped = getattr(self.source, 'scoped_snapshots', False)
        if (all(report['markets'][m]['status'] == 'complete' for m in markets) or
            scoped and all(report['markets'][m]['status'] in ('complete', 'incomplete') for m in markets)):
            with self.db.transaction() as db:
                rows = list(db.scalars(select(HourInput).where(HourInput.cutoff_ms == cutoff, HourInput.instrument_id.in_(instruments))))
                prices = {r.instrument_id: r.valuation_close for r in rows}
                datasets = {r.instrument_id: r.evidence_hash for r in rows}
                if scoped or len(datasets) == len(instruments):
                    pm_reasons=self.source.pm_blockers() if hasattr(self.source,'pm_blockers') else ['UM_SERVER_VALIDATION_PENDING']
                    for ident, instrument in instruments.items():
                        reasons = []
                        if ident not in prices:
                            reasons.append('MISSING_CLOSED_HOUR')
                        if scoped and instrument['market'] == 'alpha':
                            try:
                                instrument['fee_rule'] = self.source.alpha_fees.resolve(instrument, self.clock())
                            except Problem as exc:
                                reasons.append(exc.code)
                        if scoped and instrument['market'] == 'um':
                            # Server release requires the PM acceptance checks in docs/18.
                            reasons.extend(pm_reasons)
                            if hasattr(self.source,'public_rules'):
                                reasons.extend(self.source.public_rules.product_blockers(instrument))
                                if self.source.public_rules.course:instrument['pm_profile_version']=self.source.public_rules.course['version']
                                try: instrument['fee_rule']=self.source.um_fee(instrument)
                                except Problem as exc: reasons.append(exc.code)
                        if scoped:
                            instrument.update(zero_only=bool(reasons), unavailable_reasons=reasons)
                    manifest = {'instruments': instruments, 'prices': prices, 'datasets': datasets, 'market_universes': universe_refs,
                                'enabled_markets': list(markets), 'synthetic': False}
                    uid = 'universe-' + digest(instruments)
                    sid = 'hour-' + digest([cutoff, uid, datasets])
                    self.check_lease(db, rid)
                    if not db.get(Snapshot, sid):
                        db.add(Snapshot(id=sid, universe_version=uid, cutoff_ms=cutoff, published_ms=self.clock(), data=manifest))
                    report.update(published=True, snapshot_id=sid)
        self.progress(rid, report, 'complete' if report['published'] else 'incomplete')
        return report

    def run(self, history_hours=24):
        """UTC hourly, crash-resumable; retry failed batches without a busy loop."""
        last_cutoff = None
        retry_at = 0
        while not self.stop or not self.stop.is_set():
            cutoff = self.clock() // HOUR * HOUR
            if cutoff != last_cutoff or self.clock() >= retry_at:
                try:
                    result = self.collect(cutoff, history_hours)
                    retry_at = (cutoff+HOUR+5000) if result['published'] else self.clock()+300000
                except Exception:
                    # Never log URLs containing authentication material.
                    if self.active_run:
                        try:
                            with self.db.transaction() as db:
                                self.db.lock(db)
                                run = db.get(CollectionRun, self.active_run)
                                if run and run.status == 'collecting':
                                    run.status, run.updated_ms = 'failed', self.clock()
                                    run.data = {**run.data, 'error': 'COLLECTION_INTERNAL_ERROR'}
                        except Exception:
                            pass  # DB outage is visible as missing/stale heartbeat.
                    retry_at = self.clock()+60000
                last_cutoff = cutoff
            if self.stop:
                self.stop.wait(5)
            else:
                time.sleep(5)
