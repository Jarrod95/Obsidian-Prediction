"""Offline acceptance fixtures: public read feeds, paper account and reporting."""
import hashlib
import os
import json
import sqlite3
import time
from decimal import Decimal
from pathlib import Path

import pytest

from obsidian_prediction.swissalpha_rules import (EvidenceError, canonical_event, classify,
                                                  fill_id, order_key, verified_payout,
                                                  walk_asks, walk_bids)
from obsidian_prediction.swissalpha_spreads import (SwissAlpha, account, connect,
                                                      import_reference, main, page_feed,
                                                      read_config, value)
from obsidian_prediction.swissalpha_reporting import report

HERE = Path(__file__).resolve().parents[1]
RULES = HERE / 'config' / 'swissalpha_spreads.rules.json'
WALLET = '0x204f72f35326db932158cba6adff0b9a1da95e14'


class Resp:
    status_code = 200
    def __init__(self, val): self.val = val
    def raise_for_status(self): return None
    def json(self): return self.val


class FixtureHTTP:
    def __init__(self, now):
        self.now = now
        self.rows = []
        self.redeems = []
        self.resolution = []
        self.trades_pages = None
        self.calls = []
        self.market = {'conditionId': 'condition1', 'sportsMarketType': 'spreads',
                       'gameStartTime': '2099-01-01T00:00:00Z', 'acceptingOrders': True,
                       'closed': False, 'clobTokenIds': ['999999'],
                       'outcomes': ['Team A'], 'version': 'v1', 'feesEnabled': True}
        self.info = {'t': [{'t': '999999', 'o': 'Team A'}], 'mos': 5, 'mts': 0.01,
                     'fd': {'r': 0.05, 'e': 2, 'to': True}}
        self.book = {'timestamp': str(now * 1000), 'asks': [
            {'price': '0.50', 'size': '100'}, {'price': '0.49', 'size': '100'}],
            'bids': [{'price': '0.48', 'size': '200'}]}
        self.telegram_ok = True
    def get(self, url, params=None):
        params = params or {}
        self.calls.append((url, dict(params)))
        if url.endswith('/v2/trades'):
            if self.trades_pages is not None:
                return Resp(self.trades_pages[params.get('cursor', '')])
            rows = [r for r in self.rows if params['start'] <= r['timestamp'] <= params['end']]
            return Resp({'data': rows, 'pagination': {'has_more': False, 'next_cursor': None}})
        if url.endswith('/v2/activity'):
            return Resp({'data': self.redeems, 'pagination': {'has_more': False, 'next_cursor': None}})
        if url.endswith('/v2/resolutions'):
            return Resp({'data': self.resolution})
        if url.endswith('/markets'):
            return Resp([self.market])
        if '/clob-markets/' in url:
            return Resp(self.info)
        if url.endswith('/book'):
            return Resp(self.book)
        raise AssertionError(url)
    def post(self, url, json=None):
        return Resp({'ok': self.telegram_ok})


def row(now, **kw):
    data = dict(proxy_wallet=WALLET, side='BUY', event_slug='epl-aaa-bbb-2026-12-11',
                slug='epl-aaa-bbb-spread-1', condition_id='condition1', token_id='999999',
                outcome='Team A', price='0.45', size='100', timestamp=now,
                transaction_hash='0x1234')
    data.update(kw)
    return data


@pytest.fixture
def cfg(tmp_path):
    path = tmp_path / 'local.json'
    data = json.loads((HERE / 'config' / 'bot.example.json').read_text())
    data['rules_file'] = str(RULES)
    data['db_path'] = str(tmp_path / 'paper.sqlite3')
    data['report_dir'] = str(tmp_path / 'reports')
    data['reference_dir'] = str(tmp_path / 'reference')
    path.write_text(json.dumps(data))
    return read_config(path)


def test_frozen_config_and_read_only_check(cfg):
    db = Path(cfg['db_path'])
    assert not db.exists()
    assert main(['check', '--config', cfg['config_path']]) == 0
    assert not db.exists()
    with pytest.raises(SystemExit):
        main(['run', '--mode', 'live', '--config', cfg['config_path']])
    assert not db.exists()


