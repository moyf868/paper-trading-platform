"""Ordinary PM arithmetic for a unified USDT wallet and linear USD-M positions.

All monetary inputs are Decimal strings. Source-account balances are NEVER inputs.
No spot loans, COIN-M positions, resting orders, insurance fund or ADL are simulated.
"""
from copy import deepcopy
from .common import Problem, dec, fmt, decimal_context, digest
from .domain import collateral_value

VERSION = 'ordinary-pm-linear-v1'
RULE_SOURCE = 'https://www.binance.com/en/support/faq/detail/4868b2f1aa6c4d08af973328462bb0bd'
Z = dec('0')


def normalize_rules(raw, captured_ms):
    """Normalize source brackets once; public live inputs use standard brackets."""
    collateral = {r['asset']: r['collateralInfo'] for r in raw['collateral']}
    indices = {r['asset']: {'price': str(r['assetIndexPrice']), 'time': int(r['time'])} for r in raw['asset_index']}
    brackets = {r['symbol']: deepcopy(r) for r in raw['um_brackets']}
    if 'USDT' not in collateral or 'USDT' not in indices or not brackets:
        raise Problem('PM_RULES_INCOMPLETE', 503)
    return {'version': digest(raw), 'captured_ms': captured_ms, 'source': RULE_SOURCE,
            'collateral': collateral, 'indices': indices, 'brackets': brackets,
            'identities': raw.get('identities', {}), 'raw': raw}


@decimal_context
def maintenance(notional, row):
    previous_cap = Z
    for bracket in row['brackets']:
        floor, cap = dec(str(bracket['notionalFloor'])), dec(str(bracket['notionalCap']))
        ratio, cum = dec(str(bracket['maintMarginRatio'])), dec(str(bracket['cum']))
        leverage = dec(str(bracket['initialLeverage']))
        if floor != previous_cap or cap <= floor or not Z < ratio < 1 or cum < 0 or leverage < 1:
            raise Problem('PM_INVALID_BRACKETS', 503)
        previous_cap = cap
        if floor <= notional < cap or notional == cap and bracket is row['brackets'][-1]:
            value = notional*ratio-cum
            if value < 0:
                raise Problem('PM_INVALID_MAINTENANCE', 503)
            return value, leverage
    raise Problem('PM_BRACKET_LIMIT')


def fresh(bundle, now):
    if not bundle or not 0 <= now-bundle['captured_ms'] <= 300000:
        raise Problem('PM_RULES_STALE', 503)
    if bundle.get('valid_until_ms') is not None and now >= bundle['valid_until_ms']:
        raise Problem('PUBLIC_RULE_EXPIRED',503)


