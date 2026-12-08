# Toss Trading Bot

## Overview

Automated US equity trading bot built on the **Korea Investment & Securities (KIS) OpenAPI**. It supports **dry-run**, **VTS sandbox**, and **guarded live** execution modes.

The focus is **execution safety**: broker/local reconciliation, fill verification before state changes, risk gates, Telegram monitoring, kill switches, and long-running EC2 operation—not maximizing backtest CAGR.

This is **experimental infrastructure**. Backtest and VTS results do **not** guarantee live profitability.

**Current VTS setup (frozen):** dual strategy Legacy 70% + Top4 momentum 30% on `$100,000` `CAPITAL_AT_RISK`, 25-ticker watchlist. See [docs/STRATEGY.md](docs/STRATEGY.md) for details.

---

## Why I built this

- Learn what a **real automated trading stack** looks like beyond notebook backtests: API auth, order lifecycle, persisted state, and failure modes.
- Handle **broker vs local state mismatch** (partial fills, VTS quirks, manual drift) with reconciliation instead of trusting memory alone.
- Test **risk gates**, fill polling, and operational tooling before trusting capital.
- Run **unattended on EC2** during military service with monitoring, pauses, and backups—not “set and forget alpha.”

---

## Key Features

- Multi-asset US equity watchlist (25 names, sector tags in `market_registry.py`)
- KIS OpenAPI integration (OAuth, orders, balances, fills)
- **Dry-run** / **VTS** / **guarded live** modes
- Broker/local **portfolio reconciliation** (`PortfolioReconciliationEngine`)
- **Fill verification** before mutating `trading_state.json` (`OrderFillMonitor`)
- Telegram trade, system, and EOD reports
- Kill switches: `TRADING_PAUSED`, `ALLOW_NEW_BUYS`, `EMERGENCY_LIQUIDATE` (+ confirm phrase)
- **Safety latch**: anomalies are counted and Telegram-alerted. **VTS/dry-run hard-disables buy blocking** (cannot re-freeze paper trading). Live only: `KIS_ENVIRONMENT=live` + `SAFETY_LATCH_BLOCK_BUYS=true`.
- **Heartbeat** + stale-loop detection (`heartbeat.json`, `scripts/ec2_healthcheck.py`)
- Daily local backup script (`scripts/daily_backup.py`) + optional EC2 cron (`deploy/install-daily-backup-cron.sh`)
- Live vs Top3 shadow summary (`scripts/compare_live_shadow.py`)
- GitHub Actions: `pytest` on push/PR

---

## Status (2026-12-08 return)

Production strategy stays **frozen** (Legacy 70% + Top4 30%, `$100k` VTS). Ops/fixes only — no alpha retune.

| Check | Value |
|--------|--------|
| Bot | `toss-bot` active · pause off · dry-run off |
| Latch | VTS hard alert-only — buys cannot be latch-blocked |
| Reported equity (2026-12-07) | **$100,764.76** (+0.76% vs $100k) · peak **$102,097** (11-04) |
| Broker holdings | KO×1 · LLY×6 · cash ~$91.3k |

### What broke trading (and what fixed it)

| Problem | Symptom | Fix |
|---------|---------|-----|
| Hard safety latch | 2026-09-28 → 10-18: no new buys | VTS hard alert-only; buy-block only possible on live + explicit opt-in |
| Equity pinned at $100k | VTS `broker_cash_usd=0` ignored MTM | Equity = `CAPITAL_AT_RISK + unrealized` when cash is 0 |
| Mock ~90-day reset | `INVALID_CHECK_ACNO` | Re-enroll `50206476-01` + keys; clean-slate state |
| Telegram name hijack | Casino spam `first_name` | Token rotate + `setMyName` |
| `in_position` drift | Qty matched broker but `in_position=False` → exits/stops skipped (e.g. LLY) | Reconcile always aligns flag to broker qty; engine coerces on load |
| VTS hashkey HTTP 500 | Order reject / thin retries on hashkey | Hashkey path retries transient 5xx |

### Paper sample timeline

| Window | Result |
|--------|--------|
| 09-21 → 09-30 | Six round-trips, realized ~**-$26**, peak ~$100,332, then cash |
| 09-28 → 10-18 | Old buy latch → flat $100k (observation blocked, not strategy alpha) |
| 10-19 → 12-07 | Trading resumed after fixes · low $99,733 · high $102,097 · last $100,765 |

**09-21 → 09-30 realized (vs entry):** AMD +194.88 · META +71.75 · JNJ +28.56 · V -37.40 · KO -124.67 · AAPL -159.60 · **total ~-$26**.

Residual noise (does **not** block buys): occasional VTS delay `90020000` / `eod_missing` alerts; Top3 `ACCEPTED` without `FILLED` log rows — use `equity_history` as the scoreboard. Strategy change still not justified on this sample. Config C remainder stays roadmap-only / shadow.

---

## Safety First

