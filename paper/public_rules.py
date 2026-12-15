"""Versioned anonymous official inputs. Never imports an exchange account.

Static public-page observations live in config; refreshes/imports are immutable
content-addressed files with an atomically replaced per-kind pointer. Failed
refreshes cannot replace the last verified snapshot or extend its expiry.
"""
from copy import deepcopy
import json
import os
from pathlib import Path
import secrets
from urllib.parse import urlsplit
from .common import Problem, now_ms, dec, digest, canonical

DEFAULT = Path(__file__).resolve().parent.parent/'config/public-rules.json'
BRACKETS_URL = 'https://www.binance.com/bapi/futures/v1/friendly/future/common/brackets'
PM_INDEX_URL = 'https://www.binance.com/bapi/futures/v1/public/future/common/portfolio-asset-price'
DEFAULT_COURSE = DEFAULT.parent/'course-pm.json'
KINDS = {
    'um_fees': 'USDT 永续普通用户费率',
    'um_brackets': 'USDT 永续标准保证金档位',
    'pm_collateral': '普通 PM 抵押资产与折扣表',
    'pm_identities': '抵押资产链与合约身份',
    'pm_indices': 'PM 资产美元指数价格',
    'pm_interest': 'USDT 负余额日利率',
    'pm_negative_limit': 'USDT 最大负余额',
}


def snapshot(kind, source, raw, values, captured_ms, valid_until_ms, *, effective_ms=None, method='anonymous_get'):
    row = {'schema':1, 'kind':kind, 'source':source, 'method':method,
           'captured_ms':captured_ms, 'effective_ms':effective_ms if effective_ms is not None else captured_ms,
           'valid_until_ms':valid_until_ms, 'raw':raw, 'raw_hash':digest(raw), 'values':values}
    row['version'] = digest(row)
    return row


