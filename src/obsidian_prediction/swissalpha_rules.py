"""Immutable recovered SwissAlpha selector and conservative observed depth fills.

No trading client, orders, risk optimizer or historical payout access here.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN, InvalidOperation

D = Decimal
UTC = timezone.utc


class EvidenceError(ValueError):
    """Missing or inconsistent public evidence: refuse a synthetic paper fill."""


def dec(value):
    try:
        d = D(str(value))
        if not d.is_finite():
            raise ValueError('non-finite')
        return d
    except (TypeError, InvalidOperation, ValueError) as exc:
        raise EvidenceError('INVALID_DECIMAL') from exc


def ts(value):
    """Strict timestamp: seconds for source integers, timezone-aware for strings."""
    if type(value) is int and 0 < value < 100_000_000_000:
        return value
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if dt.tzinfo is not None:
                return int(dt.timestamp())
        except ValueError:
            pass
    raise EvidenceError('INVALID_TIMESTAMP')


def iso(epoch):
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace('+00:00', 'Z')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=False).encode()).hexdigest()


def fill_id(row, wallet):
    provider = row.get('id') or row.get('fill_id') or row.get('trade_id')
    if provider is not None:
        return 'provider:' + str(provider)
    return 'hash:' + digest({'wallet': wallet.lower(), 'row': row})


def canonical_event(slug, condition):
    if not isinstance(slug, str) or not slug:
        return str(condition), 'WEAK_EVENT_IDENTITY'
    match = re.match(r'^(.*-[0-9]{4}-[0-9]{2}-[0-9]{2})', slug)
    if match:
        return match.group(1), 'VERIFIED_SLUG'
    if slug.endswith('-more-markets'):
        base = slug[:-len('-more-markets')]
        return (base, 'VERIFIED_SLUG') if base else (str(condition), 'WEAK_EVENT_IDENTITY')
    return str(condition), 'WEAK_EVENT_IDENTITY'


def order_key(row):
    return (ts(row['timestamp']), str(row.get('token_id') or ''),
            str(row.get('transaction_hash') or ''), dec(row.get('price')),
            dec(row.get('size')))


def classify(row, market, info, rules, *, now):
    """Returns canonical event identity, evidence, kickoff and asset or raises EvidenceError."""
    if str(row.get('proxy_wallet', '')).lower() != rules['source_wallet'].lower():
        raise EvidenceError('WRONG_WALLET')
    if row.get('side') != 'BUY':
        raise EvidenceError('NOT_BUY')
    if dec(row.get('size')) < D('0.01') or not D('0') < dec(row.get('price')) <= 1:
        raise EvidenceError('INVALID_SOURCE_FILL')
    raw_slug = str(row.get('event_slug') or '')
    if raw_slug.split('-', 1)[0] not in rules['league_prefix_allowlist']:
        raise EvidenceError('NOT_SOCCER')
    condition = str(row.get('condition_id') or '')
    token = str(row.get('token_id') or '')
    if not condition or not token:
        raise EvidenceError('MISSING_IDENTITY')
    if str(market.get('conditionId') or '').lower() != condition.lower():
        raise EvidenceError('CONDITION_MISMATCH')
    mtype = market.get('sports_market_type') or market.get('sportsMarketType')
    determined_by = 'metadata' if mtype else 'slug_fallback'
    if mtype:
        if str(mtype).lower() != 'spreads':
            raise EvidenceError('NOT_SPREAD')
    elif not re.search(r'-(spread|handicap)-', str(row.get('slug') or '')):
        raise EvidenceError('NOT_SPREAD')
    kickoff_value = (market.get('game_start_time') or market.get('gameStartTime') or
                     market.get('event_start_time') or market.get('eventStartTime') or
                     info.get('gst'))
    if not kickoff_value:
        raise EvidenceError('MISSING_KICKOFF')
    kickoff = ts(kickoff_value)
    if ts(row.get('timestamp')) >= kickoff:
        raise EvidenceError('SOURCE_NOT_PREMATCH')
    if now >= kickoff:
        raise EvidenceError('NOT_PREMATCH')
    if market.get('acceptingOrders') is not True or market.get('closed') is True:
        raise EvidenceError('NOT_ACCEPTING_ORDERS')
    ids = market.get('clobTokenIds') or market.get('clob_token_ids')
    if isinstance(ids, str):
        try:
            ids = json.loads(ids)
        except ValueError as exc:
            raise EvidenceError('INVALID_TOKEN_LIST') from exc
    if not isinstance(ids, list) or token not in [str(x) for x in ids]:
        raise EvidenceError('TOKEN_NOT_IN_MARKET')
    outcomes = market.get('outcomes')
    if isinstance(outcomes, str):
        outcomes = json.loads(outcomes)
    if not isinstance(outcomes, list) or len(outcomes) != len(ids):
        raise EvidenceError('OUTCOME_MAPPING_UNVERIFIED')
    idx = [str(x) for x in ids].index(token)
    if row.get('outcome') is not None and str(row['outcome']) != str(outcomes[idx]):
        raise EvidenceError('OUTCOME_MISMATCH')
    info_tokens = info.get('t')
    matching = [v for v in (info_tokens or []) if isinstance(v, dict) and str(v.get('t')) == token]
    if len(matching) != 1 or str(matching[0].get('o')) != str(outcomes[idx]):
        raise EvidenceError('BOOK_TOKEN_MAPPING_UNVERIFIED')
    version = str(market.get('version') or '').lower()
    if version not in ('v1', 'v2'):
        raise EvidenceError('MARKET_VERSION_UNVERIFIED')
    if version == 'v2':
        # New position identifiers can differ from the CLOB book id. Without a
        # proven one-to-one mapping the only safe behaviour is observe-only.
        position_ids = market.get('positionIds') or market.get('position_ids')
        if isinstance(position_ids, str):
            position_ids = json.loads(position_ids)
        if not isinstance(position_ids, list) or len(position_ids) != len(ids):
            raise EvidenceError('V2_POSITION_MAPPING_UNVERIFIED')
    event, quality = canonical_event(raw_slug, condition)
    return {'event_key': event, 'quality': quality, 'condition_id': condition,
            'token_id': token, 'book_asset_id': token, 'version': version,
            'outcome': str(outcomes[idx]), 'outcome_index': idx,
            'start_ts': kickoff, 'type_source': determined_by}


@dataclass(frozen=True)
class Fill:
    shares: Decimal
    gross: Decimal
    fee: Decimal
    cost: Decimal
    vwap: Decimal
    effective_price: Decimal
    quote_ts: int
    evidence_hash: str


def fee_unit(price, info, market):
    """Official sports fee = shares * rate * p * (1-p); fail closed for other curves."""
    fd = info.get('fd')
    if fd is None:
        if market.get('feesEnabled') is False:
            return D(0)
        raise EvidenceError('FEE_EVIDENCE_MISSING')
    if not isinstance(fd, dict) or fd.get('to') is not True or dec(fd.get('e')) != 2:
        raise EvidenceError('FEE_CURVE_UNVERIFIED')
    rate = dec(fd.get('r'))
    if not 0 <= rate <= 1:
        raise EvidenceError('INVALID_FEE_RATE')
    return rate * price * (D(1) - price)


def walk_asks(book, info, market, budget, now, *, max_age=3):
    if not isinstance(book, dict):
        raise EvidenceError('INVALID_BOOK')
    raw_ts = book.get('timestamp')
    age_ts = dec(raw_ts)
    if age_ts > D('100000000000'):
        age_ts /= 1000
    if age_ts != age_ts.to_integral_value():
        raise EvidenceError('INVALID_BOOK_TIMESTAMP')
    quote_ts = int(age_ts)
    if quote_ts > now + 2 or now - quote_ts > max_age:
        raise EvidenceError('STALE_BOOK')
    tick = dec(info.get('mts'))
    min_size = max(D(5), dec(info.get('mos')))
    if tick <= 0 or tick >= 1:
        raise EvidenceError('INVALID_TICK')
    quantum = D('0.000001')  # conservative paper precision, never round upwards
    levels = book.get('asks')
    if not isinstance(levels, list) or not levels:
        raise EvidenceError('EMPTY_BOOK')
    prices = []
    for level in levels:
        if not isinstance(level, dict):
            raise EvidenceError('INVALID_BOOK_LEVEL')
        p, shares = dec(level.get('price')), dec(level.get('size'))
        if p <= 0 or p >= 1 or shares < 0 or p % tick != 0:
            raise EvidenceError('INVALID_BOOK_LEVEL')
        if shares > 0:
            prices.append((p, shares))
    prices.sort(key=lambda item: item[0])
    if not prices:
        raise EvidenceError('EMPTY_BOOK')
    remaining = dec(budget)
    if remaining <= 0:
        raise EvidenceError('NO_BUDGET')
    quantity = gross = fees = D(0)
    for price, capacity in prices:
        unit_fee = fee_unit(price, info, market)
        unit_cost = price + unit_fee
        qty = min(capacity, remaining / unit_cost).quantize(quantum, rounding=ROUND_DOWN)
        if qty <= 0:
            continue
        value = qty * price
        fee = qty * unit_fee
        gross += value
        fees += fee
        quantity += qty
        remaining -= value + fee
        if remaining < min(p + fee_unit(p, info, market) for p, _ in prices) * quantum:
            break
    if quantity < min_size:
        raise EvidenceError('MINIMUM_SIZE')
    if remaining >= min(p + fee_unit(p, info, market) for p, _ in prices) * quantum:
        raise EvidenceError('INSUFFICIENT_DEPTH')
    cost = gross + fees
    if cost > budget:
        raise EvidenceError('OVERSPENT_BUDGET')
    return Fill(quantity, gross, fees, cost, gross / quantity,
                cost / quantity, quote_ts, digest({'book': book, 'market': info}))


def verified_payout(resolution, index, expected_condition):
    """Only terminal exact binary payouts are released (void/fractional held)."""
    if not isinstance(resolution, dict) or str(resolution.get('condition_id') or resolution.get('conditionId') or '').lower() != expected_condition.lower():
        raise EvidenceError('RESOLUTION_CONDITION_UNVERIFIED')
    if str(resolution.get('status', '')).lower() not in ('resolved', 'final', 'settled'):
        raise EvidenceError('RESOLUTION_NOT_FINAL')
    if not (resolution.get('resolved_at') or resolution.get('resolvedAt')):
        raise EvidenceError('RESOLUTION_TIME_MISSING')
    if resolution.get('was_disputed') is True or resolution.get('wasDisputed') is True:
        raise EvidenceError('DISPUTE_UNVERIFIED')
    payouts = resolution.get('payouts')
    if not isinstance(payouts, list) or index >= len(payouts):
        raise EvidenceError('PAYOUT_MAPPING_UNVERIFIED')
    normalized = [dec(v) for v in payouts]
    # Data API v2 resolution payouts are in micro-collateral (1,000,000),
    # whereas archived research fixtures use per-share [1, 0]. Normalize
    # only unambiguous binary vectors with exactly one winning outcome.
    total = sum(normalized)
    if total not in (D(1), D(1000000)) or any(v not in (D(0), total) for v in normalized):
        raise EvidenceError('FRACTIONAL_VOID_UNVERIFIED')
    return normalized[index] / total, ts(resolution.get('resolved_at') or resolution['resolvedAt'])


def walk_bids(book, info, market, quantity, now, *, max_age=3):
    """Conservative complete-depth liquidation value; no guessed marks."""
    if not isinstance(book, dict):
        raise EvidenceError('INVALID_BOOK')
    timestamp = dec(book.get('timestamp'))
    if timestamp > D('100000000000'):
        timestamp /= 1000
    if timestamp != timestamp.to_integral_value() or int(timestamp) > now + 2 or now-int(timestamp) > max_age:
        raise EvidenceError('STALE_MARK')
    tick = dec(info.get('mts'))
    if tick <= 0 or tick >= 1:
        raise EvidenceError('INVALID_TICK')
    bids = book.get('bids')
    if not isinstance(bids, list) or not bids:
        raise EvidenceError('MISSING_BID_DEPTH')
    levels = []
    for level in bids:
        p, q = dec(level.get('price')), dec(level.get('size'))
        if p <= 0 or p >= 1 or q < 0 or p % tick != 0:
            raise EvidenceError('INVALID_BID_LEVEL')
        if q > 0:
            levels.append((p, q))
    remaining = dec(quantity)
    proceeds = D(0)
    for price, capacity in sorted(levels, reverse=True):
        used = min(remaining, capacity)
        proceeds += used * (price - fee_unit(price, info, market))
        remaining -= used
        if remaining <= 0:
            break
    if remaining > 0:
        raise EvidenceError('INCOMPLETE_BID_DEPTH')
    return proceeds