| Topic | Policy |
|--------|--------|
| **Live trading** | Requires `KIS_ENVIRONMENT=live`, `KIS_LIVE_CONFIRMED=true`, Telegram enabled, and positive exposure limits—startup fails otherwise. |
| **VTS / dry-run** | Default path for development and unattended runs. |
| **Emergency liquidation** | Needs `EMERGENCY_LIQUIDATE=true` **and** `EMERGENCY_LIQUIDATE_CONFIRM=I_UNDERSTAND_THIS_WILL_SELL`. Test in VTS first. |
| **Auto git pull on EC2** | Not recommended while unattended—process restart (`Restart=always`) is OK; code auto-update is not. |
| **Positioning** | Production-**inspired** safeguards on **experimental** strategy code—not a verified money machine. |

OOS validation **reduces, but does not eliminate, overfitting risk.**

---

## Architecture

High-level RTH pipeline:

1. Load config and credentials (`.env`, KIS token cache)
2. Check US market session (calendar + 09:30–16:00 ET)
3. Refresh OHLCV cache (`MarketDataCache`)
4. Reconcile broker vs local holdings and cash
5. Evaluate Legacy + Top4 signals per ticker / rebalance day
6. Apply risk gates, kill switches, and safety latch
7. Place or simulate orders (dry-run / VTS / live)
8. Poll fills; mutate state only on confirmed fills
9. Update `trade_log.csv`, heartbeat, logs, and Telegram

Orchestration: `watchlist_cycle.py` · Orders/state: `main.py` · Signals: `analytics.py`

```mermaid
flowchart LR
    A[Config] --> B[Session gate]
    B --> C[Market data]
    C --> D[Reconcile]
    D --> E[Signals]
    E --> F[Risk + kills]
    F --> G[Orders]
    G --> H[Fills]
    H --> I[State + alerts]
```

---

## Running Modes

| Mode | Env / behavior | Orders |
|------|----------------|--------|
| **Dry-run** | `KIS_DRY_RUN=true` | Simulated instant fills locally; no broker API for orders |
| **VTS** | `KIS_ENVIRONMENT=vts` (default) | KIS mock sandbox (`openapivts.koreainvestment.com`) |
| **Live** | `KIS_ENVIRONMENT=live` + `KIS_LIVE_CONFIRMED=true` | Real account; strict guards; start with **small** `CAPITAL_AT_RISK` |

---

## Quick Start

```powershell
pip install -r requirements.txt
copy .env.example .env
# Edit .env: KIS keys, CANO, Telegram (optional)
```

**Tests:**

```powershell
pytest -q --ignore=scripts/
```

**Dry-run (no broker orders):**

```powershell
# .env: KIS_DRY_RUN=true
python main.py
```

**Healthcheck (EC2 or local):**

```powershell
python scripts/ec2_healthcheck.py --dry-run
python telegram_notifier.py --diagnose
```

**Deploy, monitor, EC2, Telegram:** see [docs/OPERATIONS.md](docs/OPERATIONS.md)  
**Long absence / pause / backup:** see [docs/MILITARY_RUNBOOK.md](docs/MILITARY_RUNBOOK.md)

---

## Tests

```powershell
pytest -q --ignore=scripts/
```

CI runs the same suite on push/PR (`.github/workflows/ci.yml`). No real KIS credentials required—tests use mocks and env overrides.

---

## Documentation

| Doc | Contents |
|-----|----------|
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | Deploy, EC2/systemd, `.env`, Telegram, troubleshooting |
| [docs/MILITARY_RUNBOOK.md](docs/MILITARY_RUNBOOK.md) | Pause trading, emergency flatten, backups, checklist |
| [docs/STRATEGY.md](docs/STRATEGY.md) | Dual Legacy/Top4, watchlist, gates, backtest commands |
| [docs/RISK.md](docs/RISK.md) | Residual risks, parity gaps, monitoring matrix |
| [docs/RESEARCH_LOG.md](docs/RESEARCH_LOG.md) | Phase history, ablations, improvement journey |
| [docs/CHANGELOG.md](docs/CHANGELOG.md) | Release notes and phase timeline |
| [docs/REFERENCE.md](docs/REFERENCE.md) | Full legacy README (deep technical reference) |

---

## Project layout (short)

```
main.py                 # KIS client, order dispatch, main loop
watchlist_cycle.py      # RTH orchestration
analytics.py            # Signals, sizing, regime
execution_engine.py     # RiskGuard, fills, trade log
session_manager.py      # Reconciliation
operational_safety.py   # Kill switches
safety_latch.py         # Auto BUY block after anomalies
heartbeat.py            # Stale-failure timestamps
scripts/                # Backups, healthcheck, research sweeps
test_*.py               # Pytest suite
```

---

## Disclaimer

- **Educational and experimental** project for learning automated trading infrastructure.
- Backtest and VTS results **do not** guarantee live performance.
- Automated trading **can lose money**; bugs, API outages, and regime change are real.
- **Live trading** only with small capital, explicit confirmation flags, and manual review.
- Not financial advice.

**Freeze tag (pre–military service):** `military-freeze-v1`