def validate(row, now, historical=False):
    try:
        kind = row['kind']
        url = urlsplit(row['source'])
        if (kind not in KINDS or row['schema'] != 1 or url.scheme != 'https'
            or url.hostname not in ('www.binance.com', 'developers.binance.com', 'fapi.binance.com')
            or url.username or url.password or url.port not in (None,443)
            or row['method'] not in ('anonymous_get','public_page_observation')
            or any(x in url.path for x in ('/private/','/papi/','/sapi/','/square/'))
            or any(x in url.query.lower() for x in ('signature=', 'apikey=', 'api_key='))):
            raise ValueError('not an anonymous official source')
        if row['version'] != digest({k:v for k,v in row.items() if k!='version'}) or row['raw_hash'] != digest(row['raw']):
            raise Problem('PUBLIC_RULE_HASH_MISMATCH',503,kind=kind)
        if not isinstance(row['captured_ms'],int) or not row['effective_ms'] <= row['captured_ms'] < row['valid_until_ms']:
            raise ValueError('invalid validity window')
        if row['captured_ms'] > now+1000 or row['effective_ms'] > now:
            raise Problem('PUBLIC_RULE_NOT_EFFECTIVE',503,kind=kind)
        if not historical and now >= row['valid_until_ms']:
            raise Problem('PUBLIC_RULE_EXPIRED',503,kind=kind)
        values = row['values']
        if kind == 'um_fees':
            if values['vip_level'] != 0 or values['quote_asset'] != 'USDT' or values['bnb_discount']:
                raise ValueError('wrong course fee scope')
            if not 0 <= dec(values['taker']) < 1 or not 0 <= dec(values['maker']) < 1:
                raise ValueError('invalid fee')
        elif kind == 'um_brackets':
            from .pm import maintenance
            symbols=set()
            if not isinstance(values,list) or not values: raise ValueError('empty brackets')
            for product in values:
                if product['symbol'] in symbols or not product['brackets']: raise ValueError('duplicate/empty brackets')
                symbols.add(product['symbol'])
                if dec(str(product.get('notionalCoef','1'))) != 1: raise ValueError('account-adjusted brackets prohibited')
                for bracket in product['brackets']:
                    maintenance(dec(str(bracket['notionalFloor'])), product)
                maintenance(dec(str(product['brackets'][-1]['notionalCap'])),product)
        elif kind == 'pm_collateral':
            from .domain import collateral_value
            assets=set()
            for product in values:
                if product['asset'] in assets: raise ValueError('duplicate asset')
                assets.add(product['asset'])
                if not product['collateralInfo']: raise ValueError('empty collateral')
                collateral_value(dec(str(product['collateralInfo'][-1]['tierCap'])),product['collateralInfo'])
            if 'USDT' not in assets: raise ValueError('USDT missing')
        elif kind == 'pm_indices':
            for item in values:
                if dec(str(item['assetIndexPrice']))<=0 or not -1000 <= now-int(item['time']) <= 60000:
                    raise Problem('PM_INDEX_STALE',503,asset=item['asset'])
            if not values or len({r['asset'] for r in values})!=len(values): raise ValueError('invalid indices')
        elif kind == 'pm_identities':
            keys=set()
            for item in values:
                key=(item['chain_id'],item['contract_address'])
                if not all(key) or key in keys or item.get('verified') is not True: raise ValueError('unverified identity')
                if item['asset'] is not None and not isinstance(item['asset'],str): raise ValueError('invalid asset')
                keys.add(key)
        elif kind == 'pm_interest':
            dates=set()
            for item in values:
                if item['asset']!='USDT' or item['vip_level']!=0 or not 0<=dec(item['daily_rate'])<1:
                    raise ValueError('invalid interest')
                if item['effective_ms'] in dates or item['effective_ms']%86400000: raise ValueError('invalid interest date')
                dates.add(item['effective_ms'])
            if not values: raise ValueError('empty interest history')
        elif kind == 'pm_negative_limit':
            if values['asset']!='USDT' or dec(values['maximum_negative'])<=0:
                raise ValueError('invalid negative limit')
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise Problem('PUBLIC_RULE_INVALID',503,kind=row.get('kind','unknown')) from exc
    return row


