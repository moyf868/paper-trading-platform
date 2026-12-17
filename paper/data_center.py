"""Authorized read models for shared hourly data and account-owned book evidence."""
from sqlalchemy import select, func
from .common import Problem, iso, dec, fmt, decimal_context
from .storage import Account, Credential, Snapshot, Record, Order, Signal, Ledger, MarketUniverse, HourInput, CollectionRun


class DataCenter:
    def __init__(self, service):
        self.service = service

    def guard(self, db, user):
        self.service.readable(db)
        credential = db.get(Credential, user['key_hash'])
        if not credential or not credential.active or credential.course != user['course']:
            raise Problem('INVALID_CREDENTIALS', 401)

    def catalog(self, db):
        snapshots = list(db.scalars(select(Snapshot).order_by(Snapshot.cutoff_ms, Snapshot.published_ms, Snapshot.id)))
        products, hours = {}, {}
        for snapshot in snapshots:
            products.update(snapshot.data['instruments'])
            for ident in snapshot.data.get('datasets', {}):
                hours.setdefault(ident, set()).add(snapshot.cutoff_ms)
        fixtures = list(db.scalars(select(Record).where(Record.kind == 'sandbox_kline')))
        for row in fixtures:
            hours.setdefault(row.data['instrument_id'], set()).add(row.data['cutoff_ms'])
        return snapshots, products, hours, fixtures

    def summary(self, user):
        if self.service.mode == 'live':
            return self.live_summary(user)
        with self.service.db.read() as db:
            self.guard(db, user)
            snapshots, products, hours, fixtures = self.catalog(db)
            latest = snapshots[-1] if snapshots else None
            latest_failure = db.scalar(select(Record).where(Record.kind == 'collection_incomplete').order_by(Record.created_ms.desc(), Record.id).limit(1))
            items = []
            for ident, instrument in sorted(products.items()):
                stored = sorted(hours.get(ident, []))
                items.append({**instrument, 'stored_hours': len(stored), 'first_cutoff_ms': stored[0] if stored else None,
                              'last_cutoff_ms': stored[-1] if stored else None,
                              'latest_reference_price': latest.data['prices'].get(ident) if latest else None,
                              'active': bool(latest and ident in latest.data['instruments'])})
            return {'synthetic': self.service.mode == 'sandbox', 'server_time': iso(self.service.clock()),
                    'latest_snapshot_id': latest.id if latest else None, 'cutoff_at': iso(latest.cutoff_ms) if latest else None,
                    'published_at': iso(latest.published_ms) if latest else None,
                    'stale': not latest or self.service.clock() - latest.cutoff_ms > 4500000,
                    'snapshot_versions': len(snapshots), 'stored_product_hours': sum(len(v) for v in hours.values()),
                    'latest_collection_failure': latest_failure.data if latest_failure else None, 'instruments': items}

    def live_catalog(self, db):
        products, markets = {}, {}
        for market in ('alpha', 'um'):
            row = db.scalar(select(MarketUniverse).where(MarketUniverse.market == market).order_by(MarketUniverse.fetched_ms.desc(), MarketUniverse.id.desc()).limit(1))
            if row:
                products.update(row.data['instruments'])
                markets[market] = {'catalog_at': iso(row.fetched_ms), 'products': len(row.data['instruments']), 'evidence_hash': row.data['evidence_hash']}
            else:
                markets[market] = {'catalog_at': None, 'products': 0}
        return products, markets

    def live_summary(self, user):
        with self.service.db.read() as db:
            self.guard(db, user)
            observed_ms = self.service.clock()
            products, markets = self.live_catalog(db)
            totals = {ident: (count, first, last) for ident, count, first, last in db.execute(
                select(HourInput.instrument_id, func.count(), func.min(HourInput.cutoff_ms), func.max(HourInput.cutoff_ms)).group_by(HourInput.instrument_id))}
            latest_times = select(HourInput.instrument_id.label('ident'), func.max(HourInput.cutoff_ms).label('cutoff')).group_by(HourInput.instrument_id).subquery()
            closes = {row.instrument_id: row.valuation_close for row in db.scalars(select(HourInput).join(latest_times,
                      (HourInput.instrument_id == latest_times.c.ident) & (HourInput.cutoff_ms == latest_times.c.cutoff)))}
            run = db.scalar(select(CollectionRun).order_by(CollectionRun.started_ms.desc(), CollectionRun.id.desc()).limit(1))
            snapshot = self.service.latest(db)
            if snapshot:
                for ident, instrument in snapshot.data['instruments'].items():
                    if ident in products:
                        products[ident] = {**products[ident], **instrument}
            current = self.service.clock() // 3600000 * 3600000
            for market in markets:
                progress = run.data.get('markets', {}).get(market, {}) if run else {}
                markets[market].update(progress)
                if market not in getattr(self.service.market, 'enabled_markets', ('alpha','um')):
                    markets[market].update(status='deferred', error='UM_SERVER_VALIDATION_PENDING')
                markets[market]['collector_status'] = run.status if run else 'not_started'
                markets[market]['heartbeat_at'] = iso(run.data.get('last_heartbeat_ms', run.updated_ms)) if run else None
                # Coverage describes durable data, even if a later retry cannot
                # rediscover exchangeInfo or has only just started its loop.
                markets[market]['latest_hours'] = sum(1 for ident, instrument in products.items()
                    if instrument['market'] == market and totals.get(ident, (0, None, None))[2] == current)
                if run and run.status == 'collecting' and run.lease_expired(observed_ms):
                    markets[market]['status'] = 'interrupted'
            items = []
            for ident, instrument in sorted(products.items()):
                count, first, last = totals.get(ident, (0, None, None))
                # Do not send the entire exchangeInfo rules in every UI poll.
                items.append({k: v for k, v in instrument.items() if k != 'raw_rules'} | {
                    'stored_hours': count, 'first_cutoff_ms': first, 'last_cutoff_ms': last,
                    'latest_reference_price': closes.get(ident), 'active': True, 'stale': last != current})
            latest = max((v[2] for v in totals.values()), default=None)
            return {'synthetic': False, 'server_time': iso(self.service.clock()), 'markets': markets,
                    'latest_snapshot_id': snapshot.id if snapshot else None, 'research_ready': bool(snapshot and snapshot.cutoff_ms == current),
                    'cutoff_at': iso(latest) if latest else None, 'published_at': iso(run.updated_ms) if run else None,
                    'stale': latest != current, 'snapshot_versions': db.scalar(select(func.count()).select_from(Snapshot)),
                    'stored_product_hours': sum(v[0] for v in totals.values()), 'instruments': items,
                    'latest_collection_failure': run.data if run and run.status == 'incomplete' else None}

    def klines(self, user, ident, kind, hours, end_ms=None):
        with self.service.db.read() as db:
            self.guard(db, user)
            end = (end_ms if end_ms is not None else self.service.clock()) // 3600000 * 3600000
            if end > self.service.clock() or end < hours * 3600000:
                raise Problem('INVALID_HOUR_RANGE')
            start = end - hours * 3600000
            if self.service.mode == 'live':
                products, _ = self.live_catalog(db)
                snapshots, fixtures = [], []
            else:
                snapshots, products, _, fixtures = self.catalog(db)
            if ident not in products:
                raise Problem('INSTRUMENT_NOT_FOUND', 404)
            if kind == 'mark' and products[ident]['market'] != 'um':
                raise Problem('MARK_KLINE_REQUIRES_PERPETUAL')
            # Last published revision per cutoff wins. Never fall back from mark to trade.
            selected = {}
            if self.service.mode == 'live':
                for row in db.scalars(select(HourInput).where(HourInput.instrument_id == ident, HourInput.cutoff_ms > start, HourInput.cutoff_ms <= end)):
                    selected[row.cutoff_ms] = ('evidence', row.evidence_hash, row.id)
            for snapshot in snapshots:
                if start < snapshot.cutoff_ms <= end and ident in snapshot.data.get('datasets', {}):
                    selected[snapshot.cutoff_ms] = ('evidence', snapshot.data['datasets'][ident], snapshot.id)
            if self.service.mode == 'sandbox':
                for row in fixtures:
                    d = row.data
                    if d['instrument_id'] == ident and start < d['cutoff_ms'] <= end and d['cutoff_ms'] not in selected:
                        selected[d['cutoff_ms']] = ('fixture', d, row.id)
        candles = []
        for cutoff, (storage, reference, version) in sorted(selected.items()):
            payload = self.service.evidence.get(reference) if storage == 'evidence' else reference
            if payload.get('instrument_id') != ident or payload.get('cutoff_ms') != cutoff:
                raise Problem('KLINE_IDENTITY_MISMATCH', 503)
            raw = payload['data'].get('mark_kline' if kind == 'mark' else 'trade_kline')
            if raw is None:
                continue
            if len(raw) < 7 or int(raw[0]) != cutoff - 3600000 or int(raw[6]) != cutoff - 1:
                raise Problem('INVALID_STORED_KLINE', 503)
            o, h, l, c = (dec(str(v)) for v in raw[1:5])
            if l <= 0 or l > min(o, c) or h < max(o, c):
                raise Problem('INVALID_STORED_KLINE', 503)
            candles.append({'open_ms': int(raw[0]), 'close_ms': int(raw[6]), 'open': fmt(o), 'high': fmt(h),
                            'low': fmt(l), 'close': fmt(c), 'volume': str(raw[5]) if kind == 'trade' else None,
                            'quote_volume': str(raw[7]) if kind == 'trade' and len(raw) > 7 else None,
                            'trades': raw[8] if kind == 'trade' and len(raw) > 8 else None,
                            'version': version, 'evidence_hash': reference if storage == 'evidence' else None,
                            'source': payload.get('source', payload['data'].get('mark_endpoint' if kind == 'mark' else 'endpoint', 'stored-exchange-data')), 'raw': raw})
        opens = {c['open_ms'] for c in candles}
        return {'instrument_id': ident, 'kind': kind, 'interval': '1h', 'synthetic': self.service.mode == 'sandbox',
                'start_ms': start, 'end_ms': end, 'items': candles,
                'missing_open_ms': [t for t in range(start, end, 3600000) if t not in opens]}

    def books(self, user, account_id=None, ident=None, status=None, offset=0, limit=20):
        with self.service.db.read() as db:
            self.guard(db, user)
            if user['role'] == 'student':
                if account_id and account_id != user['account_id']:
                    raise Problem('ACCOUNT_NOT_FOUND', 404)
                account_id = user['account_id']
            elif user['role'] not in ('teacher', 'admin'):
                raise Problem('FORBIDDEN', 403)
            if account_id:
                self.service.authorize(db, user, account_id)
            filters = [Account.course == user['course'], Order.evidence_hash.is_not(None)]
            if account_id:
                filters.append(Order.account_id == account_id)
            if ident:
                filters.append(Order.instrument_id == ident)
            if status:
                filters.append(Order.status == status)
            query = select(Order, Signal.signal_id).join(Account, Order.account_id == Account.id).join(Signal, Order.signal_pk == Signal.id).where(*filters)
            total = db.scalar(select(func.count()).select_from(query.subquery()))
            rows = db.execute(query.order_by(Order.committed_ms.desc(), Order.id).offset(offset).limit(limit)).all()
            return {'total': total, 'offset': offset, 'items': [self.order_view(o, signal_id) for o, signal_id in rows]}

    def order_view(self, order, signal_id):
        return {'order_id': order.id, 'account_id': order.account_id, 'signal_id': signal_id,
                'instrument_id': order.instrument_id, 'status': order.status, 'result': order.result,
                'committed_at': iso(order.committed_ms), 'evidence_hash': order.evidence_hash}

    @decimal_context
    def book(self, user, sha):
        with self.service.db.read() as db:
            self.guard(db, user)
            order = db.scalar(select(Order).where(Order.evidence_hash == sha))
            if not order:
                raise Problem('EVIDENCE_NOT_FOUND', 404)
            self.service.authorize(db, user, order.account_id)
            signal = db.get(Signal, order.signal_pk)
            ledger = db.get(Ledger, order.id)
            result = self.order_view(order, signal.signal_id)
            result['actual_allocations'] = ledger.data['allocations'] if ledger else []
        result['evidence'] = self.service.evidence.get(sha)
        trial = result['evidence']['trial']
        actual = {a['price']: a['trial_quantity'] for a in result['actual_allocations']}
        total = dec('0')
        levels = []
        for index, (price, original) in enumerate(trial['levels']):
            allocation = trial['allocations'][index]
            quantity = actual.get(price, '0')
            total += dec(quantity)
            levels.append({'price': price, 'original': original, 'prior': allocation['prior_consumed'],
                           'trial': allocation['trial_quantity'], 'actual': quantity, 'cumulative_actual': fmt(total)})
        result['level_details'] = levels
        return result


