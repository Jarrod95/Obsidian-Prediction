"""SwissAlpha soccer spread public-wallet observer and one isolated paper journal.

Never authenticates with Polymarket or signs orders. All external reads are public.
The only exchange-like fills are observed-depth paper simulations.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import os
import shutil
import sqlite3
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import httpx

from .fleet_heartbeat import mark as heartbeat
from .fx import FXProvider
from .swissalpha_rules import (D, EvidenceError, canonical_event, classify, dec,
                               digest, fill_id, iso, order_key, ts, verified_payout,
                               walk_asks, walk_bids)

BOT = 'polymarket_swissalpha_spreads'
DATA = 'https://data-api.polymarket.com'
GAMMA = 'https://gamma-api.polymarket.com'
CLOB = 'https://clob.polymarket.com'
FIELDS = ('event_key', 'fill_id', 'condition_id', 'token_id', 'book_asset_id',
          'market_version', 'outcome', 'source_ts', 'entry_ts', 'start_ts',
          'source_price', 'vwap', 'shares', 'cost', 'fees', 'status', 'payout',
          'resolved_ts', 'redeem_ts', 'released_ts', 'pnl', 'evidence')


def json_text(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), default=str)


def read_config(path):
    """Read-only configuration validation, no network or directory creation."""
    path = Path(path).resolve()
    cfg = json.loads(path.read_text(encoding='utf-8-sig'))
    if cfg.get('bot_id') != BOT or cfg.get('mode') not in ('paper', 'observe'):
        raise ValueError('Wrong bot or forbidden mode (paper/observe only)')
    if cfg.get('source_wallet', '').lower() != '0x204f72f35326db932158cba6adff0b9a1da95e14':
        raise ValueError('Source wallet differs from frozen strategy')
    if dec(cfg.get('initial_balance_aud')) != 5000:
        raise ValueError('Only A$5,000 starting capital is authorized')
    for name in ('rules_file', 'db_path', 'reference_dir', 'report_dir'):
        if not isinstance(cfg.get(name), str) or not cfg[name].strip():
            raise ValueError(f'Missing {name}')
    # Resolve relative paths against repository working directory used by the CLI.
    for name in ('rules_file', 'db_path', 'reference_dir', 'report_dir'):
        cfg[name] = str(Path(cfg[name]).resolve())
    rules_bytes = Path(cfg['rules_file']).read_bytes()
    h = hashlib.sha256(rules_bytes).hexdigest()
    if h != cfg.get('rules_sha256'):
        raise ValueError('Frozen rules hash mismatch')
    rules = json.loads(rules_bytes)
    if (rules.get('bot_id') != BOT or rules.get('source_wallet') != cfg['source_wallet'] or
        str(rules.get('stake_fraction_cost_proxy')) != '0.005' or
        str(rules.get('minimum_research_shares')) != '5'):
        raise ValueError('Frozen strategy mismatch')
    for name in ('poll_seconds', 'overlap_seconds', 'max_signal_age_seconds',
                 'max_book_age_seconds', 'settlement_poll_seconds'):
        if cfg.get(name) != rules['operating_defaults'][name]:
            raise ValueError(f'Operating default {name} differs from frozen rules')
    cfg['rules'] = rules
    cfg['config_path'] = str(path)
    return cfg


def connect(cfg):
    path = Path(cfg['db_path'])
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, isolation_level=None, timeout=12)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA busy_timeout=12000')
    db.executescript('''
    CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS source_rows(
      fill_id TEXT PRIMARY KEY, event_key TEXT, source_ts INTEGER NOT NULL,
      observed_ts INTEGER NOT NULL, payload TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS source_event_idx ON source_rows(event_key,source_ts);
    CREATE TABLE IF NOT EXISTS filtered_rows(fill_id TEXT PRIMARY KEY, reason TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS decisions(
      event_key TEXT PRIMARY KEY, fill_id TEXT NOT NULL, source_ts INTEGER NOT NULL,
      decision_ts INTEGER NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL,
      metadata TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS positions(
      event_key TEXT PRIMARY KEY, fill_id TEXT UNIQUE NOT NULL,
      condition_id TEXT NOT NULL, token_id TEXT NOT NULL,
      book_asset_id TEXT NOT NULL, market_version TEXT NOT NULL,
      outcome TEXT NOT NULL, outcome_index INTEGER NOT NULL,
      source_ts INTEGER NOT NULL, entry_ts INTEGER NOT NULL, start_ts INTEGER NOT NULL,
      source_price TEXT NOT NULL, vwap TEXT NOT NULL, shares TEXT NOT NULL,
      cost TEXT NOT NULL, fees TEXT NOT NULL, status TEXT NOT NULL,
      payout TEXT, resolved_ts INTEGER, redeem_ts INTEGER, released_ts INTEGER,
      pnl TEXT, evidence TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS equity(
      sequence INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL,
      cash TEXT NOT NULL, open_cost TEXT NOT NULL, realized TEXT NOT NULL,
      proxy TEXT NOT NULL, peak TEXT NOT NULL, drawdown TEXT NOT NULL,
      fx_aud_per_usd TEXT, fx_date TEXT, mtm TEXT, mark_coverage TEXT);
    CREATE TABLE IF NOT EXISTS outbox(
      event_id TEXT PRIMARY KEY, text TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
      next_attempt INTEGER NOT NULL, delivered_ts INTEGER, last_error TEXT);
    ''')
    return db


def value(db, name, default=None):
    row = db.execute('SELECT v FROM meta WHERE k=?', (name,)).fetchone()
    return row['v'] if row else default


def put(db, name, v):
    db.execute('INSERT INTO meta(k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v',
               (name, str(v)))


def open_cost(db):
    return sum((dec(r['cost']) for r in db.execute(
        "SELECT cost FROM positions WHERE status='OPEN'")), D(0))


def account(db):
    cash = dec(value(db, 'cash'))
    locked = open_cost(db)
    initial = dec(value(db, 'initial_cash'))
    realized = dec(value(db, 'realized', '0'))
    if abs(cash + locked - initial - realized) > D('0.00000001'):
        raise ValueError('LEDGER_INVARIANT_BROKEN')
    return {'cash': cash, 'open_cost': locked, 'initial': initial,
            'realized': realized, 'proxy': cash + locked}


def snap(db, now, fx=None, marks=None):
    a = account(db)
    peak = max(dec(value(db, 'peak', '0')), a['proxy'])
    drawdown = (peak - a['proxy']) / peak if peak > 0 else D(0)
    put(db, 'peak', peak)
    current_rate, current_date = (fx or (value(db, 'fx_aud_per_usd'), value(db, 'fx_date')))
    mtm = None if marks is None else a['cash'] + sum(marks.values(), D(0))
    coverage = 'UNKNOWN' if marks is None else 'COMPLETE'
    db.execute('''INSERT INTO equity(ts,cash,open_cost,realized,proxy,peak,drawdown,
                  fx_aud_per_usd,fx_date,mtm,mark_coverage)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
               (now, *map(str, (a['cash'], a['open_cost'], a['realized'], a['proxy'],
                                  peak, drawdown)), str(current_rate) if current_rate else None,
                current_date, str(mtm) if mtm is not None else None, coverage))
    return a


def init_account(db, cfg, rate, obs_date, now):
    """Single immediate transaction fixes identity and actual dated initial FX."""
    db.execute('BEGIN IMMEDIATE')
    try:
        identity = {'bot_id': BOT, 'wallet': cfg['source_wallet'].lower(),
                    'mode': cfg['mode'], 'rules_sha256': cfg['rules_sha256'],
                    'initial_aud': '5000', 'schema_version': '1'}
        existing = value(db, 'experiment_id')
        for k, v in identity.items():
            if value(db, k, str(v)) != str(v):
                raise ValueError(f'Persistent experiment identity mismatch: {k}')
            put(db, k, v)
        if not existing:
            if rate is None or obs_date is None:
                raise ValueError('Fresh dated FX required for account activation')
            cash = D(5000) / dec(rate)  # FXProvider returns AUD per USD.
            experiment_id = digest([BOT, cfg['source_wallet'], cfg['rules_sha256'], now])
            for k, v in {'experiment_id': experiment_id, 'started_at': now,
                         'checkpoint': now - 1, 'cash': cash, 'initial_cash': cash,
                         'realized': '0', 'peak': cash,
                         'initial_fx_aud_per_usd': rate, 'initial_fx_date': obs_date,
                         'fx_aud_per_usd': rate, 'fx_date': obs_date}.items():
                put(db, k, v)
            snap(db, now, (rate, obs_date))
        db.commit()
    except BaseException:
        db.rollback()
        raise


def page_feed(http, path, params, *, max_pages=40):
    """Complete bounded v2 scan or fail without advancing any checkpoint."""
    result, cursor, visited = [], None, set()
    for _ in range(max_pages):
        query = dict(params)
        if cursor:
            query['cursor'] = cursor
        response = http.get(DATA + path, params=query)
        response.raise_for_status()
        envelope = response.json()
        if not isinstance(envelope, dict) or not isinstance(envelope.get('data'), list):
            raise EvidenceError('INVALID_V2_ENVELOPE')
        pagination = envelope.get('pagination')
        if not isinstance(pagination, dict) or type(pagination.get('has_more')) is not bool:
            raise EvidenceError('INVALID_CURSOR_ENVELOPE')
        result.extend(envelope['data'])
        next_cursor = pagination.get('next_cursor')
        if not pagination['has_more']:
            if next_cursor:
                raise EvidenceError('NONTERMINAL_CURSOR_CONFLICT')
            return result
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor in visited:
            raise EvidenceError('TRUNCATED_OR_REPEATED_CURSOR')
        visited.add(next_cursor)
        cursor = next_cursor
    raise EvidenceError('PAGE_LIMIT_EXCEEDED')


class SwissAlpha:
    def __init__(self, cfg, *, http=None, db=None):
        self.cfg = cfg
        self.db = db or connect(cfg)
        self.own_http = http is None
        self.http = http or httpx.Client(timeout=15, headers={'User-Agent': 'Obsidian-SwissAlpha-Paper/1'})
        self.fx = FXProvider(refresh_seconds=3600)
        self.fx_observation = None
        self.run_id = os.environ.get('OBSIDIAN_FLEET_RUN_ID', '')

    def close(self):
        if self.own_http:
            self.http.close()
        self.db.close()

    def request(self, url, params=None):
        resp = self.http.get(url, params=params)
        resp.raise_for_status()
        return resp.json()

    def update_fx(self):
        rate, date = asyncio.run(self.fx.latest())
        self.fx_observation = rate, date
        with self.db:
            put(self.db, 'fx_aud_per_usd', rate)
            put(self.db, 'fx_date', date)
        return rate, date

    def activate(self, *, now=None, fx=None):
        now = int(now or time.time())
        # Restart keeps the dated initial FX, regardless of provider outages.
        if value(self.db, 'experiment_id'):
            init_account(self.db, self.cfg, None, None, now)
        else:
            rate, date = fx or self.update_fx()
            init_account(self.db, self.cfg, rate, date, now)

    def source_window(self, now):
        started = int(value(self.db, 'started_at'))
        checkpoint = int(value(self.db, 'checkpoint', str(started-1)))
        start = max(started, checkpoint - self.cfg['overlap_seconds'])
        end = min(now, checkpoint + self.cfg['overlap_seconds'])
        if end < start:
            end = start
        params = {'user': self.cfg['source_wallet'], 'taker_only': 'false',
                  'filter_type': 'TOKENS', 'filter_amount': '0.01',
                  'start': start, 'end': end, 'limit': 500}
        return (start, end, page_feed(self.http, '/v2/trades', params))

    def ingest(self, now, start, end, rows):
        """Raw source and complete-window checkpoint commit together."""
        if not isinstance(rows, list):
            raise EvidenceError('INCOMPLETE_SOURCE')
        self.db.execute('BEGIN IMMEDIATE')
        try:
            for row in rows:
                if not isinstance(row, dict):
                    raise EvidenceError('INVALID_SOURCE_ROW')
                event_ts = ts(row.get('timestamp'))
                key = fill_id(row, self.cfg['source_wallet'])
                condition = str(row.get('condition_id') or '')
                event, _ = canonical_event(row.get('event_slug'), condition)
                self.db.execute('''INSERT OR IGNORE INTO source_rows
                     (fill_id,event_key,source_ts,observed_ts,payload) VALUES (?,?,?,?,?)''',
                     (key, event, event_ts, now, json_text(row)))
            put(self.db, 'checkpoint', end)
            put(self.db, 'last_complete_scan_at', now)
            put(self.db, 'last_error', '')
            if rows:
                put(self.db, 'last_source_trade_at', max(ts(r['timestamp']) for r in rows))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def candidates(self):
        # A pending first event stays pending until decision/age expiry, even on restart.
        pending = self.db.execute("SELECT event_key,fill_id FROM decisions WHERE status='PENDING'").fetchall()
        wanted = {r['fill_id'] for r in pending}
        queued = []
        for r in self.db.execute('SELECT * FROM source_rows ORDER BY source_ts,fill_id'):
            payload = json.loads(r['payload'])
            if payload.get('side') != 'BUY':
                continue
            if r['source_ts'] < int(value(self.db, 'started_at')):
                continue
            if self.db.execute('SELECT 1 FROM filtered_rows WHERE fill_id=?', (r['fill_id'],)).fetchone():
                continue
            if r['fill_id'] in wanted:
                queued.append((r, payload))
                continue
            prior = self.db.execute('''SELECT d.fill_id, s.payload AS selected_payload
                       FROM decisions d LEFT JOIN source_rows s ON s.fill_id=d.fill_id
                       WHERE d.event_key=?''', (r['event_key'],)).fetchone()
            if prior:
                # One-shot event. Persist a late-arriving earlier purchase for audit;
                # never recompute the winner or spend the second time on restart.
                if (prior['fill_id'] != r['fill_id'] and prior['selected_payload'] and
                        order_key(payload) < order_key(json.loads(prior['selected_payload']))):
                    with self.db:
                        self.db.execute('INSERT OR IGNORE INTO filtered_rows VALUES (?,?)',
                                        (r['fill_id'], 'LATE_SOURCE_EVENT'))
                continue
            queued.append((r, payload))
        queued.sort(key=lambda x: (order_key(x[1]), x[0]['event_key']))
        return queued

    def record_decision(self, row, status, reason, evidence=None, *, now=None, fill=None, identity=None):
        now = int(now or time.time())
        event = row['event_key']
        self.db.execute('BEGIN IMMEDIATE')
        try:
            existing = self.db.execute('SELECT fill_id,status FROM decisions WHERE event_key=?',
                                       (event,)).fetchone()
            if existing and (existing['fill_id'] != row['fill_id'] or existing['status'] != 'PENDING'):
                self.db.rollback()
                return False
            if existing:
                self.db.execute('''UPDATE decisions SET status=?,reason=?,decision_ts=?,metadata=?
                      WHERE event_key=?''', (status, reason, now, json_text(evidence or {}), event))
            else:
                self.db.execute('INSERT INTO decisions VALUES (?,?,?,?,?,?,?)',
                                (event, row['fill_id'], row['source_ts'], now, status, reason,
                                 json_text(evidence or {})))
            if fill is not None and self.cfg['mode'] == 'paper':
                a = account(self.db)
                if fill.cost > a['cash']:
                    raise EvidenceError('INSUFFICIENT_CASH')
                payload = json.loads(row['payload'])
                self.db.execute('''INSERT INTO positions(event_key,fill_id,condition_id,token_id,
                   book_asset_id,market_version,outcome,outcome_index,source_ts,entry_ts,start_ts,
                   source_price,vwap,shares,cost,fees,status,evidence)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (event, row['fill_id'], identity['condition_id'], identity['token_id'],
                    identity['book_asset_id'], identity['version'], identity['outcome'],
                    identity['outcome_index'], row['source_ts'], now, identity['start_ts'],
                    str(payload['price']), str(fill.vwap), str(fill.shares), str(fill.cost),
                    str(fill.fee), 'OPEN', json_text(evidence or {})))
                put(self.db, 'cash', a['cash'] - fill.cost)
            snap(self.db, now, self.fx_observation)
            self.db.commit()
            return True
        except BaseException:
            self.db.rollback()
            raise

    def metadata(self, condition):
        markets = self.request(GAMMA + '/markets', {'condition_id': condition, 'limit': 100})
        if not isinstance(markets, list):
            raise EvidenceError('MARKET_RESPONSE_INVALID')
        matches = [m for m in markets if str(m.get('conditionId') or '').lower() == condition.lower()]
        if len(matches) != 1:
            raise EvidenceError('AMBIGUOUS_MARKET')
        info = self.request(CLOB + '/clob-markets/' + condition)
        if not isinstance(info, dict):
            raise EvidenceError('CLOB_MARKET_INVALID')
        return matches[0], info

    def decide(self, row, signal, *, now):
        age = now - row['source_ts']
        if age > self.cfg['max_signal_age_seconds'] or age < -2:
            return self.record_decision(row, 'SKIPPED', 'STALE_OR_FUTURE_SIGNAL', now=now)
        if str(signal.get('proxy_wallet') or '').lower() != self.cfg['source_wallet'].lower():
            return self.record_decision(row, 'SKIPPED', 'WRONG_WALLET', now=now)
        if signal.get('event_slug', '').split('-', 1)[0] not in self.cfg['rules']['league_prefix_allowlist']:
            # Not a soccer event: retain raw trade, do not consume a soccer event.
            return False
        condition = str(signal.get('condition_id') or '')
        if not condition:
            return self.record_decision(row, 'SKIPPED', 'MISSING_CONDITION', now=now)
        evidence = {'source': signal, 'observed_at': row['observed_ts']}
        try:
            market, info = self.metadata(condition)
            evidence.update(market=market, info=info, metadata_received_ts=int(time.time()))
            identity = classify(signal, market, info, self.cfg['rules'], now=now)
            # Candidate and validated identity must match: no regrouped multi-line fills.
            if row['event_key'] != identity['event_key']:
                raise EvidenceError('CANONICAL_IDENTITY_CHANGED')
            evidence['identity'] = identity
            if identity['quality'] == 'WEAK_EVENT_IDENTITY':
                raise EvidenceError('WEAK_EVENT_IDENTITY_OBSERVE_ONLY')
            if self.cfg['mode'] == 'observe':
                return self.record_decision(row, 'OBSERVED', 'OBSERVE_MODE', evidence, now=now)
            if not self.fx_observation:
                raise EvidenceError('FX_UNAVAILABLE')
            a = account(self.db)
            stake = D('0.005') * a['proxy']
            if stake > a['cash']:
                raise EvidenceError('INSUFFICIENT_CASH')
            book = self.request(CLOB + '/book', {'token_id': identity['book_asset_id']})
            evidence.update(book=book, book_received_ts=int(time.time()),
                            stake_target=str(stake), source_price=str(signal['price']))
            fill = walk_asks(book, info, market, stake, int(time.time()),
                             max_age=self.cfg['max_book_age_seconds'])
            if int(time.time()) >= identity['start_ts'] or market.get('acceptingOrders') is not True:
                raise EvidenceError('NOT_PREMATCH_AT_FILL')
            evidence.update(fill={'shares': str(fill.shares), 'gross': str(fill.gross),
                                  'fee': str(fill.fee), 'cost': str(fill.cost),
                                  'vwap': str(fill.vwap), 'quote_ts': fill.quote_ts,
                                  'quote_hash': fill.evidence_hash,
                                  'slippage': str(fill.vwap - dec(signal['price']))},
                            fx={'aud_per_usd': str(self.fx_observation[0]),
                                'date': self.fx_observation[1]})
            return self.record_decision(row, 'FILLED', 'DEPTH_PAPER', evidence,
                                        now=int(time.time()), fill=fill, identity=identity)
        except (EvidenceError, ValueError, KeyError, TypeError) as exc:
            reason = str(exc)[:80]
            if reason in ('NOT_SPREAD', 'SOURCE_NOT_PREMATCH', 'NOT_SOCCER'):
                with self.db:
                    self.db.execute('INSERT OR IGNORE INTO filtered_rows VALUES (?,?)',
                                    (row['fill_id'], reason))
                return 'FILTERED'
            # Only absent/unavailable identity reads are transient; retain first signal.
            retry = reason in ('AMBIGUOUS_MARKET', 'MISSING_KICKOFF', 'MARKET_RESPONSE_INVALID',
                               'CLOB_MARKET_INVALID', 'OUTCOME_MAPPING_UNVERIFIED')
            if reason in ('FX_UNAVAILABLE', 'FEE_EVIDENCE_MISSING', 'MARKET_VERSION_UNVERIFIED',
                          'V2_POSITION_MAPPING_UNVERIFIED', 'FEE_CURVE_UNVERIFIED'):
                retry = True
            if now - row['source_ts'] >= self.cfg['max_signal_age_seconds']:
                retry = False
            status = 'PENDING' if retry else 'SKIPPED'
            self.record_decision(row, status, reason, evidence, now=now)
            if retry:
                self.alert('pending:' + reason, 'SwissAlpha data check pending: ' + reason)
            return status
        except (httpx.HTTPError, json.JSONDecodeError) as exc:
            self.record_decision(row, 'PENDING' if now-row['source_ts'] < self.cfg['max_signal_age_seconds'] else 'SKIPPED',
                                 'METADATA_HTTP_UNAVAILABLE', evidence, now=now)
            self.alert('metadata:http', 'SwissAlpha metadata HTTP error: ' + type(exc).__name__)
            return 'PENDING'

    def scan(self, *, now=None, fx=None):
        now = int(now or time.time())
        heartbeat(state='SCANNING', scan_started_at=iso(now), mode=self.cfg['mode'])
        try:
            if not value(self.db, 'experiment_id'):
                self.activate(now=now, fx=fx)
            try:
                self.fx_observation = fx or self.update_fx()
            except (ValueError, httpx.HTTPError, RuntimeError) as exc:
                self.fx_observation = None
                self.alert('fx:unavailable', 'SwissAlpha FX unavailable: ' + type(exc).__name__)
            start, end, source = self.source_window(now)
            self.ingest(now, start, end, source)
            for row, signal in self.candidates():
                existing = self.db.execute('SELECT fill_id,status FROM decisions WHERE event_key=?',
                                           (row['event_key'],)).fetchone()
                if existing and existing['fill_id'] != row['fill_id']:
                    continue
                self.decide(row, signal, now=now)
            # A source scan is successful only after complete pagination and durable ingest.
            marks = self.mark_positions(now=now)
            with self.db:
                snap(self.db, now, self.fx_observation, marks)
            self.export()
            lag = now - end
            heartbeat(state='IDLE' if lag == 0 else 'CATCHING_UP',
                      scan_complete_at=iso(now), last_scan_completed=iso(now),
                      idle_reason=('AWAITING_NEW_ELIGIBLE_SOURCE' if not self.db.execute(
                          'SELECT 1 FROM positions LIMIT 1').fetchone() else None),
                      last_error=None, checkpoint=end, source_lag_seconds=lag)
            return len(source)
        except Exception as exc:
            with self.db:
                put(self.db, 'last_error', type(exc).__name__)
            self.alert('scan:' + type(exc).__name__, 'SwissAlpha scan error: ' + type(exc).__name__)
            heartbeat(state='DEGRADED', last_error=type(exc).__name__)
            raise

    def mark_positions(self, *, now):
        positions = self.db.execute("SELECT * FROM positions WHERE status='OPEN'").fetchall()
        if not positions:
            return {}
        # Bounded mark work: no deceptive full MTM if coverage is incomplete.
        if len(positions) > 20:
            return None
        marks = {}
        for p in positions:
            try:
                market, info = self.metadata(p['condition_id'])
                book = self.request(CLOB + '/book', {'token_id': p['book_asset_id']})
                marks[p['event_key']] = walk_bids(book, info, market, dec(p['shares']),
                                                  int(time.time()),
                                                  max_age=self.cfg['max_book_age_seconds'])
            except (EvidenceError, ValueError, KeyError, TypeError, httpx.HTTPError):
                return None
        return marks

    def reconcile(self, *, now=None):
        now = int(now or time.time())
        positions = self.db.execute("SELECT * FROM positions WHERE status='OPEN'").fetchall()
        settled = 0
        for p in positions:
            try:
                resolution = self.request(DATA + '/v2/resolutions', {'condition': p['condition_id']})
                matches = resolution.get('data') if isinstance(resolution, dict) else None
                if not isinstance(matches, list) or len(matches) != 1:
                    continue
                payout, resolved_ts = verified_payout(matches[0], p['outcome_index'], p['condition_id'])
                events = page_feed(self.http, '/v2/activity',
                                   {'user': self.cfg['source_wallet'], 'type': 'REDEEM',
                                    'condition': p['condition_id'], 'start': p['entry_ts'],
                                    'end': now, 'sort_direction': 'ASC', 'limit': 500})
                redeems = [ts(e['timestamp']) for e in events if isinstance(e, dict) and
                           str(e.get('condition_id') or '').lower() == p['condition_id'].lower() and
                           str(e.get('type') or '').upper() == 'REDEEM' and
                           str(e.get('proxy_wallet') or '').lower() == self.cfg['source_wallet'].lower() and
                           ts(e['timestamp']) >= p['entry_ts']]
                if not redeems:
                    continue
                redemption = min(redeems)
                proceeds = dec(p['shares']) * payout
                pnl = proceeds - dec(p['cost'])
                self.db.execute('BEGIN IMMEDIATE')
                try:
                    changed = self.db.execute("""UPDATE positions SET status='SETTLED', payout=?,
                          resolved_ts=?,redeem_ts=?,released_ts=?,pnl=? WHERE event_key=? AND status='OPEN'""",
                          (str(payout), resolved_ts, redemption, now, str(pnl), p['event_key']))
                    if changed.rowcount != 1:
                        self.db.rollback()
                        continue
                    put(self.db, 'cash', dec(value(self.db, 'cash')) + proceeds)
                    put(self.db, 'realized', dec(value(self.db, 'realized')) + pnl)
                    self.enqueue('settle:' + p['event_key'],
                                 f'SwissAlpha PAPER settlement {p["event_key"][:60]}: '
                                 f'payout {payout}, realised {pnl} collateral. '
                                 'Source REDEEM and terminal payout verified.', now)
                    snap(self.db, now, self.fx_observation)
                    self.db.commit()
                    settled += 1
                except BaseException:
                    self.db.rollback()
                    raise
            except (httpx.HTTPError, EvidenceError, ValueError, KeyError, TypeError):
                # Unverifiable outcome or redemption always remains locked.
                continue
        if settled:
            self.export()
        return settled

    def enqueue(self, event_id, message, now):
        self.db.execute('INSERT OR IGNORE INTO outbox(event_id,text,next_attempt) VALUES (?,?,?)',
                        (event_id, message[:400], now))

    def alert(self, key, message):
        now = int(time.time())
        with self.db:
            # Error deduplication; one alert per issue, not one per 5-second scan.
            self.enqueue('error:' + key, message, now)

    def deliver(self, *, now=None):
        now = int(now or time.time())
        token = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
        chat = os.getenv('TELEGRAM_CHAT_ID', '').strip()
        if not token or not chat.lstrip('-').isdecimal():
            return 0
        sent = 0
        for row in self.db.execute('''SELECT * FROM outbox WHERE delivered_ts IS NULL
                    AND next_attempt<=? ORDER BY next_attempt LIMIT 10''', (now,)).fetchall():
            try:
                response = self.http.post('https://api.telegram.org/bot' + token + '/sendMessage',
                                          json={'chat_id': chat, 'text': row['text']})
                response.raise_for_status()
                if response.json().get('ok') is not True:
                    raise ValueError('Telegram response unacknowledged')
                with self.db:
                    self.db.execute('UPDATE outbox SET delivered_ts=?,attempts=attempts+1 WHERE event_id=?',
                                    (now, row['event_id']))
                sent += 1
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                with self.db:
                    attempts = row['attempts'] + 1
                    self.db.execute('''UPDATE outbox SET attempts=?,next_attempt=?,last_error=?
                        WHERE event_id=?''',
                        (attempts, now + min(3600, 30 * 2 ** min(attempts, 7)),
                         type(exc).__name__, row['event_id']))
        return sent

    def report(self):
        a = account(self.db)
        initfx = dec(value(self.db, 'initial_fx_aud_per_usd'))
        current = dec(value(self.db, 'fx_aud_per_usd', str(initfx)))
        decisions = Counter(dict(self.db.execute(
            'SELECT status,COUNT(*) FROM decisions GROUP BY status').fetchall()))
        positions = self.db.execute("SELECT * FROM positions WHERE status='OPEN'").fetchall()
        total_settled = self.db.execute("SELECT COUNT(*) FROM positions WHERE status='SETTLED'").fetchone()[0]
        last = value(self.db, 'last_complete_scan_at')
        latest = self.db.execute('SELECT ts,mtm,mark_coverage,drawdown FROM equity ORDER BY sequence DESC LIMIT 1').fetchone()
        now = int(time.time())
        return {'schema_version': 1, 'bot_id': BOT,
                'experiment_id': value(self.db, 'experiment_id'), 'mode': self.cfg['mode'],
                'rules_sha256': self.cfg['rules_sha256'],
                'code_sha': os.getenv('OBSIDIAN_BUILD_SHA', 'UNVERIFIED'),
                'run_id': self.run_id, 'started_at': iso(int(value(self.db, 'started_at'))),
                'exported_at': iso(now),
                'last_complete_scan_at': iso(int(last)) if last else None,
                'last_source_trade_at': iso(int(value(self.db, 'last_source_trade_at'))) if value(self.db, 'last_source_trade_at') else None,
                'source_checkpoint': int(value(self.db, 'checkpoint')),
                'idle_reason': 'AWAITING_NEW_ELIGIBLE_SOURCE' if not decisions else None,
                'last_error': value(self.db, 'last_error', ''),
                'source_wallet': self.cfg['source_wallet'],
                'collateral_symbol': 'USD_PARITY_ASSUMED', 'collateral_decimals': 6,
                'fx': {'aud_per_usd': str(current), 'date': value(self.db, 'fx_date'),
                       'initial_aud_per_usd': str(initfx),
                       'initial_date': value(self.db, 'initial_fx_date')},
                'account': {'initial_aud': '5000', 'initial_native': str(a['initial']),
                            'cash': str(a['cash']), 'locked_cost': str(a['open_cost']),
                            'realized_pnl': str(a['realized']), 'proxy_equity': str(a['proxy']),
                            'fixed_fx_aud': str(a['proxy'] * initfx),
                            'current_fx_aud': str(a['proxy'] * current),
                            'marked_equity': latest['mtm'] if latest and latest['mark_coverage'] == 'COMPLETE' and now-latest['ts'] <= self.cfg['max_book_age_seconds'] else None,
                            'marked_state': 'COMPLETE' if latest and latest['mark_coverage'] == 'COMPLETE' and now-latest['ts'] <= self.cfg['max_book_age_seconds'] else 'INCOMPLETE_OR_STALE_BID_DEPTH'},
                'coverage': {'complete_scan': bool(last), 'mark': latest['mark_coverage'] if latest else 'UNKNOWN',
                             'FX': 'DATED' if value(self.db, 'fx_date') else 'MISSING',
                             'quote': 'RECORDED_PER_FILL', 'metadata': 'RECORDED_PER_DECISION'},
                'decisions': dict(decisions), 'open_positions': len(positions),
                'settled_positions': total_settled,
                'oldest_open_age_seconds': max((now-p['entry_ts'] for p in positions),default=None),
                'proxy_drawdown': latest['drawdown'] if latest else None,
                'sampling': 'each complete source scan and each account movement'}

    def export(self):
        """Immutable generation and one atomic pointer; never combine generations."""
        root = Path(self.cfg['report_dir'])
        root.mkdir(parents=True, exist_ok=True)
        generation = uuid.uuid4().hex
        temp = root / ('.partial-' + generation)
        final = root / ('generation-' + generation)
        temp.mkdir()
        try:
            status = self.report()
            data = {'status.json': json_text(status).encode('utf-8')}
            tables = {'equity.csv': ('SELECT * FROM equity ORDER BY sequence', None),
                      'trades.csv': ('SELECT * FROM positions ORDER BY source_ts,event_key', None),
                      'decisions.csv': ('SELECT * FROM decisions ORDER BY source_ts,event_key', None)}
            for filename, (sql, _) in tables.items():
                import io
                stream = io.StringIO(newline='')
                result = self.db.execute(sql)
                writer = csv.writer(stream)
                writer.writerow([c[0] for c in result.description])
                writer.writerows([list(row) for row in result])
                data[filename] = stream.getvalue().encode('utf-8')
            reference = Path(self.cfg['reference_dir']) / 'data' / 'comparison_manifest.json'
            comparison = {'schema_version': 1, 'bot_id': BOT,
                          'forward': {'experiment_id': status['experiment_id'],
                                      'initial_aud': 5000,
                                      'proxy_equity_fixed_fx_aud': status['account']['fixed_fx_aud'],
                                      'filled': status['decisions'].get('FILLED', 0)},
                          'reference': json.loads(reference.read_text(encoding='utf-8')) if reference.is_file() else None,
                          'labels': {'historical': 'hypothetical wallet-fill cost proxy / fixed 0.70 USDC per AUD',
                                     'forward': 'observed-depth paper / dated initial or current AUD per USD'},
                          'limitations': ['No historical executable depth', 'No marked equity without fresh complete bids',
                                          'Different event cohorts; not a return forecast']}
            data['comparison.json'] = json_text(comparison).encode()
            hashes = {}
            for filename, content in data.items():
                (temp / filename).write_bytes(content)
                hashes[filename] = {'sha256': hashlib.sha256(content).hexdigest(),
                                    'bytes': len(content)}
            os.replace(temp, final)
            pointer = {'schema_version': 1, 'bot_id': BOT, 'generation': final.name,
                       'exported_at': status['exported_at'], 'files': hashes}
            ptr_temp = root / ('.latest-' + generation)
            ptr_temp.write_text(json_text(pointer), encoding='utf-8')
            os.replace(ptr_temp, root / 'latest.json')
            # Do not delete a generation that an in-flight authenticated reader may use.
            generations = sorted(root.glob('generation-*'), key=lambda p: p.stat().st_mtime)
            for old in generations[:-8]:
                shutil.rmtree(old, ignore_errors=True)
            return pointer
        finally:
            if temp.exists():
                shutil.rmtree(temp, ignore_errors=True)


def import_reference(cfg, package):
    """Once-only exact evidence copy; never touches or initialises the paper DB."""
    source = Path(package).resolve()
    manifest_path = source / 'PACKAGE_MANIFEST.json'
    if not manifest_path.is_file():
        raise ValueError('Missing original package manifest')
    expected = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    actual = cfg['rules_sha256']
    if hashlib.sha256((source / 'rules.json').read_bytes()).hexdigest() != actual:
        raise ValueError('Reference package rules mismatch')
    summary = json.loads((source / 'data' / 'selected_summary.json').read_text())
    if (summary.get('scenario') != cfg['rules']['reference_scenario'] or
        summary.get('trades') != 911 or
        abs(float(summary.get('ending_settled_equity_proxy_usdc', 0)) - 5020.681165572303) > 1e-6):
        raise ValueError('Golden reference mismatch')
    target = Path(cfg['reference_dir'])
    if target.exists():
        other = target / 'PACKAGE_MANIFEST.json'
        if other.is_file() and hashlib.sha256(other.read_bytes()).hexdigest() == expected:
            return {'status': 'ALREADY_IMPORTED', 'manifest_sha256': expected}
        raise ValueError('Reference directory already exists with different evidence')
    # Check every immutable archive object before trusting the package.
    full_manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    for entry in full_manifest.get('files', []):
        relative = Path(entry['path'])
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError('Unsafe manifest path')
        obj = source / relative
        if not obj.is_file() or obj.stat().st_size != entry['bytes'] or hashlib.sha256(obj.read_bytes()).hexdigest() != entry['sha256']:
            raise ValueError('Package manifest member mismatch: ' + str(relative))
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + '.partial-' + uuid.uuid4().hex)
    try:
        tmp.mkdir()
        shutil.copy2(manifest_path, tmp / manifest_path.name)
        shutil.copy2(source / 'rules.json', tmp / 'rules.json')
        shutil.copytree(source / 'data', tmp / 'data')
        shutil.copytree(source / 'research_source', tmp / 'research_source')
        for original in (source / 'data').rglob('*'):
            if original.is_file():
                duplicate = tmp / original.relative_to(source)
                if original.read_bytes() != duplicate.read_bytes():
                    raise ValueError('Copy mismatch')
        os.replace(tmp, target)
        # Dashboard receives immutable historical datasets under the same local
        # report directory, without any new HTTP service.
        report_reference = Path(cfg['report_dir']) / 'reference'
        if not report_reference.exists():
            report_reference.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(target / 'data', report_reference)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
    return {'status': 'IMPORTED_READ_ONLY_REFERENCE', 'manifest_sha256': expected,
            'trade_rows': 911, 'reference_dir': str(target)}


def parser():
    p = argparse.ArgumentParser(description='SwissAlpha soccer spread / public paper forward test')
    subs = p.add_subparsers(dest='action', required=True)
    for name in ('check', 'run', 'export', 'import-reference'):
        child = subs.add_parser(name)
        child.add_argument('--config', required=True)
        if name == 'run':
            child.add_argument('--mode', choices=('paper', 'observe'), required=True)
        if name == 'import-reference':
            child.add_argument('--package', required=True)
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    cfg = read_config(args.config)
    if args.action == 'check':
        # No new files, journals or paper account are created by check.
        print(json_text({'bot_id': BOT, 'mode': cfg['mode'], 'rules_sha256': cfg['rules_sha256'],
                         'registry_default_enabled': False, 'db_present': Path(cfg['db_path']).exists(),
                         'reference_present': Path(cfg['reference_dir']).exists(),
                         'source_live_checked': False, 'fx_live_checked': False,
                         'result': 'CONFIG_VALID_RUNTIME_NOT_CHECKED'}))
        return 0
    if args.action == 'import-reference':
        print(json_text(import_reference(cfg, args.package)))
        return 0
    if args.action == 'run' and args.mode != cfg['mode']:
        raise ValueError('Registry worker mode differs from config; refusing start')
    bot = SwissAlpha(cfg)
    try:
        if args.action == 'export':
            if not value(bot.db, 'experiment_id'):
                raise ValueError('Not yet activated; no synthetic starting equity export')
            print(json_text(bot.export()))
            return 0
        bot.activate()
        next_settle = 0
        while True:
            loop_start = time.monotonic()
            try:
                bot.scan()
            except (httpx.HTTPError, ValueError, RuntimeError) as exc:
                # A source outage does not suppress independent settlement and
                # durable error alert delivery. Scans mark themselves degraded.
                print('SwissAlpha scan degraded:', type(exc).__name__, flush=True)
            if time.monotonic() >= next_settle:
                try:
                    bot.reconcile()
                except (httpx.HTTPError, ValueError, RuntimeError) as exc:
                    bot.alert('reconcile:' + type(exc).__name__,
                              'SwissAlpha settlement scan degraded: ' + type(exc).__name__)
                next_settle = time.monotonic() + cfg['settlement_poll_seconds']
            try:
                bot.deliver()
            except (httpx.HTTPError, ValueError, RuntimeError) as exc:
                print('SwissAlpha Telegram send deferred:', type(exc).__name__, flush=True)
            time.sleep(max(0.2, cfg['poll_seconds'] - (time.monotonic()-loop_start)))
    except KeyboardInterrupt:
        heartbeat(state='STOPPED')
        return 0
    finally:
        bot.close()


if __name__ == '__main__':
    raise SystemExit(main())