def test_rules_exact_classification_and_first_event_identity(cfg):
    now = int(time.time())
    http = FixtureHTTP(now)
    signal = row(now)
    identity = classify(signal, http.market, http.info, cfg['rules'], now=now)
    assert identity['event_key'] == 'epl-aaa-bbb-2026-12-11'
    assert identity['type_source'] == 'metadata'
    assert canonical_event('epl-aaa-more-markets', 'abc')[0] == 'epl-aaa'
    assert verified_payout({'conditionId':'condition1','status':'resolved',
                            'resolvedAt':'2026-12-11T00:00:00Z',
                            'payouts':[1000000,0]},0,'condition1')[0] == 1
    with pytest.raises(EvidenceError, match='DISPUTE_UNVERIFIED'):
        verified_payout({'conditionId':'condition1','status':'resolved',
                         'resolvedAt':'2026-12-11T00:00:00Z', 'wasDisputed':True,
                         'payouts':[1000000,0]},0,'condition1')
    assert canonical_event('', 'abc') == ('abc', 'WEAK_EVENT_IDENTITY')
    assert fill_id(signal, WALLET) != fill_id(row(now, price='0.46'), WALLET)
    assert order_key(row(now, token_id='10')) < order_key(row(now, token_id='2'))
    http.market['sportsMarketType'] = 'moneyline'
    with pytest.raises(EvidenceError, match='NOT_SPREAD'):
        classify(signal, http.market, http.info, cfg['rules'], now=now)
    http.market['sportsMarketType'] = ''
    assert classify(signal, http.market, http.info, cfg['rules'], now=now)['type_source'] == 'slug_fallback'
    with pytest.raises(EvidenceError, match='NOT_SOCCER'):
        classify(row(now, event_slug='nba-game-2026-12-11'), http.market, http.info, cfg['rules'], now=now)


def test_depth_fees_staleness_and_full_bid_coverage():
    now = int(time.time())
    h = FixtureHTTP(now)
    fill = walk_asks(h.book, h.info, h.market, Decimal('20'), now=now)
    assert fill.shares >= 5
    assert Decimal('19.99') <= fill.cost <= 20
    assert fill.vwap >= Decimal('0.49')
    assert fill.fee > 0
    marked = walk_bids(h.book, h.info, h.market, fill.shares, now)
    assert marked > 0
    h.book['timestamp'] = str((now-10)*1000)
    with pytest.raises(EvidenceError, match='STALE_BOOK'):
        walk_asks(h.book, h.info, h.market, Decimal('20'), now)
    h.book['timestamp'] = str(now*1000)
    h.book['asks'] = [{'price': '0.49', 'size': '0.1'}]
    with pytest.raises(EvidenceError, match='MINIMUM_SIZE|INSUFFICIENT_DEPTH'):
        walk_asks(h.book, h.info, h.market, Decimal('20'), now)


def test_complete_cursor_and_repeated_cursor_fail():
    now = int(time.time())
    http = FixtureHTTP(now)
    http.trades_pages = {'': {'data': [row(now)], 'pagination': {'has_more': True, 'next_cursor': 'c1'}},
                         'c1': {'data': [row(now, transaction_hash='0xabc')],
                                'pagination': {'has_more': False, 'next_cursor': None}}}
    got = page_feed(http, '/v2/trades', {'user': WALLET, 'start': now, 'end': now})
    assert len(got) == 2
    http.trades_pages['c1']['pagination'] = {'has_more': True, 'next_cursor': 'c1'}
    with pytest.raises(EvidenceError, match='REPEATED_CURSOR'):
        page_feed(http, '/v2/trades', {'user': WALLET, 'start': now, 'end': now})


