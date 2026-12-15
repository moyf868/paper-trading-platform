"""Read-only upstream probe for deployment; no signals, fills or balance changes."""
from .common import Problem, now_ms, dec, fmt
from .domain import walk, target_quantity


def probe_binance(service):
    if service.mode != 'live':
        raise Problem('PROBE_REQUIRES_REAL_SOURCE')
    report = {'checked_ms': now_ms(), 'synthetic': False, 'ledger_written': False, 'markets': {}}
    cutoff = now_ms()//3600000*3600000
    for market in ('alpha', 'um'):
        result = {}
        report['markets'][market] = result
        try:
            raw = service.market.exchange_info(market)
            products = service.market.normalize_universe({market: raw})
            result['tradable_products'] = len(products)
            preferred = 'BINANCE_UM:BTCUSDT:PERP'
            product = products.get(preferred) or products[sorted(products)[0]]
            result['sample_instrument'] = product['id']
            rows = service.market.hourly_range(product, cutoff-3600000, cutoff)
            result['latest_closed_hour_present'] = cutoff in rows
            book = service.market.book(product)  # one actual GET, no retries or substitute quotes
            midpoint = (dec(book['asks'][0][0])+dec(book['bids'][0][0]))/2
            quantity = target_quantity(dec('10000'), dec('0.01'), midpoint, dec(product['step']))
            if not quantity:
                raise Problem('PROBE_QUANTITY_BELOW_STEP')
            trial = walk(book, quantity)
            # A diagnostic record is explicitly not an execution order/ledger.
            evidence = {k: v for k, v in book.items() if k not in ('asks', 'bids')}
            evidence.update(kind='connectivity_probe_not_execution', trial=trial, ledger_written=False)
            sha = service.evidence.put(evidence)
            result.update(status='reachable', book_evidence_hash=sha, source_update_id=book['source_update_id'],
                          requested_ms=book['requested_ms'], received_ms=book['received_ms'],
                          trial_quantity=fmt(quantity), trial_average=trial['average'],
                          depth_sufficient=trial['depth_sufficient'], saved_side=trial['side'], saved_levels=len(trial['levels']))
        except Problem as exc:
            result.update(status='unavailable', error=exc.code, **exc.details)
    return report


def probe_pm(service):
    """Anonymous source verification. Never changes local account balances."""
    from .pm import risk
    from .service import initial_state
    from .alpha_fees import attach_identities
    report = {'checked_ms':now_ms(), 'synthetic':False, 'ledger_written':False, 'checks':{},
              'public_rules':service.market.public_rules.status(), 'exchange_credentials_required':False,
              'enables_trading':False, 'verification_scope':'anonymous inputs and empty-account risk; does not execute trades'}
    try:
        raw = {m:service.market.exchange_info(m) for m in ('alpha','um')}
        instruments = service.market.normalize_universe(raw)
        obs = service.market.alpha_observations()
        sha = service.evidence.put({'kind':'pm_probe_alpha_identity','captured_ms':now_ms(),'data':obs})
        attach_identities({i:p for i,p in instruments.items() if p['market']=='alpha'},obs,sha)
        bundle, marks = service.market.pm_context(instruments,service.evidence)
        report['rules_evidence_hash'] = bundle['evidence_hash']
        report['empty_account'] = risk(initial_state(),instruments,marks,bundle,now_ms())
        report['checks']['pm_rules'] = 'readable'
        product = instruments.get('BINANCE_UM:BTCUSDT:PERP')
        if not product:
            raise Problem('BTC_PERPETUAL_NOT_AVAILABLE',503)
        report['fee'] = service.market.um_fee(product)
        book = service.market.book(product)
        report['book'] = {'source_update_id':book['source_update_id'],'requested_ms':book['requested_ms'],'received_ms':book['received_ms']}
        report['checks']['um_book_and_taker_fee'] = 'readable'
        midnight=now_ms()//86400000*86400000
        profile=service.market.public_rules.profile() if service.market.public_rules.course else None
        if profile and midnight<profile['effective_ms']:
            midnight=(profile['effective_ms']//86400000+1)*86400000
        report['interest'] = service.market.interest_rate(midnight)
        report['checks']['interest_rule'] = 'readable'
        report['universe']={m:sum(p['market']==m for p in instruments.values()) for m in ('alpha','um')}
        report['status']='inputs_readable_not_release_approval'
    except Problem as exc:
        report.update(status='blocked',error=exc.code,**exc.details)
    return report
