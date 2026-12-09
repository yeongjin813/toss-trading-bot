"""
RTH watchlist orchestration: reconcile → trim → fills → legacy tickers → Top3.

Execution primitives (orders, process_ticker) stay in main.py and are injected
via WatchlistCycleDeps to avoid circular imports.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Protocol

import requests

from analytics import (
    LiveSignalEngine,
    describe_us_market_closure,
    is_us_equity_session,
    is_us_regular_market_hours,
)
from deployment_config import DeploymentConfig
from execution_engine import (
    OrderFillMonitor,
    TradeLogWriter,
    clear_open_order,
    extract_order_odno,
)
from market_data_cache import MarketDataCache
from momentum_ranker import MomentumRankSettings, build_cycle_tickers, rebalance_active_tickers
from overdeployment_trim import format_trim_plan_text, plan_overdeployment_trims
from session_manager import PortfolioLedger
from state_persistence import save_persisted_states
from operational_safety import (
    check_order_placement_allowed,
    collect_open_holdings,
    kill_switch_settings_from_env,
)
from strategy_ownership import check_buy_collision, claim_ownership, release_ownership
from top3_strategy import compute_top3_rebalance_orders, load_top3_state, save_top3_state

logger = logging.getLogger(__name__)


class KISClient(Protocol):
    def fetch_overseas_present_balance(self, *, natn_cd: str) -> dict[str, Any]: ...


ProcessTickerFn = Callable[..., str]
ReconcileFn = Callable[..., tuple[dict[str, Any], PortfolioLedger]]
RefreshLedgerFn = Callable[..., PortfolioLedger]
MarkPricesFn = Callable[..., dict[str, float]]
EstimateEquityFn = Callable[..., float]
ExecuteOrderFn = Callable[..., dict[str, Any]]
AlertFn = Callable[..., None]
BoolFn = Callable[[], bool]
TelegramFn = Callable[..., None]


@dataclass(frozen=True)
class WatchlistCycleDeps:
    watchlist: list[str]
    momentum_settings: MomentumRankSettings
    deployment: DeploymentConfig
    use_spy_market_filter: bool
    use_qqq_regime_filter: bool
    benchmark_ticker: str
    secondary_benchmark_ticker: str
    capital_at_risk: float
    overdeployment_trim_enabled: bool
    overdeployment_trim_target_pct: float
    fill_monitor: OrderFillMonitor
    trade_log: TradeLogWriter
    process_ticker: ProcessTickerFn
    process_order_retry_queue: Callable[..., None]
    run_session_reconciliation: ReconcileFn
    refresh_ledger_deployable_cash: RefreshLedgerFn
    watchlist_mark_prices: MarkPricesFn
    estimate_portfolio_equity: EstimateEquityFn
    execute_broker_order: ExecuteOrderFn
    dispatch_system_alert: AlertFn
    is_auth_failure: Callable[[BaseException], bool]
    telegram_enabled: BoolFn
    run_telegram: TelegramFn
    send_system_alert: Callable[..., Any]
    register_accepted_order: Callable[..., None] | None = None


_SELL_SIDES = frozenset({"SELL", "DYNAMIC_ATR_SELL", "PARTIAL_SELL"})


def _held_qty(states: dict[str, Any], ticker: str) -> int:
    payload = states.get(ticker, {})
    return int(payload.get("held_quantity", 0) or 0) if isinstance(payload, dict) else 0


def _has_pending_order(states: dict[str, Any], ticker: str) -> bool:
    payload = states.get(ticker, {})
    return isinstance(payload, dict) and bool(
        payload.get("pending_order") or payload.get("open_order_id")
    )


def _record_accepted(
    deps: WatchlistCycleDeps,
    states: dict[str, Any],
    ledger: PortfolioLedger,
    *,
    ticker: str,
    signal: str,
    qty: int,
    reference_price: float,
    payload: dict[str, Any],
    tag: str,
) -> None:
    """Register a live order as pending so fills, not acceptance, mutate holdings."""
    if deps.register_accepted_order is not None and not payload.get("dry_run"):
        deps.register_accepted_order(
            ticker=ticker,
            signal=signal,
            qty=qty,
            reference_price=reference_price,
            payload=payload,
            states=states,
            ledger=ledger,
            reason_prefix=f"{tag} ",
        )
        return
    deps.trade_log.append(
        ticker=ticker,
        signal=signal,
        qty=qty,
        order_price=reference_price,
        fill_price=None,
        status="ACCEPTED",
        reason=f"{tag} odno={extract_order_odno(payload) or ''}",
        cash_after=ledger.available_cash_usd,
        held_qty=_held_qty(states, ticker),
    )


def run_overdeployment_trim_if_needed(
    client: KISClient,
    cache: MarketDataCache,
    states: dict[str, Any],
    ledger: PortfolioLedger,
    deps: WatchlistCycleDeps,
    *,
    execute: bool = True,
) -> tuple[dict[str, Any], PortfolioLedger]:
    """Trim largest holdings when marked notional exceeds CAPITAL_AT_RISK."""
    if not deps.overdeployment_trim_enabled:
        return states, ledger

    prices = deps.watchlist_mark_prices(cache, deps.watchlist)
    trims, marked, target = plan_overdeployment_trims(
        states,
        deps.watchlist,
        prices,
        capital_at_risk=deps.capital_at_risk,
        target_pct=deps.overdeployment_trim_target_pct,
    )
    if not trims:
        return states, ledger

    plan_text = format_trim_plan_text(
        trims,
        marked=marked,
        target=target,
        capital_at_risk=deps.capital_at_risk,
    )
    print(plan_text)

    portfolio = states.setdefault("_portfolio", {})
    today = datetime.now().strftime("%Y-%m-%d")

    if not execute or not is_us_regular_market_hours():
        print("[TRIM] Deferred until NY regular hours (09:30-16:00 ET)")
        if deps.telegram_enabled():
            deps.run_telegram(
                deps.send_system_alert(
                    "INFO",
                    plan_text.replace("[TRIM]", "Over-deploy trim queued:"),
                )
            )
        return states, ledger

    if portfolio.get("last_overdeployment_trim_date") == today:
        print("[TRIM] Trim already submitted today — skipping")
        return states, ledger

    submitted: list[TrimOrder] = []
    for order in trims:
        if _has_pending_order(states, order.ticker):
            print(f"[TRIM] {order.ticker} has a working order — trim deferred")
            continue
        signal = "PARTIAL_SELL" if order.shares < _held_qty(states, order.ticker) else "SELL"
        try:
            payload = deps.execute_broker_order(
                client,
                order.ticker,
                signal,
                order.shares,
                order.reference_price,
            )
            if payload.get("skipped"):
                continue
            _record_accepted(
                deps,
                states,
                ledger,
                ticker=order.ticker,
                signal=signal,
                qty=order.shares,
                reference_price=order.reference_price,
                payload=payload,
                tag="overdeploy_trim",
            )
            submitted.append(order)
        except Exception as exc:
            logger.error(
                "[TRIM/ERROR] %s SELL %s failed: %s",
                order.ticker,
                order.shares,
                exc,
                exc_info=True,
            )

    if not submitted:
        print("[TRIM] No orders accepted by broker — will retry on next RTH cycle")
        return states, ledger

    portfolio["last_overdeployment_trim_date"] = today
    states, ledger = deps.run_session_reconciliation(
        client, states, force=True, cache=cache
    )
    ledger = deps.refresh_ledger_deployable_cash(ledger, states, cache)
    deps.fill_monitor.resolve_all_pending(
        client,
        states,
        deps.watchlist,
        LiveSignalEngine,
        cash_after=ledger.available_cash_usd,
    )
    save_persisted_states(states)

    summary = ", ".join(f"SELL {o.shares} {o.ticker}" for o in submitted)
    print(f"[TRIM] Submitted: {summary}")
    if deps.telegram_enabled():
        deps.run_telegram(
            deps.send_system_alert("INFO", f"Over-deployment trim submitted: {summary}")
        )
    return states, ledger


def run_top3_shadow_cycle(
    client: KISClient,
    cache: MarketDataCache,
    states: dict[str, Any],
    ledger: PortfolioLedger,
    deps: WatchlistCycleDeps,
) -> tuple[dict[str, Any], PortfolioLedger]:
    """Phase 3 shadow or Phase 4 live-split Top3 momentum rebalance."""
    if not deps.deployment.top3_shadow_active:
        return states, ledger

    portfolio_equity = deps.estimate_portfolio_equity(ledger, states, cache)
    shadow = load_top3_state(states)
    broker_holdings = {
        ticker: int(states.get(ticker, {}).get("held_quantity", 0) or 0)
        for ticker in deps.watchlist
    }
    shadow, orders, logs = compute_top3_rebalance_orders(
        cache,
        deps.watchlist,
        shadow,
        total_equity_usd=portfolio_equity,
        deploy=deps.deployment,
        now=datetime.now(),
        settings=deps.momentum_settings,
        broker_holdings=broker_holdings if deps.deployment.top3_live_orders else None,
    )

    if not logs and not orders:
        return states, ledger

    print()
    print("-" * 88)
    print("TOP3 STRATEGY CYCLE".center(88))
    print("-" * 88)
    for line in logs:
        print(line)

    if deps.deployment.top3_live_orders:
        top3_cash = ledger.available_cash_usd * deps.deployment.top3_capital_fraction()
        for order in orders:
            side = "BUY" if order.side == "BUY" else "SELL"
            if _has_pending_order(states, order.ticker):
                print(f"[TOP3/GATE] {order.ticker} {side} skipped — order already working")
                continue
            held_before = _held_qty(states, order.ticker)
            if side == "BUY":
                signal = "SCALE_IN_BUY" if held_before > 0 else "BUY"
            else:
                signal = "PARTIAL_SELL" if order.shares < held_before else "SELL"
            if side == "BUY":
                est_cost = order.shares * order.reference_price
                if top3_cash <= 0 or est_cost > top3_cash * 1.01:
                    print(
                        f"[TOP3/GATE] {order.ticker} BUY {order.shares} blocked — "
                        f"deployable ${top3_cash:,.2f} < est ${est_cost:,.2f}"
                    )
                    continue
                buy_block = check_order_placement_allowed("BUY")
                if buy_block:
                    print(f"[TOP3/GATE] {order.ticker} BUY blocked — {buy_block}")
                    continue
                collision = check_buy_collision(states, order.ticker, "top3")
                if collision:
                    print(
                        f"[TOP3/GATE] {order.ticker} BUY blocked — {collision}"
                    )
                    continue
            try:
                if side == "SELL":
                    sell_block = check_order_placement_allowed("SELL")
                    if sell_block:
                        print(f"[TOP3/GATE] {order.ticker} SELL blocked — {sell_block}")
                        continue
                payload = deps.execute_broker_order(
                    client,
                    order.ticker,
                    signal,
                    order.shares,
                    order.reference_price,
                )
                if payload.get("skipped"):
                    print(f"[TOP3/GATE] {order.ticker} {side} skipped — {payload.get('reason')}")
                    continue
                if side == "BUY":
                    claim_ownership(states, order.ticker, "top3")
                elif held_before <= order.shares and (
                    payload.get("dry_run") or deps.register_accepted_order is None
                ):
                    # Untracked orders never reduce held_quantity, so reconcile
                    # would not release ownership on its own.
                    release_ownership(states, order.ticker)
                _record_accepted(
                    deps,
                    states,
                    ledger,
                    ticker=order.ticker,
                    signal=signal,
                    qty=order.shares,
                    reference_price=order.reference_price,
                    payload=payload,
                    tag="top3",
                )
            except Exception as exc:
                logger.error(
                    "[TOP3/ERROR] %s %s failed: %s",
                    order.ticker,
                    order.side,
                    exc,
                    exc_info=True,
                )
        states, ledger = deps.run_session_reconciliation(
            client, states, force=True, cache=cache
        )
        ledger = deps.refresh_ledger_deployable_cash(ledger, states, cache)
        deps.fill_monitor.resolve_all_pending(
            client,
            states,
            deps.watchlist,
            LiveSignalEngine,
            cash_after=ledger.available_cash_usd,
        )
    elif orders:
        print(
            f"[TOP3/SHADOW] {len(orders)} simulated order(s) — "
            "no KIS dispatch (Phase 3 dry-run)"
        )
        if deps.telegram_enabled():
            summary = ", ".join(
                f"{o.side} {o.shares} {o.ticker}" for o in orders[:5]
            )
            deps.run_telegram(
                deps.send_system_alert(
                    "INFO",
                    f"Top3 shadow rebalance: {summary}",
                )
            )

    save_top3_state(states, shadow)
    print("-" * 88)
    return states, ledger


def run_emergency_liquidation_if_needed(
    client: KISClient,
    cache: MarketDataCache,
    states: dict[str, Any],
    ledger: PortfolioLedger,
    deps: WatchlistCycleDeps,
) -> tuple[dict[str, Any], PortfolioLedger, bool]:
    """
    When EMERGENCY_LIQUIDATE=true, attempt to close all holdings during RTH.

    Returns (states, ledger, handled) where handled=True means normal trading
    should be skipped for this cycle.
    """
    settings = kill_switch_settings_from_env()
    if not settings.emergency_liquidate:
        states.get("_portfolio", {}).pop("emergency_last_status", None)
        if settings.emergency_liquidate_requested:
            print(
                "[EMERGENCY] EMERGENCY_LIQUIDATE=true but confirm phrase missing — "
                "set EMERGENCY_LIQUIDATE_CONFIRM=I_UNDERSTAND_THIS_WILL_SELL"
            )
        return states, ledger, False

    portfolio = states.setdefault("_portfolio", {})
    holdings = collect_open_holdings(states, deps.watchlist)
    if not holdings:
        print("[EMERGENCY] EMERGENCY_LIQUIDATE active — no open holdings")
        _emergency_status_alert(
            deps, portfolio, "INFO", "EMERGENCY_LIQUIDATE: account flat (broker-confirmed)"
        )
        return states, ledger, True

    print()
    print("!" * 88)
    print("EMERGENCY LIQUIDATION — closing all open positions".center(88))
    print("!" * 88)

    # Resolve fills first so working orders reflect broker state before acting.
    deps.fill_monitor.resolve_all_pending(
        client,
        states,
        deps.watchlist,
        LiveSignalEngine,
        cash_after=ledger.available_cash_usd,
    )
    prices = deps.watchlist_mark_prices(cache, deps.watchlist)
    issues: list[str] = []

    for ticker, qty in holdings:
        engine = LiveSignalEngine(ticker)
        runtime = engine.load_state(states.get(ticker, {}))
        if runtime.pending_order or runtime.open_order_id:
            open_side = (runtime.open_order_side or "").upper()
            if open_side in _SELL_SIDES:
                print(f"[EMERGENCY] {ticker} SELL already working odno={runtime.open_order_id}")
                issues.append(f"{ticker}: SELL working")
                continue
            if not _cancel_working_buy(client, deps, states, ledger, engine, runtime, ticker):
                issues.append(f"{ticker}: open BUY cancel failed")
                continue
        price = prices.get(ticker)
        if price is None or price <= 0:
            print(f"[EMERGENCY] {ticker} SELL skipped — no mark price")
            issues.append(f"{ticker}: no mark price")
            continue
        block = check_order_placement_allowed(
            "SELL",
            settings=settings,
            emergency_liquidation_sell=True,
        )
        if block:
            print(f"[EMERGENCY] {ticker} SELL blocked — {block}")
            issues.append(f"{ticker}: blocked")
            continue
        try:
            payload = deps.execute_broker_order(
                client,
                ticker,
                "SELL",
                qty,
                price,
                emergency_liquidation_sell=True,
            )
            if payload.get("skipped"):
                print(f"[EMERGENCY] {ticker} SELL skipped by broker gate")
                issues.append(f"{ticker}: skipped by gate")
                continue
            _record_accepted(
                deps,
                states,
                ledger,
                ticker=ticker,
                signal="SELL",
                qty=qty,
                reference_price=price,
                payload=payload,
                tag="emergency_liquidate",
            )
            print(f"[EMERGENCY] SELL {qty} {ticker} @ {price:.2f} submitted — awaiting fill")
        except Exception as exc:
            logger.error("[EMERGENCY] %s SELL failed: %s", ticker, exc, exc_info=True)
            issues.append(f"{ticker}: SELL failed ({exc})")

    states, ledger = deps.run_session_reconciliation(
        client, states, force=True, cache=cache
    )
    ledger = deps.refresh_ledger_deployable_cash(ledger, states, cache)
    deps.fill_monitor.resolve_all_pending(
        client,
        states,
        deps.watchlist,
        LiveSignalEngine,
        cash_after=ledger.available_cash_usd,
    )
    save_persisted_states(states)

    remaining = collect_open_holdings(states, deps.watchlist)
    if remaining:
        held = ", ".join(f"{t}={q}" for t, q in remaining)
        detail = f"; issues: {'; '.join(issues)}" if issues else ""
        print(f"[EMERGENCY] NOT FLAT — still held: {held}{detail}")
        _emergency_status_alert(
            deps,
            portfolio,
            "CRITICAL",
            f"EMERGENCY_LIQUIDATE in progress — still held: {held}{detail}",
        )
    else:
        print("[EMERGENCY] Account flat (broker-confirmed)")
        _emergency_status_alert(
            deps, portfolio, "INFO", "EMERGENCY_LIQUIDATE: account flat (broker-confirmed)"
        )
    save_persisted_states(states)
    print("[EMERGENCY] Liquidation pass complete — normal trading suppressed this cycle")
    print("!" * 88)
    return states, ledger, True


def _emergency_status_alert(
    deps: WatchlistCycleDeps,
    portfolio: dict[str, Any],
    level: str,
    message: str,
) -> None:
    """Alert only when the liquidation status text changes (cycles run every ~60s)."""
    if portfolio.get("emergency_last_status") == message:
        return
    portfolio["emergency_last_status"] = message
    deps.dispatch_system_alert(level, message)


def _cancel_working_buy(
    client: Any,
    deps: WatchlistCycleDeps,
    states: dict[str, Any],
    ledger: PortfolioLedger,
    engine: LiveSignalEngine,
    runtime: Any,
    ticker: str,
) -> bool:
    """Cancel a resting BUY before liquidating so it cannot fill after the sell."""
    odno = runtime.open_order_id
    qty = int(runtime.open_order_qty or 0)
    if not odno or qty <= 0 or not hasattr(client, "cancel_overseas_order"):
        print(f"[EMERGENCY] {ticker} pending BUY has no cancellable odno — waiting")
        return False
    try:
        client.cancel_overseas_order(ticker, odno, qty)
    except Exception as exc:
        print(f"[EMERGENCY] {ticker} cancel of BUY odno={odno} failed: {exc}")
        return False
    clear_open_order(runtime)
    states[ticker] = engine.dump_state(runtime)
    save_persisted_states(states)
    deps.trade_log.append(
        ticker=ticker,
        signal="BUY",
        qty=0,
        order_price=None,
        fill_price=None,
        status="CANCELLED",
        reason=f"emergency_liquidate cancel odno={odno}",
        cash_after=ledger.available_cash_usd,
        held_qty=int(runtime.held_quantity or 0),
    )
    print(f"[EMERGENCY] {ticker} working BUY odno={odno} cancelled")
    return True


def run_watchlist_cycle(
    client: KISClient,
    cache: MarketDataCache,
    states: dict[str, Any],
    ledger: PortfolioLedger,
    deps: WatchlistCycleDeps,
) -> tuple[dict[str, Any], PortfolioLedger]:
    """
    One RTH cycle:
      reconcile → trim → fill poll → retry queue → momentum → legacy tickers → Top3
    """
    summary: list[tuple[str, str]] = []

    if not is_us_equity_session():
        closure_reason = describe_us_market_closure() or "market closed"
        print(
            f"[GATE] US calendar session closed ({closure_reason}) — "
            "no live execution; sleeping"
        )
        return states, ledger

    if not is_us_regular_market_hours():
        print(
            "[GATE/RTH] Outside NY regular hours (09:30-16:00 ET) — "
            "skipping API cycle until RTH open"
        )
        return states, ledger

    states, ledger = deps.run_session_reconciliation(client, states, cache=cache)
    ledger = deps.refresh_ledger_deployable_cash(ledger, states, cache)

    states, ledger, emergency_handled = run_emergency_liquidation_if_needed(
        client, cache, states, ledger, deps
    )
    if emergency_handled:
        return states, ledger

    states, ledger = run_overdeployment_trim_if_needed(
        client, cache, states, ledger, deps, execute=True
    )
    deps.fill_monitor.resolve_all_pending(
        client,
        states,
        deps.watchlist,
        LiveSignalEngine,
        cash_after=ledger.available_cash_usd,
    )
    save_persisted_states(states)
    deps.process_order_retry_queue(client, states, ledger)

    momentum_snapshot = rebalance_active_tickers(
        cache,
        deps.watchlist,
        states,
        settings=deps.momentum_settings,
    )
    active_trade_tickers = frozenset(momentum_snapshot.active_tickers)
    cycle_tickers = build_cycle_tickers(
        deps.watchlist,
        momentum_snapshot.active_tickers,
        states,
    )
    if deps.momentum_settings.enabled:
        skipped = [t for t in deps.watchlist if t not in cycle_tickers]
        if skipped:
            print(
                f"[MOMENTUM] Skipping flat tickers outside Top "
                f"{deps.momentum_settings.top_n}: {', '.join(skipped)}"
            )

    refresh_tickers = list(cycle_tickers)
    if deps.use_spy_market_filter:
        refresh_tickers.append(deps.benchmark_ticker)
    if deps.use_qqq_regime_filter:
        refresh_tickers.append(deps.secondary_benchmark_ticker)
    cycle_timestamp = datetime.now()
    refresh_map = cache.refresh_latest_parallel(refresh_tickers, now=cycle_timestamp)
    print(
        f"[CYCLE] Refreshed {len(refresh_map)} tickers in parallel "
        f"at {cycle_timestamp.strftime('%H:%M:%S')}"
    )

    for ticker in cycle_tickers:
        frame, is_new = refresh_map.get(
            ticker,
            (cache.evaluation_frame(ticker), False),
        )
        try:
            signal = deps.process_ticker(
                client,
                cache,
                ticker,
                states,
                ledger,
                active_trade_tickers=active_trade_tickers,
                market_frame=frame,
                is_new_bar=is_new,
                cycle_timestamp=cycle_timestamp,
            )
            summary.append((ticker, signal))
        except requests.Timeout as exc:
            print(f"[ERROR] Timeout for {ticker}: {exc}")
            deps.dispatch_system_alert("WARNING", f"{ticker} KIS request timeout: {exc}")
            summary.append((ticker, "TIMEOUT"))
        except requests.RequestException as exc:
            print(f"[ERROR] Network failure for {ticker}: {exc}")
            alert_level = "CRITICAL" if deps.is_auth_failure(exc) else "WARNING"
            deps.dispatch_system_alert(
                alert_level,
                f"{ticker} KIS API connection failure: {exc}",
            )
            summary.append((ticker, "NETWORK_ERROR"))
        except Exception as exc:
            logger.error(
                "[TICKER/ERROR] Unhandled failure for %s: %s",
                ticker,
                exc,
                exc_info=True,
            )
            deps.dispatch_system_alert(
                "CRITICAL",
                f"{ticker} unhandled trading loop failure: {exc}",
            )
            summary.append((ticker, "FAILED"))

    states, ledger = run_top3_shadow_cycle(client, cache, states, ledger, deps)
    cache.maybe_collect_garbage()
    save_persisted_states(states)

    print()
    print("=" * 88)
    print("WATCHLIST CYCLE SUMMARY".center(88))
    print("=" * 88)
    for ticker, status in summary:
        print(f"  {ticker:<6} -> {status}")
    print("=" * 88)

    return states, ledger