class PublicRules:
    def __init__(self, directory=None, manifest=None, course=None):
        self.directory=Path(directory or os.environ.get('PAPER_PUBLIC_RULES_DIR') or 'data/public-rules')
        self.manifest=Path(manifest or DEFAULT)
        # Explicit store/manifest arguments keep the strict snapshot API available
        # for diagnostics and isolated tests. Live defaults to the pinned course.
        self.course_path=Path(course or os.environ.get('PAPER_COURSE_PM') or DEFAULT_COURSE) if course is not False and (course or directory is None and manifest is None) else None
        self.course=None
        self.course_cache={}
        self.course_symbols={}
        self.last_index=None
        if self.course_path and self.course_path.exists():
            try:
                self.course=json.loads(self.course_path.read_text('utf-8'))
                if self.course['version']!=digest({k:v for k,v in self.course.items() if k!='version'}):
                    raise ValueError('course hash mismatch')
                if self.course['schema']!='course-pm-v1' or self.course['mode']!='fixed_shared_rules':
                    raise ValueError('unsupported course model')
                profiles=self.course['profiles']
                if not profiles or [p['effective_ms'] for p in profiles]!=sorted({p['effective_ms'] for p in profiles}):
                    raise ValueError('invalid profile timeline')
            except (OSError,ValueError,KeyError,TypeError) as exc:
                raise Problem('COURSE_PM_PROFILE_INVALID',503) from exc

    def profile(self, at=None):
        at=now_ms() if at is None else at
        if not self.course:return None
        applicable=[p for p in self.course['profiles'] if p['effective_ms']<=at]
        if not applicable:raise Problem('COURSE_PM_NOT_EFFECTIVE',503)
        return applicable[-1]

    def pinned(self, kind, profile, now):
        version=profile['snapshots'].get(kind)
        if not version:raise Problem('PUBLIC_RULE_MISSING',503,kind=kind)
        if not isinstance(version,str) or len(version)!=64 or any(c not in '0123456789abcdef' for c in version):
            raise Problem('COURSE_PM_PROFILE_INVALID',503)
        if version not in self.course_cache:
            try:
                row=json.loads((self.course_path.parent/'course-pm-snapshots'/(version+'.json')).read_text('utf-8'))
                if row['kind']!=kind or row['version']!=version:raise ValueError('wrong pinned version')
                validate(row,now,historical=True)
                self.course_cache[version]=row
            except (OSError,ValueError,KeyError,TypeError) as exc:
                raise Problem('COURSE_PM_SNAPSHOT_INVALID',503,kind=kind) from exc
        return deepcopy(self.course_cache[version])

    def get(self, kind, now=None, historical=False):
        if kind not in KINDS: raise Problem('PUBLIC_RULE_UNKNOWN',400)
        now=now_ms() if now is None else now
        if self.course and kind!='pm_indices':
            return self.pinned(kind,self.profile(now),now)
        try:
            pointer=self.directory/(kind+'.json')
            if pointer.exists():
                version=json.loads(pointer.read_text('utf-8'))['version']
                if len(version)!=64 or any(c not in '0123456789abcdef' for c in version): raise ValueError('invalid version')
                row=json.loads((self.directory/'snapshots'/(version+'.json')).read_text('utf-8'))
                if row.get('version')!=version or row.get('kind')!=kind: raise ValueError('invalid pointer')
            else:
                row=json.loads(self.manifest.read_text('utf-8'))['snapshots'].get(kind)
            if row is None: raise Problem('PUBLIC_RULE_MISSING',503,kind=kind)
            return deepcopy(validate(row,now,historical))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise Problem('PUBLIC_RULE_STORE_INVALID',503,kind=kind) from exc

    def install(self, row, now=None):
        validate(row,now_ms() if now is None else now)
        folder=self.directory/'snapshots'; folder.mkdir(parents=True,exist_ok=True)
        path=folder/(row['version']+'.json')
        data=canonical(row)
        try:
            with path.open('x',encoding='utf-8') as out:
                out.write(data);out.flush();os.fsync(out.fileno())
        except FileExistsError:
            if path.read_text('utf-8')!=data: raise Problem('PUBLIC_RULE_HASH_MISMATCH',503,kind=row['kind'])
        pending=self.directory/(row['kind']+'.'+secrets.token_hex(8)+'.tmp')
        with pending.open('x',encoding='utf-8') as out:
            out.write(json.dumps({'version':row['version']}));out.flush();os.fsync(out.fileno())
        os.replace(pending,self.directory/(row['kind']+'.json'))
        return row['version']

    def status(self, now=None):
        now=now_ms() if now is None else now
        items=[]
        profile=self.profile(now) if self.course else None
        for kind,title in KINDS.items():
            if profile and kind=='pm_indices':
                items.append({'kind':kind,'title':title,'status':'live','source':PM_INDEX_URL,
                              'detail':'执行与风险检查时读取公开美元指数；价格不冻结',**(self.last_index or {})})
                continue
            try:
                row=self.get(kind,now)
                items.append({'kind':kind,'title':title,'status':'verified',**{k:row[k] for k in
                    ('source','captured_ms','effective_ms','valid_until_ms','version','method')},
                    'entries':len(row['values']) if isinstance(row['values'],list) else 1})
                if profile:
                    items[-1].update(status='course_fixed',valid_until_ms=None,profile_id=profile['id'])
                    if kind=='pm_interest':items[-1]['detail']='固定日利率 '+str(dec(row['values'][0]['daily_rate'])*100)+'%；免息 '+profile['policy']['interest_free_usdt']+' USDT'
                    elif kind=='pm_negative_limit':items[-1]['detail']='最大负余额 '+row['values']['maximum_negative']+' USDT'
                    elif kind=='um_fees':items[-1]['detail']='普通用户市价手续费 '+str(dec(row['values']['taker'])*100)+'%；无 BNB 折扣；课程类型 '+', '.join(profile['policy'].get('um_fee_underlying_types',['COIN']))
            except Problem as exc:
                items.append({'kind':kind,'title':title,'status':'unavailable','reason':exc.code})
        return {'architecture':'public_market_official_rules_local_ledger','exchange_credentials_required':False,
                'account_tier':'regular_user_no_BNB_discount','items':items,
                'course_profile':{'id':profile['id'],'version':self.course['version'],'effective_ms':profile['effective_ms'],
                                  'mode':'fixed_shared_rules','policy':profile['policy']} if profile else None}

    def fee(self, instrument, now):
        row=self.get('um_fees',now)
        raw=instrument.get('raw_rules',{})
        profile=self.profile(now) if self.course else None
        # The official observation remains immutable. The course explicitly
        # applies its shared rate to these types; this is not an account quote.
        types=profile['policy'].get('um_fee_underlying_types',['COIN']) if profile else ['COIN']
        if (not isinstance(types,list) or not types or
            any(t not in ('COIN','INDEX','PREMARKET') for t in types)):
            raise Problem('COURSE_PM_FEE_SCOPE_INVALID',503)
        if (instrument.get('market')!='um' or not instrument['symbol'].endswith('USDT')
            or raw.get('underlyingType') not in types):
            raise Problem('PUBLIC_FEE_SCOPE_UNVERIFIED',503)
        return {'rate':row['values']['taker'],'charge':'quote','source':row['source'],
                'version':row['version'],'fetched_ms':row['captured_ms'],'raw':row,
                'account_tier':'regular_user_no_BNB_discount',
                **({'rule_mode':'fixed_course_shared_fee','profile_id':profile['id'],
                    'profile_version':self.course['version'],'underlying_type':raw.get('underlyingType'),
                    'course_underlying_types':types} if profile else {})}

    def interest(self, effective_ms):
        if self.course:
            profile=self.profile(effective_ms)
            row=self.pinned('pm_interest',profile,now_ms())
            return {'rate':row['values'][0]['daily_rate'],'free_threshold':profile['policy']['interest_free_usdt'],
                    'vip_level':0,'effective_ms':effective_ms,'source':row['source'],'version':row['version'],
                    'raw':row,'profile_id':profile['id'],'profile_effective_ms':profile['effective_ms'],
                    'rate_mode':'fixed_course_snapshot_not_historical_exchange_rate'}
        row=self.get('pm_interest',historical=True)
        values=[v for v in row['values'] if v['effective_ms']==effective_ms]
        if len(values)!=1: raise Problem('PM_PUBLIC_INTEREST_DATE_MISSING',503,effective_ms=effective_ms)
        return {'rate':values[0]['daily_rate'],'free_threshold':'1000','vip_level':0,
                'effective_ms':effective_ms,'source':row['source'],'version':row['version'],'raw':row,
                'threshold_source':'https://www.binance.com/en/support/faq/detail/c1df531bb7c44ea2a10919a74fd84f5e'}

    def refresh_brackets(self, source, now=None):
        if self.course:
            # Scheduled collection may not silently change the common classroom
            # parameters. A new official snapshot becomes a new course version.
            return self.get('um_brackets',now)['version']
        raw=source.get(BRACKETS_URL)
        captured=now_ms() if now is None else now
        try:
            values=[{'symbol':p['symbol'],'brackets':[
                {'bracket':b['bracketSeq'],'notionalFloor':str(b['bracketNotionalFloor']),
                 'notionalCap':str(b['bracketNotionalCap']),'maintMarginRatio':str(b['bracketMaintenanceMarginRate']),
                 'cum':str(b['cumFastMaintenanceAmount']),'initialLeverage':b['maxOpenPosLeverage']}
                for b in p['riskBrackets']]} for p in raw['brackets'] if p['symbol'].endswith('USDT')]
        except (KeyError,TypeError) as exc: raise Problem('PUBLIC_RULE_INVALID',503,kind='um_brackets') from exc
        row=snapshot('um_brackets',BRACKETS_URL,raw,values,captured,captured+86400000)
        return self.install(row,captured)

    def pm_context(self, instruments, evidence, now, source=None):
        from .pm import normalize_rules
        profile=self.profile(now) if self.course else None
        snapshots={k:self.get(k,now) for k in ('pm_collateral','um_brackets','pm_identities')}
        if profile:
            if source is None:raise Problem('PM_INDEX_SOURCE_REQUIRED',503)
            index_raw=source.get(PM_INDEX_URL)
            received=now_ms()
            values=[{'asset':r['name'],'assetIndexPrice':str(r['price']),'time':int(r['time'])} for r in index_raw]
            index_row=snapshot('pm_indices',PM_INDEX_URL,index_raw,values,received,received+60000)
            # Validate freshness for assets when consumed by risk(), since the
            # public table also contains suspended assets with old price times.
            if len({r['asset'] for r in values})!=len(values):raise Problem('PM_INDEX_DUPLICATE',503)
            snapshots['pm_indices']=index_row
            self.last_index={'captured_ms':received,'version':index_row['version'],'entries':len(values)}
        else:snapshots['pm_indices']=self.get('pm_indices',now)
        hashes={k:evidence.put({'kind':'official_public_rule','snapshot':r}) for k,r in snapshots.items()}
        identities={}
        evm={'56','1','8453','42161','146'}
        for ident,product in instruments.items():
            if product['market']!='alpha':continue
            identity=product.get('alpha_identity',{})
            chain,contract=identity.get('chain_id'),identity.get('contract_address')
            if not chain or not contract:continue
            def same(a,b):return a.lower()==b.lower() if chain in evm else a==b
            matches=[r for r in snapshots['pm_identities']['values'] if r['chain_id']==chain and same(r['contract_address'],contract)]
            if len(matches)==1:
                identities[ident]={'asset':matches[0]['asset'],'evidence_hash':hashes['pm_identities']}
            elif profile and profile['policy']['unlisted_collateral']=='zero_until_new_course_snapshot':
                identities[ident]={'asset':None,'evidence_hash':hashes['pm_identities'],'reason':'outside_fixed_course_collateral_list'}
        raw={'collateral':snapshots['pm_collateral']['values'],'asset_index':snapshots['pm_indices']['values'],
             'um_brackets':snapshots['um_brackets']['values'],'identities':identities,'rule_evidence':hashes}
        bundle=normalize_rules(raw,now)
        bundle['valid_until_ms']=now+60000 if profile else min(r['valid_until_ms'] for r in snapshots.values())
        bundle['rule_versions']={k:r['version'] for k,r in snapshots.items()}
        if profile:bundle.update(profile_id=profile['id'],profile_version=self.course['version'],profile_effective_ms=profile['effective_ms'])
        bundle['evidence_hash']=evidence.put({'kind':'pm_public_rule_bundle','assembled_ms':now,'raw':raw,
            **({k:bundle[k] for k in ('profile_id','profile_version','profile_effective_ms')} if profile else {})})
        return bundle

    def product_blockers(self, instrument):
        if not self.course:return []
        if instrument['market']=='um':
            version=self.profile()['snapshots']['um_brackets']
            if version not in self.course_symbols:
                self.course_symbols[version]={p['symbol'] for p in self.get('um_brackets')['values']}
            symbols=self.course_symbols[version]
            if instrument['symbol'] not in symbols:return ['PM_PRODUCT_OUTSIDE_COURSE_SNAPSHOT']
        return []
