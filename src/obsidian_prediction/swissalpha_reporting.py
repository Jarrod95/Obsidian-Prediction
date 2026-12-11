"""Read-only SwissAlpha Telegram report; never attaches to the parity account."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

BOT = 'polymarket_swissalpha_spreads'


def clean(text, limit=64):
    return ''.join(c if c.isprintable() else ' ' for c in str(text or ''))[:limit]


def report(command, args, parity_path):
    override = os.environ.get('SWISSALPHA_SPREADS_DB_PATH', '').strip()
    path = Path(override) if override else Path(parity_path).parent / 'swissalpha_spreads.sqlite3'
    if not path.is_file():
        return 'SwissAlpha Spreads: NOT AVAILABLE (paper journal not activated).'
    try:
        with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            def meta(key):
                r = db.execute('SELECT v FROM meta WHERE k=?', (key,)).fetchone()
                return r['v'] if r else None
            if not meta('experiment_id'):
                return 'SwissAlpha Spreads: NOT AVAILABLE (experiment not activated).'
            if meta('bot_id') != BOT:
                return 'SwissAlpha Spreads: NOT AVAILABLE (journal identity mismatch).'
            rows = lambda sql, p=(): db.execute(sql, p).fetchall()
            cash = meta('cash')
            initial_fx = meta('initial_fx_aud_per_usd')
            latest_fx = meta('fx_aud_per_usd')
            from decimal import Decimal
            D = Decimal
            reserved = sum((D(r['cost']) for r in rows("SELECT cost FROM positions WHERE status='OPEN'")), D(0))
            proxy = D(cash) + reserved
            initial = D(meta('initial_cash'))
            common = (f'SWISSALPHA SPREADS | {clean(meta("mode")).upper()} | A$5,000 initial\n'
                      f'Cash {cash} | locked cost {reserved}\n'
                      f'Cost proxy {proxy} ({proxy*D(initial_fx):.2f} AUD fixed initial FX)\n'
                      f'Realised {meta("realized")} | FX AUD/USD {latest_fx} dated {clean(meta("fx_date"))}\n'
                      'Marked equity N/A unless complete fresh bid-depth proven.\n')
            if command == 'account':
                return common
            if command in ('health', 'status'):
                last = meta('last_complete_scan_at')
                error = meta('last_error')
                checkpoint = meta('checkpoint')
                return (common + f'Last complete source scan: {clean(last)} | checkpoint {clean(checkpoint)}\n'
                        f'Last error {clean(error) or "none"} | process ownership NOT PROVEN BY DB.')
            if command == 'comparison':
                n = rows('SELECT COUNT(*) AS n FROM positions')[0]['n']
                return (common + f'Forward paper entries {n} | reference March 2026: '
                        '911 historical source-wallet fills; +43.45% hypothetical zero-increment '
                        'fixed-0.70 FX cost proxy, NOT an executable forecast.\n'
                        'Compare elapsed days/trades on the authenticated dashboard.')
            if command == 'positions':
                data = rows("SELECT event_key,shares,cost,entry_ts FROM positions WHERE status='OPEN' ORDER BY entry_ts DESC LIMIT 15")
                return common + 'OPEN POSITIONS (max 15)\n' + ('\n'.join(
                    f'{clean(r["event_key"],36)} | {clean(r["shares"],20)} shares | cost {r["cost"]}'
                    for r in data) or 'None; awaiting source signals.')
            if command in ('trades', 'settlements'):
                limit = args[0] if args else '10'
                if not limit.isdecimal() or not 1 <= int(limit) <= 20:
                    return 'Count must be between 1 and 20.'
                clause = "WHERE status='SETTLED'" if command == 'settlements' else ''
                data = rows(f'SELECT event_key,status,cost,pnl,source_price,vwap FROM positions {clause} ORDER BY entry_ts DESC LIMIT ?', (int(limit),))
                return common + command.upper() + '\n' + ('\n'.join(
                    f'{clean(r["event_key"],28)} | {r["status"]} | cost {r["cost"]} | '
                    f'P/L {r["pnl"] or "N/A"} | source {r["source_price"]} -> depth {r["vwap"]}'
                    for r in data) or 'No qualifying fills yet.')
            if command == 'pnl':
                settlements = rows("SELECT pnl FROM positions WHERE status='SETTLED'")
                wins = sum(D(r['pnl']) > 0 for r in settlements)
                losses = sum(D(r['pnl']) < 0 for r in settlements)
                return common + f'Settled {len(settlements)} | wins {wins} | losses {losses} | open pending redemption '+str(rows("SELECT COUNT(*) AS n FROM positions WHERE status='OPEN'")[0]['n'])
            if command == 'signals':
                limit = args[0] if args else '10'
                if not limit.isdecimal() or not 1 <= int(limit) <= 20:
                    return 'Count must be between 1 and 20.'
                data = rows('SELECT event_key,status,reason FROM decisions ORDER BY source_ts DESC LIMIT ?', (int(limit),))
                return common + 'FIRST-EVENT DECISIONS\n' + ('\n'.join(
                    f'{clean(r["event_key"],34)} | {clean(r["status"])} | {clean(r["reason"])}'
                    for r in data) or 'No eligible source signal yet.')
            if command == 'rejections':
                data = rows("SELECT reason,COUNT(*) AS n FROM decisions WHERE status='SKIPPED' GROUP BY reason ORDER BY n DESC LIMIT 15")
                return common + 'TERMINAL SKIPS\n' + ('\n'.join(
                    f'{clean(r["reason"])}: {r["n"]}' for r in data) or 'No terminal skips.')
            return 'SwissAlpha command not supported.'
    except (OSError, sqlite3.Error, ValueError, ArithmeticError, TypeError, json.JSONDecodeError):
        return 'SwissAlpha Spreads: NOT AVAILABLE (read-only journal verification failed).'
