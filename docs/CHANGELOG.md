# Changelog

High-level release notes. Strategy research detail: [RESEARCH_LOG.md](RESEARCH_LOG.md).

---

## Tags

| Tag | Description |
|-----|-------------|
| `military-freeze-v1` | Frozen VTS config before military absence (Jun 2026): dual 70/30, Top4, kill switches, heartbeat, safety latch |

---

## 2026-12 (order lifecycle hardening — ops only, strategy unchanged)

| Area | Change |
|------|--------|
| **Scale-in lock** | Fill monitor + reconcile now resolve `SCALE_IN_BUY` orders. Previously a filled scale-in left `pending_order=True` forever, suppressing that ticker's stops and exits |
| **Duplicate submits** | Read-timeout / 5xx on order POST no longer blind-retries: checks broker open orders first; retry queue also skips when broker qty already moved since the failed submit |
| **Reconcile gate** | Failed broker reconcile blocks new BUYs until a reconcile succeeds (exits allowed). `BLOCK_BUYS_ON_RECONCILE_FAILURE=false` to disable |
| **Emergency liquidation** | Cancels working BUYs first, skips tickers with a working SELL, tracks each SELL as a pending order, reports flat/not-flat from broker holdings (alerts on status change) |
| **Top3 / trim orders** | Registered as pending orders (fill-confirmed), skipped when the ticker already has a working order |

---

## 2026-12 (return check + position-flag heal)

| Area | Change |
|------|--------|
| **Reconcile** | Always align `in_position` to broker qty even when local qty already matches (heals stuck exits after rejected sells) |
| **Engine** | Coerce `in_position` from `held_quantity` on load; ATR intraday path uses active-position helper |
| **Hashkey** | Retry transient HTTP 5xx on hashkey issuance (VTS flakiness) |
| **Latch lock** | VTS/dry-run **cannot** buy-block via safety latch (live + opt-in only) |
| **VTS sample** | Post-fix equity through 2026-12-07: last **$100,764.76**, peak **$102,097** (11-04) |

---

## 2026-10 (paper sample + alert-only latch)

| Area | Change |
|------|--------|
| **Latch** | `SAFETY_LATCH_BLOCK_BUYS` defaults to false. Repeated anomalies alert once and do not block buys. Opt in with `true` for live capital |
| **VTS fills 09-21 to 09-30** | AMD, META, JNJ, V, KO, AAPL round trips. Realized PnL about **-$26**. Peak reported equity **$100,331.78** (09-24), flat **$100,000** cash after 09-30 |
| **09-28 mismatch** | Three reconcile mismatches engaged the old buy latch. Cleared 2026-10-18. Strategy parameters unchanged |

---

## 2026-09 (return from leave)

| Area | Change |
|------|--------|
| **Soft latch** | `eod_missing` / Telegram failures tracked but do not engage buy-block; hard latch kept for mismatch / broker stale / pending stuck |
| **VTS equity MTM** | When `broker_cash_usd=0`, equity = `CAPITAL_AT_RISK + unrealized(entry→mark)` so EOD curves can move |
| **Ops** | `scripts/compare_live_shadow.py`; `deploy/install-daily-backup-cron.sh`; mock 90-day re-enroll clean-slate notes in runbook |
| **Strategy** | Unchanged (prod freeze): Top4, 52w OFF, golden_cross OFF, 70/30 |

---

## 2026-06 (recent)

| Commit / area | Change |
|---------------|--------|
| **Unattended ops** | Kill switches, heartbeat, daily backup, military runbook |
| **Hardening** | Emergency liquidation confirm phrase; safety latch; live guard tests |
| **Phase 26** | Capital sweep; $100k VTS default |
| **Phase 25** | `USE_REGIME_GOLDEN_CROSS=false` |
| **Phase 22** | Top4 + hold band = 1 |
| **Phase 21** | 52w-high filter OFF |
| **Phase 19** | Dual 70/30 capital split |
| **Phase 15** | `watchlist_cycle.py` extract; atomic state writes |
| **Phase 14** | 25-ticker watchlist; sector caps |
| **Phase 8** | Split OPERATIONS.md; CI; logrotate |
| **Phase 6–7** | Fill monitor, Telegram, RTH-only polling |

---

## Documentation

| Date | Change |
|------|--------|
| 2026-10 | Paper round-trip table; latch is alert-only unless `SAFETY_LATCH_BLOCK_BUYS=true` |
| 2026-09 | Return-from-leave ops notes; VTS equity MTM documented |
| 2026-06 | README refactored to landing page; legacy content → `docs/REFERENCE.md` |

---

## How to compare to freeze

```bash
git diff military-freeze-v1..HEAD
git checkout military-freeze-v1   # read-only inspection
```
