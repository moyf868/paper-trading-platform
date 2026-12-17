"""Anonymous public Binance inputs. No exchange account or trading credentials."""
import threading
import time
import os
import json
from math import ceil
from urllib.request import getproxies
import httpx
from .common import Problem, now_ms, digest, dec
from .domain import validate_book

ALPHA = "https://www.binance.com/bapi/defi/v1/public/alpha-trade/"
UM = "https://fapi.binance.com/fapi/v1/"


class Binance:
    synthetic = False
    def __init__(self, transport=None, proxy=None, public_rules=None):
        from .alpha_fees import AlphaFees, DEFAULT_RULES
        self.alpha_fees = AlphaFees(os.environ.get('PAPER_ALPHA_FEES') or DEFAULT_RULES)
        self.enabled_markets = tuple(os.environ.get('PAPER_MARKETS', 'alpha,um').split(','))
        if not self.enabled_markets or any(m not in ('alpha', 'um') for m in self.enabled_markets):
            raise Problem('INVALID_MARKET_SCOPE', 503)
        self.scoped_snapshots = True
        from .public_rules import PublicRules
        self.public_rules = public_rules or PublicRules()
        if self.public_rules.course:
            if self.public_rules.course['alpha_fee_version']!=self.alpha_fees.version:
                raise Problem('COURSE_ALPHA_FEE_VERSION_MISMATCH',503)
            self.alpha_fees.fixed_course=True
        # Honor the user's existing Windows/system proxy; never change its routing.
        proxy = proxy or os.environ.get('BINANCE_PROXY') or getproxies().get('https')
        self.client = httpx.Client(timeout=10, transport=transport, proxy=proxy if transport is None else None, follow_redirects=False)
        self.gate = threading.Lock()
        self.next_request = 0.0
        self.blocked_until = 0.0

    def pm_blockers(self):
        try:
            status=self.public_rules.status()
        except Problem as exc:return [exc.code]
        blockers=['PUBLIC_RULE_UNAVAILABLE:'+r['kind'] for r in status['items'] if r['status'] not in ('verified','course_fixed','live')]
        from .pm_runtime import load_policy
        try:
            load_policy(now_ms(),public_rules=self.public_rules)
        except Problem as exc:
            blockers.append(exc.code)
        # A generic enable flag is insufficient: the acceptance record must bind
        # the reviewed rules to this deployed engine version.
        if not self.public_rules.course:
            blockers.append('PM_END_TO_END_ACCEPTANCE_PENDING')
        return blockers

    def get(self, url, params=None):
        params = dict(params or {})
        from .public_rules import BRACKETS_URL, PM_INDEX_URL
        allowed={ALPHA+n for n in ('get-exchange-info','klines','fullDepth')}
        allowed.update(UM+n for n in ('exchangeInfo','klines','markPriceKlines','depth','premiumIndex','fundingRate'))
        allowed.update((BRACKETS_URL,PM_INDEX_URL,'https://www.binance.com/bapi/defi/v1/public/wallet-direct/buw/wallet/cex/alpha/all/token/list'))
        if url not in allowed or any(k.lower() in ('signature','apikey','api_key','timestamp','recvwindow') for k in params):
            raise Problem('NONPUBLIC_BINANCE_ENDPOINT_FORBIDDEN',503)
        # Single collector process; deliberately conservative until target-server rate tests.
        with self.gate:
            remaining = self.blocked_until - time.monotonic()
            if remaining > 0:
                raise Problem("BINANCE_RATE_LIMITED", 503, retry_after=ceil(remaining))
            time.sleep(max(0, self.next_request - time.monotonic()))
            self.next_request = time.monotonic() + .15
        try:
            # Do not retain upstream cookies: every request is anonymous, including
            # requests after a public website response happens to set a cookie.
            response = self.client.send(httpx.Request('GET',url,params=params))
        except httpx.HTTPError:
            raise Problem("BINANCE_NETWORK_UNAVAILABLE", 503) from None
        if response.status_code in (418, 429):
            try:
                pause = max(60, int(response.headers.get("Retry-After", "60")))
            except ValueError:
                pause = 60
            with self.gate:
                now = time.monotonic()
                self.blocked_until = max(self.blocked_until, now + pause)
                raise Problem("BINANCE_RATE_LIMITED", 503, retry_after=ceil(self.blocked_until - now))
        if response.status_code == 451:
            raise Problem('BINANCE_LOCATION_RESTRICTED', 503, upstream_status=451)
        if response.status_code != 200:
            if response.status_code == 400:
                try:
                    error = response.json()
                except ValueError:
                    error = None
                if isinstance(error, dict) and str(error.get("code")) == "-1021":
                    raise Problem("BINANCE_API_ERROR", 503, upstream_code="-1021")
            # Keep upstream details out of public errors.
            raise Problem("BINANCE_HTTP_ERROR", 503, upstream_status=response.status_code)
        try:
            # JSON numeric rates must not round-trip through binary floating point.
            data = json.loads(response.text, parse_float=str)
        except ValueError:
            raise Problem("BINANCE_INVALID_JSON", 503) from None
        if isinstance(data, dict) and "code" in data:
            if str(data["code"]) not in ("0", "000000"):
                raise Problem("BINANCE_API_ERROR", 503, upstream_code=str(data["code"]))
            return data.get("data", data)
        return data

    def exchange_info(self, market):
        if market not in ('alpha', 'um'):
            raise Problem('INVALID_MARKET')
        return self.get(ALPHA + 'get-exchange-info' if market == 'alpha' else UM + 'exchangeInfo')

    def normalize_universe(self, raw):
        instruments = {}
        for market, response in raw.items():
            for row in response["symbols"]:
                if row.get("quoteAsset") != "USDT" or row.get("status") != "TRADING":
                    continue
                if market == "um" and (row.get("contractType") != "PERPETUAL" or row.get("marginAsset") != "USDT"):
                    continue
                ident = f"BINANCE_ALPHA:{row['symbol']}:SPOT" if market == "alpha" else f"BINANCE_UM:{row['symbol']}:PERP"
                filters = {f["filterType"]: f for f in row["filters"]}
                lot = filters.get("MARKET_LOT_SIZE", {})
                if not lot or dec(lot.get("stepSize", "0")) == 0:
                    lot = filters.get("LOT_SIZE", {})
                if not lot or dec(lot.get("stepSize", "0")) <= 0:
                    raise Problem("MISSING_PRODUCT_RULE", 503, instrument_id=ident)
                notion = filters.get("MIN_NOTIONAL", filters.get("NOTIONAL", {}))
                instruments[ident] = {"id": ident, "market": market, "symbol": row["symbol"],
                    "base_asset": row["baseAsset"], "step": lot["stepSize"], "min_qty": lot["minQty"],
                    "max_qty": lot["maxQty"], "min_notional": notion.get("notional", notion.get("minNotional", "0")),
                    "raw_rules": row}
        if not instruments:
            raise Problem("INCOMPLETE_UNIVERSE", 503)
        return instruments

    def universe(self):
        raw = {market: self.exchange_info(market) for market in ('alpha', 'um')}
        instruments = self.normalize_universe(raw)
        if not all(any(i['market'] == market for i in instruments.values()) for market in ('alpha', 'um')):
            raise Problem('INCOMPLETE_UNIVERSE', 503)
        return instruments, raw

    def hourly_range(self, instrument, start, end):
        """Return only exchange-provided closed bars; leave missing hours missing."""
        if start % 3600000 or end % 3600000 or not 0 < end-start <= 499*3600000 or end > now_ms():
            raise Problem('INVALID_HOUR_RANGE')
        params = {'symbol': instrument['symbol'], 'interval': '1h', 'startTime': start,
                  'endTime': end-1, 'limit': (end-start)//3600000}
        url = ALPHA + 'klines' if instrument['market'] == 'alpha' else UM + 'klines'
        requested = now_ms()
        rows = self.get(url, params)
        marks = self.get(UM + 'markPriceKlines', params) if instrument['market'] == 'um' else []
        def checked(lines):
            result = {}
            if not isinstance(lines, list):
                raise Problem('INVALID_KLINE_RESPONSE', 503)
            for row in lines:
                if not isinstance(row, list) or len(row) < 12:
                    raise Problem('INVALID_KLINE_RESPONSE', 503)
                opened, closed = int(row[0]), int(row[6])
                if opened % 3600000 or not start <= opened < end or closed != opened+3599999 or opened in result:
                    raise Problem('INVALID_KLINE_TIME', 503)
                o, h, l, c = [dec(str(v)) for v in row[1:5]]
                if l <= 0 or l > min(o, c) or h < max(o, c) or dec(str(row[5])) < 0:
                    raise Problem('INVALID_KLINE_VALUES', 503)
                result[opened] = row
            return result
        trades, mark_rows = checked(rows), checked(marks)
        return {opened+3600000: {'trade_kline': row, 'endpoint': url, 'requested_ms': requested,
                    'received_ms': now_ms(), **({'mark_kline': mark_rows[opened], 'mark_endpoint': UM+'markPriceKlines'} if opened in mark_rows else {})}
                for opened, row in trades.items()}

    def book(self, instrument, *, limit=1000):
        is_alpha = instrument["market"] == "alpha"
        url = ALPHA + "fullDepth" if is_alpha else UM + "depth"
        requested = now_ms()
        raw = self.get(url, {"symbol": instrument["symbol"], "limit": limit})
        received = now_ms()
        if raw.get("symbol", instrument["symbol"]) != instrument["symbol"]:
            raise Problem("WRONG_BOOK_SYMBOL", 503)
        book = {"instrument_id": instrument["id"], "endpoint": url, "limit": limit,
                "requested_ms": requested, "received_ms": received, "source_ms": raw.get("T", raw.get("E")),
                "source_update_id": str(raw["lastUpdateId"]), "bids": raw["bids"], "asks": raw["asks"]}
        try:
            validate_book(book)
            # Alpha fullDepth T/E can lag by minutes. Keep them for evidence only.
            if received - requested > 5000 or (
                not is_alpha and book["source_ms"] is not None
                and not -1000 <= received - int(book["source_ms"]) <= 5000
            ):
                raise Problem("STALE_BOOK", 503)
        except Problem as exc:
            exc.rejected_book = book  # internal only; never placed into HTTP error details
            raise
        return book

    def hourly(self, instrument, cutoff):
        params = {"symbol": instrument["symbol"], "interval": "1h", "startTime": cutoff - 3600000, "endTime": cutoff - 1, "limit": 1}
        url = ALPHA + "klines" if instrument["market"] == "alpha" else UM + "klines"
        lines = self.get(url, params)
        if len(lines) != 1 or int(lines[0][0]) != cutoff - 3600000 or int(lines[0][6]) >= cutoff:
            raise Problem("MISSING_CLOSED_HOUR", 503, instrument_id=instrument["id"])
        out = {"trade_kline": lines[0], "endpoint": url}
        if instrument["market"] == "um":
            marks = self.get(UM + "markPriceKlines", params)
            if len(marks) != 1 or int(marks[0][0]) != cutoff - 3600000 or int(marks[0][6]) >= cutoff:
                raise Problem("MISSING_MARK_HOUR", 503)
            out["mark_kline"] = marks[0]
        return out

    def funding(self, instrument, start, end):
        out, cursor = [], start
        while cursor <= end:
            rows = self.get(UM + "fundingRate", {"symbol": instrument["symbol"], "startTime": cursor, "endTime": end, "limit": 1000})
            if not rows:
                break
            for row in rows:
                if not row.get("markPrice"):
                    raise Problem("FUNDING_MARK_MISSING", 503)
            out.extend(rows)
            nxt = max(int(row["fundingTime"]) for row in rows) + 1
            if nxt <= cursor:
                raise Problem("FUNDING_PAGINATION_INVALID", 503)
            cursor = nxt
            if len(rows) < 1000:
                break
        return out

    def um_fee(self, instrument):
        return self.public_rules.fee(instrument,now_ms())

    def fee(self, instrument):
        if instrument['market'] == 'um':
            return self.um_fee(instrument)
        return self.alpha_fees.resolve(instrument, now_ms())

    def mark_prices(self):
        rows = self.get(UM + 'premiumIndex')
        received = now_ms()
        return {'BINANCE_UM:'+r['symbol']+':PERP': {'price': str(r['markPrice']), 'time': int(r['time']),
                    'received_ms': received, 'source': UM+'premiumIndex'} for r in rows}

    def interest_rate(self, effective_ms):
        return self.public_rules.interest(effective_ms)

    def pm_context(self, instruments, evidence):
        return self.public_rules.pm_context(instruments,evidence,now_ms(),source=self), self.mark_prices()

    def alpha_observations(self):
        # A timestamped observation, not falsely described as historical on-chain 1h OHLC.
        return self.get("https://www.binance.com/bapi/defi/v1/public/wallet-direct/buw/wallet/cex/alpha/all/token/list")


class SandboxMarket:
    """Explicit synthetic test input, cannot be used with a live-mode database."""
    synthetic = True
    def __init__(self, clock=now_ms):
        self.clock = clock
        self.calls = []

    def book(self, instrument):
        self.calls.append(instrument["id"])
        alpha = instrument["market"] == "alpha"
        return {"instrument_id": instrument["id"], "endpoint": "fixture://synthetic-book", "limit": 3,
                "source_update_id": str(self.clock() // 1000), "requested_ms": self.clock(), "received_ms": self.clock(), "source_ms": self.clock(),
                "asks": [["10.01", "200"], ["10.02", "200"], ["10.05", "500"]] if alpha else [["100010", "0.1"], ["100020", "0.2"], ["100050", "1"]],
                "bids": [["9.99", "200"], ["9.98", "200"], ["9.95", "500"]] if alpha else [["99990", "0.1"], ["99980", "0.2"], ["99950", "1"]]}

    def fee(self, instrument):
        # No claim these are actual current fees; fixtures test nonzero / received-asset accounting.
        return {"rate": "0.001" if instrument["market"] == "alpha" else "0.0004",
                "charge": "received" if instrument["market"] == "alpha" else "quote",
                "source": "fixture://fee-calculation-tests-only", "version": "fixture-fee-v1"}


SANDBOX_INSTRUMENTS = {
    "BINANCE_ALPHA:ALPHA_TESTUSDT:SPOT": {"id": "BINANCE_ALPHA:ALPHA_TESTUSDT:SPOT", "market": "alpha", "symbol": "ALPHA_TESTUSDT", "base_asset": "TEST", "step": "0.01", "min_qty": "0.01", "max_qty": "1000000", "min_notional": "1"},
    "BINANCE_UM:BTCUSDT:PERP": {"id": "BINANCE_UM:BTCUSDT:PERP", "market": "um", "symbol": "BTCUSDT", "base_asset": "BTC", "step": "0.001", "min_qty": "0.001", "max_qty": "1000", "min_notional": "5"}}
