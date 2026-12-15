"""Versioned, chain-identity-aware Alpha order-book fees. No guessed default."""
from copy import deepcopy
import json
from pathlib import Path
from .common import Problem, digest, timestamp, dec

DEFAULT_RULES = Path(__file__).resolve().parent.parent/'config'/'alpha-fees.json'


class AlphaFees:
    def __init__(self, path=DEFAULT_RULES):
        self.document = json.loads(Path(path).read_text(encoding='utf-8'))
        self.version = digest(self.document)
        if self.document['schema'] != 'alpha-official-fees-v1':
            raise Problem('INVALID_ALPHA_FEE_REGISTRY', 503)
        for row in self.document['rules']:
            if not row['source'].startswith('https://www.binance.com/') or not 0 <= dec(row['rate']) < 1:
                raise Problem('INVALID_ALPHA_FEE_REGISTRY', 503)

    def resolve(self, instrument, now):
        identity = instrument.get('alpha_identity')
        if not identity or identity['alpha_id'] != instrument['base_asset'] or not identity.get('contract_address'):
            raise Problem('ALPHA_FEE_IDENTITY_MISSING', 422, instrument_id=instrument['id'])
        matches = [r for r in self.document['rules'] if r['chain_id'] == identity['chain_id'] and
                   timestamp(r['effective_at']) <= now and (getattr(self,'fixed_course',False) or now < timestamp(r['review_before']))]
        if len(matches) != 1:
            raise Problem('ALPHA_FEE_NOT_VERIFIED', 422, instrument_id=instrument['id'], chain_id=identity['chain_id'])
        rule = matches[0]
        return {'rate': rule['rate'], 'charge': 'received', 'source': rule['source'],
                'version': self.version, 'rule_id': rule['id'], 'identity': deepcopy(identity),
                'effective_at': rule['effective_at'], 'reviewed_at': rule['reviewed_at'],
                'review_before': None if getattr(self,'fixed_course',False) else rule['review_before'],
                'fee_model': 'alpha_order_book_received_asset',
                'rule_mode':'fixed_course_snapshot' if getattr(self,'fixed_course',False) else 'reviewed_public_rule'}


def attach_identities(products, observations, evidence_hash):
    by_id = {}
    for row in observations:
        by_id.setdefault(str(row.get('alphaId')), []).append(row)
    for product in products.values():
        rows = by_id.get(product['base_asset'], [])
        identities = {(str(r.get('chainId')), str(r.get('contractAddress'))) for r in rows}
        if len(identities) != 1:
            continue
        row = rows[0]
        product['alpha_identity'] = {'alpha_id': product['base_asset'], 'chain_id': str(row['chainId']),
                                    'contract_address': row.get('contractAddress'), 'symbol': row.get('symbol'),
                                    'cex_asset': row.get('cexCoinName'), 'listed_cex': bool(row.get('listingCex')),
                                    'evidence_hash': evidence_hash}
