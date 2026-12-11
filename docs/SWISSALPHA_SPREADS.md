# SwissAlpha soccer spreads: isolated paper forward test

Source: operator's `Obsidian_Polymarket_Spreads_ChatGPT_Package_20261211.zip`. Frozen `spreads_prematch` rules are **not** the other copy bots' policies. The source wallet is `0x204f72f35326db932158cba6adff0b9a1da95e14`; rule SHA-256 is `832e8c26143f2e66fa0ffed636e861c5179b4c808ee310fdac232206e091482d`. No private keys, real orders, new Telegram polling process or new web service.

## Inputs and topology

The Prediction checkout (Python 3.12+) owns the worker, isolated SQLite WAL journal, export writer, and the *existing* allowlisted Telegram polling service. The Obsidian checkout hosts a read-only authenticated Flask page consuming **local atomic exports**, assuming both run on the same Windows VPS and a local directory is readable by the dashboard service. If actually on separate machines, do **not** mount speculative public endpoints or expose the SQLite journal; agree an approved local file-transfer arrangement before launch.

Operator supplies **only** the absolute Prediction checkout path, package extraction directory, both Python paths, report path (same physical directory to both processes), current build SHAs, existing Telegram service owner/token availability, and locally saved config. None are assumed from the supplied dated snapshots. The default bot is disabled. There are no new exchange credentials or extra Python packages. Existing free FX, fleet owner/heartbeat and Telegram authorization are reused.

Run from the **Prediction repository root** after reviewing both draft PRs:

```powershell
python -m pip install -e '.[telegram,dev]'
New-Item -ItemType Directory -Path config/local -Force | Out-Null
Copy-Item config/bot.example.json config/local/swissalpha_spreads.json
# Edit LOCAL json: absolute db_path, report_dir, reference_dir; keep the exact rule hash and paper mode.
python -m obsidian_prediction.swissalpha_spreads check --config config/local/swissalpha_spreads.json
python -m obsidian_prediction.swissalpha_spreads import-reference --config config/local/swissalpha_spreads.json --package 'C:\path\to\extracted\swissalpha_spreads_package'
python -m pytest tests/test_swissalpha_spreads.py tests/test_prediction_telegram.py tests/test_fleet_registry.py tests/test_fleet_lifecycle.py -q
python -m obsidian_prediction.fleet_lifecycle plan --bot polymarket_swissalpha_spreads
```

Reference import is idempotent for the *exact* archive and does not open the account. Keep source archive immutable. The original March 2026 research source recorded 911 trades, a 3,500 USDC hypothetical starting ledger, a 5,020.681165572303 USDC cost proxy ending after April runoff and **43.45%** hypothetical zero-increment fixed FX; no forward observations and no executable liquidity. The separate v2 evidence remains in `research_source/` and the supplementary data directory. Do not combine the cohorts. The source package evidence is dated 11 Dec 2026 and should not be interpreted as live market evidence.

## Launch, monitor, stop and rollback

1. Record the actual current main/deployment SHA in both repositories; make release backups; review old Prediction workers and owners; ensure only one Prediction Telegram poller is running.
2. Confirm the paper config, source schema, public fees/market-version and CLOB depth timestamps using a **fresh public live check on VPS**. The `check` command performs *configuration validation only* and explicitly marks `source_live_checked=false` and `fx_live_checked=false`. Do not treat it as a successful source/settlement smoke test. Empty eligible signals can legitimately remain idle.
3. Update only the new registry entry's `enabled` to `true` in the local deployment config; preserve all existing registry entries. Start **only** this worker:

```powershell
python -m obsidian_prediction.fleet_lifecycle start --bot polymarket_swissalpha_spreads
python -m obsidian_prediction.fleet_lifecycle status --bot polymarket_swissalpha_spreads
python -m obsidian_prediction.swissalpha_spreads export --config config/local/swissalpha_spreads.json
```

4. Confirm this bot's owned process run ID, complete-scan heartbeat, initial dated FX A$5,000 conversion, repeated-event dedup, quote/fee snapshots, and alert outbox. Set **Obsidian dashboard** `PREDICTION_REPORT_DIR` to the **same local directory** as `report_dir`. For a custom SQLite path set `SWISSALPHA_SPREADS_DB_PATH` for the *existing Prediction Telegram service* (must match config db_path). Reload/restart only those existing owners when their updated code needs it. Do **not** spawn a second Telegram poller or restart the whole platform. Test `/account polymarket_swissalpha_spreads`, `/positions polymarket_swissalpha_spreads`, `/trades polymarket_swissalpha_spreads`, `/pnl polymarket_swissalpha_spreads`, `/settlements polymarket_swissalpha_spreads`, `/rejections polymarket_swissalpha_spreads`, and `/comparison polymarket_swissalpha_spreads`. The page is `/predictions/swissalpha-spreads`.
5. To stop **only** this bot:

```powershell
python -m obsidian_prediction.fleet_lifecycle stop --bot polymarket_swissalpha_spreads
python -m obsidian_prediction.fleet_lifecycle status --bot polymarket_swissalpha_spreads
```

Disable the new registry entry before rolling back files to the recorded SHAs; keep the immutable reference and **back up the new journal** without resetting balances or deleting open claims. For a schema mismatch keep this bot stopped; do not run an older binary against an evolved ledger. Existing copy bots, OANDA, betting, crypto and the research platform should remain untouched.

## Runtime decisions and limitations

- Stake = exactly 0.005 × (cash + locked entry cost), **not** 5% or 10%. Cash shortfall, min-share/market precision, stale quotes, unverified fee/version or unknown identity **block** the event; no alternative entry.
- BUY soccer spreads before verified game start, first qualified wallet purchase per canonical event, one irreversible decision. Ignore source SELLs. Never bootstrap historical holdings on startup.
- Quote fills walk observed fresh **ask depth**, record source versus paper fill, fee evidence and latency. Market versions that cannot be verified remain observe-only. All exchange access is public/read-only.
- No arbitrary odds filter, target, stop, model, exposure cap, forced kickoff liquidation or monthly reset.
- Settlement requires verified binary terminal payout **and** an actual source-wallet condition redemption; missing redemption stays locked, including loser payouts.
- A dashboard cost proxy is **not** an MTM NAV. Marked equity requires all positions' fresh bid-depth marks. Historical FX uses a fixed research assumption, forward uses dated initial/current free FX, with units labelled.
- Public source schema, pUSD collateral/version mapping and actual live quote freshness **have not** been verified on this VPS. Do not infer operator readiness from offline tests.