@decimal_context
def risk(state, instruments, marks, bundle, now):
    fresh(bundle, now)
    def index(asset):
        row = bundle['indices'].get(asset)
        if not row or not -1000 <= now-row['time'] <= 60000 or dec(row['price']) <= 0:
            raise Problem('PM_INDEX_STALE', 503, asset=asset)
        return dec(row['price'])
    usdt_index = index('USDT')
    balances = {'USDT': dec(state['cash'])}
    im = mm = Z
    legs = {}
    for ident, pos in state['positions'].items():
        q = dec(pos['quantity'])
        if not q:
            continue
        product = instruments.get(ident)
        if not product:
            raise Problem('PM_PRODUCT_RULE_MISSING', 503, instrument_id=ident)
        if product['market'] == 'alpha':
            identity = bundle['identities'].get(ident)
            # Identity unresolved != ineligible: cannot silently discard eligible assets.
            if identity is None:
                raise Problem('PM_ASSET_IDENTITY_UNRESOLVED', 503, instrument_id=ident)
            if identity.get('asset') is not None:
                asset = identity['asset']
                if not identity.get('evidence_hash'):
                    raise Problem('PM_IDENTITY_EVIDENCE_MISSING', 503)
                balances[asset] = balances.get(asset, Z)+q
        else:
            mark = marks.get(ident)
            if not mark or not -1000 <= now-mark['time'] <= 15000 or dec(mark['price']) <= 0:
                raise Problem('PM_MARK_STALE', 503, instrument_id=ident)
            price = dec(mark['price'])
            row = bundle['brackets'].get(product['symbol'])
            if not row:
                raise Problem('PM_BRACKETS_MISSING', 503, instrument_id=ident)
            notional = abs(q)*price
            leg_mm, max_leverage = maintenance(notional, row)
            # No student leverage multiplier: use effective maximum of the returned bracket.
            leg_im = notional/max_leverage
            pnl = q*(price-dec(pos['average']))
            balances['USDT'] += pnl
            im += leg_im*usdt_index
            mm += leg_mm*usdt_index
            legs[ident] = {'mark': fmt(price), 'initial_margin': fmt(leg_im*usdt_index),
                           'maintenance_margin': fmt(leg_mm*usdt_index), 'max_leverage': fmt(max_leverage)}
    adjusted = Z
    collateral = {}
    for asset, amount in balances.items():
        tiers = bundle['collateral'].get(asset)
        if tiers is None:
            # Verified asset absent from the complete eligibility response contributes zero.
            if amount < 0:
                raise Problem('PM_NEGATIVE_UNSUPPORTED_ASSET', 503)
            collateral[asset] = '0'
            continue
        raw_value = amount*index(asset)
        value = collateral_value(raw_value, tiers)
        adjusted += value
        collateral[asset] = fmt(value)
    # Closed market fills have no outstanding order Open Loss. Execution loss is already
    # in cash/entry-to-mark PnL; subtracting it again would double charge it.
    debt = max(-dec(state['cash']), Z)
    reserve = debt*usdt_index*dec('0.03')
    available = max(adjusted-im-reserve, Z)
    ratio = adjusted/mm if mm else None
    status = ('liquidation' if adjusted < 0 or ratio is not None and ratio <= dec('1.05') else
              'reduce_only' if ratio is not None and ratio <= dec('1.2') else
              'warning' if ratio is not None and ratio <= dec('1.5') else 'normal')
    return {'model': VERSION, 'rules_version': bundle['version'], 'source': RULE_SOURCE,
            'adjusted_equity_usd': fmt(adjusted), 'initial_margin_usd': fmt(im),
            'maintenance_margin_usd': fmt(mm), 'negative_balance_usdt': fmt(debt),
            'negative_balance_reserve_usd': fmt(reserve), 'virtual_available_usd': fmt(available),
            'uni_mmr': fmt(ratio) if ratio is not None else None, 'status': status,
            'collateral_usd': collateral, 'positions': legs, 'open_order_loss_usd': '0'}


@decimal_context
def check_trade(before, after, instruments, marks, bundle, now, ident):
    old, new = risk(before, instruments, marks, bundle, now), risk(after, instruments, marks, bundle, now)
    q0 = dec(before['positions'].get(ident, {'quantity':'0'})['quantity'])
    q1 = dec(after['positions'].get(ident, {'quantity':'0'})['quantity'])
    reducing = bool(q0 and q0*q1 >= 0 and abs(q1)<abs(q0) and instruments[ident]['market']=='um')
    if old['status'] == 'liquidation':
        raise Problem('PM_LIQUIDATION_REQUIRED')
    if old['status'] == 'reduce_only' and not reducing:
        raise Problem('PM_REDUCE_ONLY')
    if new['status'] == 'liquidation':
        raise Problem('PM_INSUFFICIENT_MAINTENANCE')
    if not reducing and (new['status'] == 'reduce_only' or
        dec(new['adjusted_equity_usd']) < dec(new['initial_margin_usd'])+dec(new['negative_balance_reserve_usd'])):
        raise Problem('PM_INSUFFICIENT_INITIAL_MARGIN')
    return {'before': old, 'after': new}


@decimal_context
def debt_transition(before, after):
    old, new = max(-dec(before['cash']), Z), max(-dec(after['cash']), Z)
    return {'asset': 'USDT', 'before': fmt(old), 'after': fmt(new),
            'incurred': fmt(max(new-old, Z)), 'repaid_by_same_asset_netting': fmt(max(old-new, Z)),
            'accounting': 'negative_cash_is_debt_do_not_subtract_twice'}


@decimal_context
def interest_charge(cash_at_midnight, daily_rate, free_threshold):
    rate, threshold = dec(daily_rate), dec(free_threshold)
    if not Z <= rate < 1 or threshold < 0:
        raise Problem('INVALID_PM_INTEREST_RULE', 503)
    return max(-dec(cash_at_midnight)-threshold, Z)*rate