def seed_sandbox_klines(database, clock):
    """Persist labeled chart fixtures; never change an existing snapshot or account."""
    from .market import SANDBOX_INSTRUMENTS
    end = clock() // 3600000 * 3600000
    with database.transaction() as db:
        state = database.lock(db)
        if state.mode != 'sandbox':
            raise RuntimeError('Chart fixtures are sandbox-only')
        for cutoff in range(end - 23 * 3600000, end + 1, 3600000):
            for ident, instrument in SANDBOX_INSTRUMENTS.items():
                rid = 'chart-fixture:' + ident + ':' + str(cutoff)
                if db.get(Record, rid):
                    continue
                # All fixture closes equal the existing sandbox valuation prices.
                base = dec('10' if instrument['market'] == 'alpha' else '100000')
                phase = (cutoff // 3600000) % 9 - 4
                opening = base * (1 + dec(str(phase)) / 1000)
                high, low = max(opening, base) * dec('1.003'), min(opening, base) * dec('0.997')
                volume = dec(str(200 + (cutoff // 3600000) % 13 * 37))
                raw = [cutoff-3600000, fmt(opening), fmt(high), fmt(low), fmt(base), fmt(volume), cutoff-1, fmt(volume*base), 120, '0', '0', '0']
                data = {'trade_kline': raw}
                if instrument['market'] == 'um':
                    data['mark_kline'] = raw[:5] + ['0', cutoff-1, '0', 0, '0', '0', '0']
                db.add(Record(id=rid, kind='sandbox_kline', created_ms=clock(), data={'instrument_id': ident,
                              'cutoff_ms': cutoff, 'data': data, 'source': 'fixture://stored-hourly-chart-v1', 'synthetic': True}))
