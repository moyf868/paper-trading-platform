"""Durable PM settlement and risk processing. Never sends an exchange order.

The caller serializes this with the execution worker. Database fencing also
prevents a second process, an outage or a newer target committing a stale plan.
"""
from copy import deepcopy
import json
import os
from pathlib import Path
import secrets
from sqlalchemy import select
from .common import Problem, dec, fmt, digest, timestamp, canonical, decimal_context
from .storage import Account, Record, Ledger, Signal, Job, PMCheckpoint
from .pm import risk, debt_transition

DAY = 86400000
DEFAULT_POLICY = Path(__file__).resolve().parent.parent/'config/pm-policy.json'


def load_policy(now, path=None, public_rules=None):
    if path is None:
        from .public_rules import PublicRules
        rules=public_rules or PublicRules()
        if rules.course:
            profile=rules.profile(now)
            policy=deepcopy(profile['policy'])
            limit=rules.get('pm_negative_limit',now)
            policy.update(maximum_negative_usdt=limit['values']['maximum_negative'],
                          maximum_negative_source=limit['source'],maximum_negative_version=limit['version'],
                          profile_id=profile['id'])
            if (policy['insurance_model']!='visible_book_keep_residual_debt'
                or dec(policy['maximum_negative_usdt'])<=0 or not 0<dec(policy['auto_exchange_target_fraction'])<1):
                raise Problem('COURSE_PM_POLICY_INVALID',503)
            policy['version']=digest(policy)
            return policy
    policy = json.loads(Path(path or os.environ.get('PAPER_PM_POLICY') or DEFAULT_POLICY).read_text('utf-8'))
    if timestamp(policy['review_before']) <= now:
        raise Problem('PM_POLICY_REVIEW_EXPIRED', 503)
    if path is None:
        from .public_rules import PublicRules
        rules=public_rules or PublicRules()
        try:
            row=rules.get('pm_negative_limit',now)
        except Problem as exc:
            raise Problem('PM_MAXIMUM_NEGATIVE_RULE_UNVERIFIED',503) from exc
        policy['maximum_negative_usdt']=row['values']['maximum_negative']
        policy['maximum_negative_source']=row['source']
        policy['maximum_negative_version']=row['version']
    if not policy.get('maximum_negative_source') or policy.get('maximum_negative_usdt') is None:
        raise Problem('PM_MAXIMUM_NEGATIVE_RULE_UNVERIFIED', 503)
    if dec(policy['maximum_negative_usdt']) <= 0 or not 0 < dec(policy['auto_exchange_target_fraction']) < 1:
        raise Problem('PM_POLICY_INVALID', 503)
    if policy['insurance_model'] != 'reviewed_simulated_default_fund':
        raise Problem('PM_POSITION_ASSUMPTION_POLICY_UNREVIEWED', 503)
    policy['version'] = digest(policy)
    return policy