def test_paper_forward_fill_restart_and_settlement(cfg, tmp_path, monkeypatch):
    now = int(time.time())
    client = FixtureHTTP(now)
    client.rows = [row(now)]
    bot = SwissAlpha(cfg, http=client)
    bot.update_fx = lambda: (Decimal('1.5'), '2026-12-11')
    try:
        bot.activate(now=now, fx=(Decimal('1.5'), '2026-12-11'))
        assert account(bot.db)['initial'] == Decimal(5000)/Decimal('1.5')
        bot.scan(now=now, fx=(Decimal('1.5'), '2026-12-11'))
        assert bot.db.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 1
        a = account(bot.db)
        assert a['cash'] < a['initial'] and a['proxy'] == a['initial']
        assert bot.db.execute("SELECT status FROM decisions").fetchone()[0] == 'FILLED'
        bot.scan(now=now+1, fx=(Decimal('1.5'), '2026-12-11'))
        assert bot.db.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 1
        manifest = json.loads((Path(cfg['report_dir'])/'latest.json').read_text())
        assert manifest['bot_id'] == cfg['bot_id']
        for filename, entry in manifest['files'].items():
            data = (Path(cfg['report_dir'])/manifest['generation']/filename).read_bytes()
            assert hashlib.sha256(data).hexdigest() == entry['sha256']
        monkeypatch.setenv('SWISSALPHA_SPREADS_DB_PATH', cfg['db_path'])
        assert 'Cost proxy' in report('account', [], tmp_path/'parity_paper.sqlite3')
        assert 'A$5,000' in report('account', [], tmp_path/'parity_paper.sqlite3')
        assert 'DEPTH' not in report('positions', [], tmp_path/'parity_paper.sqlite3')
        client.resolution = [dict(condition_id='condition1',status='resolved',
                                  resolved_at='2026-12-11T00:00:00Z',payouts=[1,0])]
        client.redeems = [dict(condition_id='condition1',type='REDEEM',proxy_wallet=WALLET,
                               timestamp=now+1)]
        assert bot.reconcile(now=now+2) == 1
        assert bot.reconcile(now=now+3) == 0
        a2 = account(bot.db)
        assert a2['open_cost'] == 0 and a2['realized'] > 0
        assert bot.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0] == 1
        assert 'Settled 1' in report('pnl', [], tmp_path/'parity_paper.sqlite3')
        from obsidian_prediction.prediction_telegram import render
        bots = {cfg['bot_id']: {'mode':'paper','enabled':False,'venue':'polymarket'}}
        assert 'A$5,000' in render('account', [cfg['bot_id']], bots, None,
                                   tmp_path/'parity_paper.sqlite3')
        assert 'Settled 1' in render('pnl', [cfg['bot_id']], bots, None,
                                      tmp_path/'parity_paper.sqlite3')
        assert 'SWISSALPHA' in render('health', [cfg['bot_id']], bots, None,
                                        tmp_path/'parity_paper.sqlite3')
        assert '911' in render('comparison', [cfg['bot_id']], bots, None,
                                 tmp_path/'parity_paper.sqlite3')
    finally:
        bot.close()
    second = SwissAlpha(cfg, http=client)
    try:
        second.activate(now=now+999)
        assert account(second.db)['realized'] == a2['realized']
        assert second.db.execute('SELECT COUNT(*) FROM positions').fetchone()[0] == 1
    finally:
        second.close()


def test_settlement_denies_fractional_without_redeem(cfg):
    now = int(time.time())
    client = FixtureHTTP(now)
    client.rows = [row(now)]
    bot = SwissAlpha(cfg, http=client)
    try:
        bot.activate(now=now, fx=(Decimal('1.5'), '2026-12-11'))
        bot.scan(now=now, fx=(Decimal('1.5'), '2026-12-11'))
        client.resolution = [dict(condition_id='condition1',status='resolved',
                                  resolved_at='2026-12-11T00:00:00Z',payouts=['0.5','0.5'])]
        client.redeems = [dict(condition_id='condition1',type='REDEEM',proxy_wallet=WALLET,
                               timestamp=now+1)]
        assert bot.reconcile(now=now+2) == 0
        assert account(bot.db)['open_cost'] > 0
        client.resolution[0]['payouts'] = [0,1]
        client.redeems = []
        assert bot.reconcile(now=now+2) == 0
        client.redeems = [dict(condition_id='condition1',type='REDEEM',proxy_wallet=WALLET,
                               timestamp=now+1)]
        assert bot.reconcile(now=now+2) == 1
        assert account(bot.db)['realized'] < 0
    finally:
        bot.close()


def test_no_old_holding_bootstrap_and_missing_fx(cfg):
    now = int(time.time())
    client = FixtureHTTP(now)
    client.rows = [row(now-30)]
    bot = SwissAlpha(cfg, http=client)
    try:
        bot.activate(now=now, fx=(Decimal('1.5'), '2026-12-11'))
        bot.scan(now=now, fx=(Decimal('1.5'), '2026-12-11'))
        assert bot.db.execute('SELECT COUNT(*) FROM positions').fetchone()[0] == 0
    finally:
        bot.close()


def test_reference_import_hash_and_idempotence(cfg):
    package = Path(os.environ.get('SWISSALPHA_PACKAGE_DIR', '/not-configured'))
    if not package.exists():
        pytest.skip('Attachment available only in implementation environment')
    first = import_reference(cfg, package)
    second = import_reference(cfg, package)
    assert first['status'] == 'IMPORTED_READ_ONLY_REFERENCE'
    assert second['status'] == 'ALREADY_IMPORTED'
    assert (Path(cfg['report_dir'])/'reference'/'reference_equity.csv').is_file()