class PMRuntime:
    def __init__(self, service):
        self.s = service
        self.last_settlement = 0
        self.last_risk = 0

    def history(self):
        """Include closed historical positions so late funding is still collected."""
        with self.s.db.read() as db:
            self.s.running(db)
            instruments = deepcopy(self.s.latest(db).data['instruments'])
            starts = {}
            for row in db.scalars(select(Ledger).where(Ledger.kind == 'fill').order_by(Ledger.effective_ms)):
                ident = row.data['instrument_id']
                if ident.startswith('BINANCE_UM:'):
                    starts.setdefault(ident, row.effective_ms)
            accounts = list(db.scalars(select(Account)))
            first = min((a.created_ms for a in accounts), default=self.s.clock())
        return instruments, starts, first

    def checkpoint(self, key, now, data):
        with self.s.db.transaction(operation='pm.checkpoint') as db:
            self.s.running(db)
            row=db.get(PMCheckpoint,key)
            if row:
                row.updated_ms,row.data=now,{'key':key,**data}
            else:
                db.add(PMCheckpoint(id=key,updated_ms=now,data={'key':key,**data}))

    def latest_checkpoint(self, key):
        with self.s.db.read() as db:
            row=db.get(PMCheckpoint,key)
            return deepcopy(row.data) if row else None

    def settlement(self):
        s = self.s
        instruments, starts, first = self.history()
        if not starts:
            return
        end = s.clock()
        # Fetch all funding first, commit chronologically, then calculate interest.
        events, checkpoints = [], []
        for ident, start in starts.items():
            product = instruments.get(ident)
            if not product:
                raise Problem('PM_DELISTED_SETTLEMENT_RULE_MISSING', 503, instrument_id=ident)
            prior = self.latest_checkpoint('funding:'+ident)
            # Re-read a rolling seven-day window to detect exchange corrections.
            cursor = max(start, prior['through_ms']-7*DAY) if prior else start
            rows = s.market.funding(product, cursor, end)
            seen = set()
            for row in rows:
                effective = int(row['fundingTime'])
                if row.get('symbol') != product['symbol'] or not cursor <= effective <= end or effective in seen:
                    raise Problem('INVALID_FUNDING_RESPONSE', 503)
                seen.add(effective)
                event = {'instrument_id':ident, 'effective_ms':effective, 'rate':str(row['fundingRate']),
                         'mark_price':str(row['markPrice']), 'source':'https://fapi.binance.com/fapi/v1/fundingRate'}
                with s.db.read() as db:
                    prior_events = [r.data for r in db.scalars(select(Record).where(Record.kind=='funding_source'))
                                    if r.data['instrument_id']==ident and r.data['effective_ms']==effective]
                latest = max(prior_events, key=lambda r:r['revision']) if prior_events else None
                changed = latest and any(latest[k]!=event[k] for k in event)
                event['revision'] = latest['revision']+1 if changed else latest['revision'] if latest else 1
                events.append(event)
            checkpoints.append('funding:'+ident)
        for event in sorted(events, key=lambda r:(r['effective_ms'], r['instrument_id'])):
            s.apply_funding(event)
        for key in checkpoints:
            self.checkpoint(key, end, {'through_ms':end})
        # On restart/late funding, revisit every relevant day. Ledger corrections
        # append adjustments, so earlier debt changes flow through later interest.
        for effective in range((min(starts.values())//DAY+1)*DAY, end//DAY*DAY+1, DAY):
            public_rules=getattr(s.market,'public_rules',None)
            threshold=dec(public_rules.profile(effective)['policy']['interest_free_usdt']) if public_rules and public_rules.course and effective>=public_rules.course['profiles'][0]['effective_ms'] else dec('1000')
            with s.db.read() as db:
                needs_rate = any(dec(s.state_at_interest(db,a,effective)['cash']) < -threshold
                                 for a in db.scalars(select(Account).where(Account.created_ms<effective)))
            if needs_rate:
                s.apply_interest(s.market.interest_rate(effective))
        self.checkpoint('settlement', end, {'through_ms':end})
        # A late event can revise previously published grades, not just today's PnL.
        with s.db.read() as db:
            reports = [r.data for r in db.scalars(select(Record).where(Record.kind=='hourly_equity'))]
            snapshot_ids = sorted({r['snapshot_id'] for r in reports if r['cutoff_ms']>=min(starts.values())})
        for snapshot_id in snapshot_ids:
            s.publish_equity(snapshot_id)

    def tick(self):
        s = self.s
        with s.db.read() as db:
            s.running(db)
        if s.clock()-self.last_settlement >= 30000:
            self.settlement()
            self.last_settlement = s.clock()
        if s.clock()-self.last_risk >= 5000:
            self.manage_risk()
            self.last_risk = s.clock()

    @decimal_context
    def manage_risk(self):
        s = self.s
        with s.db.read() as db:
            s.running(db)
            snapshot = s.latest(db)
            instruments = deepcopy(snapshot.data['instruments'])
            terminal={r.id.removeprefix('risk:') for r in db.scalars(select(PMCheckpoint)) if r.data.get('action')=='residual_debt'}
            accounts = [(a.id, deepcopy(a.state), a.version) for a in db.scalars(select(Account))
                        if a.id in terminal or dec(a.state['cash']) < 0 or any(i.startswith('BINANCE_UM:') and dec(p['quantity']) for i,p in a.state['positions'].items())]
        if not accounts:
            return
        policy = load_policy(s.clock(),public_rules=getattr(s.market,'public_rules',None))
        bundle, marks = s.market.pm_context(instruments, s.evidence)
        for ident, state, version in accounts:
            report = risk(state, instruments, marks, bundle, s.clock())
            prior = self.latest_checkpoint('risk:'+ident)
            if prior and prior.get('action')=='residual_debt' and dec(state['cash'])<0 and not any(i.startswith('BINANCE_UM:') and dec(p['quantity']) for i,p in state['positions'].items()):
                report['status']='residual_debt'
                self.checkpoint('risk:'+ident,s.clock(),{**prior,'report':report,'account_version':version})
                continue
            ongoing = prior.get('action') if prior and not prior.get('finished') else None
            action = 'liquidation' if report['status']=='liquidation' or ongoing=='liquidation' else ongoing
            if not action and s.clock()//600000 > (prior or {}).get('auto_check_bucket', -1):
                if -dec(state['cash']) > dec(policy['maximum_negative_usdt']):
                    action = 'auto_exchange'
            self.checkpoint('risk:'+ident, s.clock(), {'report':report, 'account_version':version,
                'action':action, 'finished':action is None, 'auto_check_bucket':s.clock()//600000})
            if action:
                self.execute_action(ident, version, action, instruments, bundle, marks, policy)

    @decimal_context
    def execute_action(self, account_id, version, action, instruments, bundle, marks, policy):
        """Create a system-origin signal; share normal order evidence and ledger UI."""
        s = self.s
        with s.db.transaction(operation='pm.execute_action') as db:
            service = s.running(db)
            account = db.get(Account, account_id)
            if account.version != version:
                return  # A fresh risk evaluation is needed; no stale forced order.
            for old in db.scalars(select(Job).where(Job.account_id==account_id, Job.status.in_(['pending','running']))):
                old.status='aborted'; db.get(Signal,old.id).status='aborted'
            account.execution_epoch += 1
            account.generation += 1
            account.worker_fence += 1
            account.sequence += 1
            ident = secrets.token_hex(16)
            body = {'kind':'system_'+action, 'account_id':account_id, 'policy_version':policy['version'],
                    'pm_rules_hash':bundle['evidence_hash'], 'targets':[]}
            db.add(Signal(id=ident,account_id=account_id,signal_id='pm-'+action+'-'+ident,
                sequence=account.sequence,body=body,raw=canonical(body),body_hash=digest(body),channel='system',
                received_ms=s.clock(),status='accepted'))
            db.flush()
            db.add(Job(id=ident,account_id=account_id,service_epoch=service.epoch,execution_epoch=account.execution_epoch,
                generation=account.generation,fence=account.worker_fence,lease_ms=s.clock()+30000,
                deadline_ms=s.clock()+30000,status='running',plan={'stage':'system_risk','action':action}))
            claimed={'id':ident,'fence':account.worker_fence,'account':deepcopy(account.state),
                     'body':body,'instruments':instruments,'system_action':action,
                     'pm_context':{'bundle':bundle,'marks':marks}, 'policy':policy}
        # Persisted takeover remains active through restarts, failed/partial fills.
        products = [i for i,p in claimed['account']['positions'].items() if dec(p['quantity'])]
        def priority(i):
            if instruments[i]['market']=='um': return (0,dec('0'),i)
            asset=bundle['identities'].get(i,{}).get('asset')
            tiers=bundle['collateral'].get(asset,[])
            ratio=dec(str(tiers[0]['collateralRate'])) if tiers else dec('0')
            return (1,-ratio,i)
        products.sort(key=priority)
        for instrument_id in products:
            product = instruments[instrument_id]
            with s.db.read() as db:
                _, account=s.check_job(db,claimed)
                quantity=dec(account.state['positions'][instrument_id]['quantity'])
                debt=max(-dec(account.state['cash']),dec('0'))
            if product['market']=='um' and action!='liquidation': continue
            if product['market']=='alpha':
                if not bundle['identities'].get(instrument_id,{}).get('asset'):
                    continue
                goal=dec('0') if action=='liquidation' else dec(policy['maximum_negative_usdt'])*dec(policy['auto_exchange_target_fraction'])
                if debt<=goal: continue
            fee=s.market.fee(product)
            book=s.market.book(product)
            amount=min(abs(quantity),dec(product['max_qty']))
            if product['market']=='alpha':
                from decimal import ROUND_UP
                need, sell = debt-goal, dec('0')
                for price, volume in book['bids']:
                    net_price=dec(price)*(1-dec(fee['rate']))
                    take=min(dec(volume),need/net_price)
                    sell+=take;need-=take*net_price
                    if need<=0:break
                amount=min(amount,(sell/dec(product['step'])).to_integral_value(rounding=ROUND_UP)*dec(product['step']))
            # A liquidation IOC may consume the visible prefix. Student signals
            # remain full-or-zero. No fill is invented beyond the returned depth.
            if action=='liquidation':
                side='bids' if quantity>0 else 'asks'
                available=sum((dec(q) for _,q in book[side]),dec('0'))
                amount=min(amount,available)
            amount=(amount/dec(product['step'])).to_integral_value(rounding='ROUND_DOWN')*dec(product['step'])
            if amount:
                target=quantity-amount if quantity>0 else quantity+amount
                s.execute_order(claimed,product,book,target,fee)
        with s.db.transaction(operation='pm.execute_action') as db:
            job,account=s.check_job(db,claimed)
            remaining_um=any(i.startswith('BINANCE_UM:') and dec(p['quantity']) for i,p in account.state['positions'].items())
            debt=max(-dec(account.state['cash']),dec('0'))
            # Do not erase debt or claim the real exchange's insurance fund paid.
            # Exhausted/non-executable collateral remains an explicit boundary.
            finished=not remaining_um and debt==0 if action=='liquidation' else debt<=dec(policy['maximum_negative_usdt'])*dec(policy['auto_exchange_target_fraction'])
            job.status='done'
            db.get(Signal,job.id).status='completed' if finished else 'incomplete'
        self.checkpoint('risk:'+account_id,s.clock(),{'action':action,'finished':finished,
            'auto_check_bucket':s.clock()//600000, 'account_version':account.version,
            'report':risk(account.state,instruments,marks,bundle,s.clock())})
        sellable = any(instruments[i]['market']=='alpha' and bundle['identities'].get(i,{}).get('asset')
                       and dec(p['quantity'])>=dec(instruments[i]['min_qty']) for i,p in account.state['positions'].items())
        if not finished and not remaining_um and debt and not sellable:
            if policy.get('insurance_model')!='visible_book_keep_residual_debt':
                raise Problem('PM_EXTERNAL_POSITION_ASSUMPTION_REQUIRED',503)
            # No fictitious insurance payment or fill outside the observed book.
            # The debt stays in cash and continues accruing the class interest.
            report=risk(account.state,instruments,marks,bundle,s.clock())
            report['status']='residual_debt'
            self.checkpoint('risk:'+account_id,s.clock(),{'action':'residual_debt','finished':True,
                'report':report,'account_version':account.version,'remaining_debt_usdt':fmt(debt),
                'policy_version':policy['version'],'resolution':'no_insurance_no_debt_writeoff'})
