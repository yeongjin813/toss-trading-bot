"""Order lifecycle safety: duplicate-submit recovery, scale-in fills, reconcile gate, liquidation."""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests

import operational_safety
from analytics import LiveSignalEngine, PositionState
from execution_engine import (
    ExecutionSettings,
    OrderFillMonitor,
    TradeLogWriter,
    assign_open_order,
    find_open_broker_order,
    retry_already_landed,
)
from operational_safety import check_order_placement_allowed, record_reconcile_result
from session_manager import PortfolioLedger, PortfolioReconciliationEngine


def _settings() -> ExecutionSettings:
    return ExecutionSettings(
        max_daily_loss_usd=100,
        max_open_positions=3,
        max_ticker_exposure_usd=1000,
        max_portfolio_usd=10000,
        rth_buy_block_open_minutes=10,
        rth_buy_block_close_minutes=5,
        pending_order_stale_minutes=120,
        pending_order_cancel_minutes=45,
        fill_inquiry_alert_cooldown_minutes=15,
        default_limit_buffer_bps=10,
        high_vol_limit_buffer_bps=15,
        max_consecutive_loss_days=3,
        max_positions_per_sector=2,
    )


@pytest.fixture(autouse=True)
def _reset_reconcile_gate(monkeypatch: pytest.MonkeyPatch):
    for name in ("TRADING_PAUSED", "EMERGENCY_LIQUIDATE", "KIS_DRY_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ALLOW_NEW_BUYS", "true")
    monkeypatch.setattr(operational_safety, "_reconcile_ok", None)
    monkeypatch.setattr(operational_safety, "_reconcile_error", None)
    yield


# --- broker lookup helpers -------------------------------------------------


def test_find_open_broker_order_matches_ticker_and_side() -> None:
    rows = [
        {"pdno": "AAPL", "sll_buy_dvsn_cd": "01", "nccs_qty": "4", "odno": "S1"},
        {"pdno": "AAPL", "sll_buy_dvsn_cd": "02", "nccs_qty": "0", "odno": "B0"},
        {"pdno": "AAPL", "sll_buy_dvsn_cd": "02", "nccs_qty": "3", "odno": "B1", "ft_ord_unpr3": "201.5"},
    ]
    found = find_open_broker_order(rows, ticker="AAPL", side="BUY")
    assert found == {"odno": "B1", "qty": 3, "price": 201.5}
    assert find_open_broker_order(rows, ticker="AAPL", side="SELL")["odno"] == "S1"
    assert find_open_broker_order(rows, ticker="MSFT", side="BUY") is None


def test_retry_already_landed_direction() -> None:
    assert retry_already_landed("BUY", 0, 5) is True
    assert retry_already_landed("BUY", 5, 5) is False
    assert retry_already_landed("SELL", 5, 0) is True
    assert retry_already_landed("PARTIAL_SELL", 5, 5) is False
    assert retry_already_landed("BUY", -1, 99) is False


# --- reconcile failure gate -------------------------------------------------


def test_failed_reconcile_blocks_buys_until_success() -> None:
    assert check_order_placement_allowed("BUY") is None
    record_reconcile_result(False, "500 Server Error")
    assert "reconciliation failed" in (check_order_placement_allowed("BUY") or "")
    assert check_order_placement_allowed("SELL") is None
    record_reconcile_result(True)
    assert check_order_placement_allowed("BUY") is None


def test_reconcile_gate_can_be_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BLOCK_BUYS_ON_RECONCILE_FAILURE", "false")
    record_reconcile_result(False, "boom")
    assert check_order_placement_allowed("BUY") is None


# --- scale-in fill resolution ----------------------------------------------


def _scale_in_runtime(held: int, add: int) -> PositionState:
    runtime = PositionState(held_quantity=held, in_position=True, entry_price=100.0, bars_held=4)
    assign_open_order(
        runtime,
        odno="SC1",
        side="SCALE_IN_BUY",
        qty=add,
        price=101.0,
        submitted_at="2099-01-01T10:00:00",
    )
    return runtime


class _CcnlClient:
    def __init__(self, filled: int, open_qty: int) -> None:
        self.filled = filled
        self.open_qty = open_qty

    def fetch_overseas_order_ccnl(self, **_kwargs):
        return [{"odno": "SC1", "pdno": "AAPL", "ft_ccld_qty": str(self.filled), "ft_ccld_unpr3": "101"}]

    def fetch_overseas_open_orders(self, **_kwargs):
        if self.open_qty <= 0:
            return []
        return [{"odno": "SC1", "pdno": "AAPL", "nccs_qty": str(self.open_qty)}]


def test_scale_in_fill_adds_to_position_and_clears_lock(tmp_path) -> None:
    monitor = OrderFillMonitor(_settings(), TradeLogWriter(str(tmp_path / "log.csv")))
    runtime = _scale_in_runtime(held=10, add=5)
    changed = monitor.resolve_ticker(
        _CcnlClient(filled=5, open_qty=0),
        LiveSignalEngine("AAPL"),
        "AAPL",
        runtime,
        {"_portfolio": {}},
        broker_qty=10,
    )
    assert changed is True
    assert runtime.pending_order is False
    assert runtime.open_order_id is None
    assert runtime.held_quantity == 15
    assert runtime.bars_held == 4  # scale-in must not reset the holding clock


def test_scale_in_partial_does_not_double_count_after_reconcile(tmp_path) -> None:
    monitor = OrderFillMonitor(_settings(), TradeLogWriter(str(tmp_path / "log.csv")))
    runtime = _scale_in_runtime(held=10, add=5)
    runtime.held_quantity = 12  # reconcile already applied the 2 filled shares
    changed = monitor.resolve_ticker(
        _CcnlClient(filled=2, open_qty=3),
        LiveSignalEngine("AAPL"),
        "AAPL",
        runtime,
        {"_portfolio": {}},
        broker_qty=12,
    )
    assert changed is False
    assert runtime.pending_order is True
    assert runtime.held_quantity == 12


def test_reconcile_clears_filled_scale_in_lock() -> None:
    runtime = _scale_in_runtime(held=10, add=5)
    states: dict[str, Any] = {"AAPL": runtime.to_dict(), "_portfolio": {}}

    class Client:
        def fetch_overseas_present_balance(self, **_kwargs):
            return {"output1": [{"pdno": "AAPL", "ovrs_stck_tot_qty": "15"}], "output2": []}

    states, _ledger, report = PortfolioReconciliationEngine(["AAPL"]).reconcile(
        Client(), states, fallback_cash=10_000.0, capital_at_risk=10_000.0, mark_prices={"AAPL": 100.0}
    )
    assert report.reconciled is True
    assert states["AAPL"]["held_quantity"] == 15
    assert states["AAPL"]["pending_order"] is False


# --- ambiguous order submit -------------------------------------------------


def _main_module():
    import main

    return main


def test_ambiguous_submit_adopts_resting_order(monkeypatch: pytest.MonkeyPatch) -> None:
    main = _main_module()
    client = MagicMock()
    client.place_us_order.side_effect = requests.ReadTimeout("read timed out")
    client.fetch_overseas_open_orders.return_value = [
        {"pdno": "AAPL", "sll_buy_dvsn_cd": "02", "nccs_qty": "5", "odno": "X9"}
    ]
    monkeypatch.setattr(main.time, "sleep", lambda *_a: None)
    payload = main._place_order_with_retries(
        client, side="BUY", ticker="AAPL", ovrs_excg_cd="NASD", quantity=5, order_price=100.0
    )
    assert payload["output"]["ODNO"] == "X9"
    assert client.place_us_order.call_count == 1


def test_ambiguous_submit_without_resting_order_does_not_repost(monkeypatch: pytest.MonkeyPatch) -> None:
    main = _main_module()
    client = MagicMock()
    client.place_us_order.side_effect = requests.ReadTimeout("read timed out")
    client.fetch_overseas_open_orders.return_value = []
    monkeypatch.setattr(main.time, "sleep", lambda *_a: None)
    monkeypatch.setattr(main, "KIS_ORDER_MAX_RETRIES", 3)
    with pytest.raises(requests.ReadTimeout):
        main._place_order_with_retries(
            client, side="BUY", ticker="AAPL", ovrs_excg_cd="NASD", quantity=5, order_price=100.0
        )
    assert client.place_us_order.call_count == 1


def test_connect_timeout_still_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    main = _main_module()
    client = MagicMock()
    client.place_us_order.side_effect = [requests.ConnectTimeout("no route"), {"rt_cd": "0"}]
    monkeypatch.setattr(main.time, "sleep", lambda *_a: None)
    monkeypatch.setattr(main, "KIS_ORDER_MAX_RETRIES", 3)
    payload = main._place_order_with_retries(
        client, side="BUY", ticker="AAPL", ovrs_excg_cd="NASD", quantity=5, order_price=100.0
    )
    assert payload == {"rt_cd": "0"}
    assert client.place_us_order.call_count == 2
    client.fetch_overseas_open_orders.assert_not_called()


def test_queue_retry_skips_when_prior_submit_filled(monkeypatch: pytest.MonkeyPatch) -> None:
    main = _main_module()
    from order_retry_queue import PendingOrderRetry

    client = MagicMock()
    client.fetch_overseas_open_orders.return_value = []
    client.fetch_overseas_present_balance.return_value = {
        "output1": [{"pdno": "AAPL", "ovrs_stck_tot_qty": "5"}],
        "output2": [],
    }
    monkeypatch.setattr(main, "_dispatch_system_alert", lambda *_a, **_k: None)
    item = PendingOrderRetry(
        ticker="AAPL",
        signal="BUY",
        quantity=5,
        reference_price=100.0,
        fail_key="BUY:2099-01-01",
        current_bar_date="2099-01-01",
        held_qty_at_submit=0,
    )
    engine = LiveSignalEngine("AAPL")
    reason = main._recover_lost_submission(client, item, PositionState(), engine, {})
    assert reason == "prior_submit_filled"


# --- emergency liquidation --------------------------------------------------


def _liquidation_deps(**overrides: Any):
    from deployment_config import DeploymentConfig
    from momentum_ranker import MomentumRankSettings
    from watchlist_cycle import WatchlistCycleDeps

    deps = WatchlistCycleDeps(
        watchlist=["AAPL", "MSFT", "NVDA"],
        momentum_settings=MomentumRankSettings(enabled=False, top_n=3),
        deployment=DeploymentConfig(
            phase=4,
            strategy_mode="dual",
            top3_backtest_only=False,
            top3_dry_run_enabled=False,
            legacy_capital_pct=70.0,
            top3_capital_pct=30.0,
        ),
        use_spy_market_filter=False,
        use_qqq_regime_filter=False,
        benchmark_ticker="SPY",
        secondary_benchmark_ticker="QQQ",
        capital_at_risk=100_000.0,
        overdeployment_trim_enabled=False,
        overdeployment_trim_target_pct=0.98,
        fill_monitor=MagicMock(),
        trade_log=MagicMock(),
        process_ticker=MagicMock(),
        process_order_retry_queue=MagicMock(),
        run_session_reconciliation=lambda _client, s, *_a, **_k: (s, PortfolioLedger()),
        refresh_ledger_deployable_cash=lambda ledger, *_a, **_k: ledger,
        watchlist_mark_prices=lambda *_a, **_k: {"AAPL": 200.0, "MSFT": 400.0, "NVDA": 900.0},
        estimate_portfolio_equity=lambda *_a, **_k: 100_000.0,
        execute_broker_order=MagicMock(return_value={"rt_cd": "0", "output": {"ODNO": "E1"}}),
        dispatch_system_alert=MagicMock(),
        is_auth_failure=lambda _e: False,
        telegram_enabled=lambda: False,
        run_telegram=MagicMock(),
        send_system_alert=MagicMock(),
        register_accepted_order=MagicMock(),
    )
    return replace(deps, **overrides)


def test_emergency_liquidation_tracks_orders_and_reports_not_flat(monkeypatch: pytest.MonkeyPatch) -> None:
    from watchlist_cycle import run_emergency_liquidation_if_needed

    monkeypatch.setenv("EMERGENCY_LIQUIDATE", "true")
    monkeypatch.setenv("EMERGENCY_LIQUIDATE_CONFIRM", "I_UNDERSTAND_THIS_WILL_SELL")
    monkeypatch.setattr("watchlist_cycle.save_persisted_states", lambda *_a, **_k: None)

    aapl = PositionState(held_quantity=10, in_position=True)
    assign_open_order(aapl, odno="B1", side="BUY", qty=5, price=200.0, submitted_at="2099-01-01T10:00:00")
    msft = PositionState(held_quantity=3, in_position=True)
    assign_open_order(msft, odno="S1", side="SELL", qty=3, price=400.0, submitted_at="2099-01-01T10:00:00")
    states: dict[str, Any] = {
        "AAPL": aapl.to_dict(),
        "MSFT": msft.to_dict(),
        "NVDA": PositionState(held_quantity=2, in_position=True).to_dict(),
        "_portfolio": {"broker_holdings": {"AAPL": 10, "MSFT": 3, "NVDA": 2}},
    }
    client = MagicMock()

    def _register(**kwargs: Any) -> None:
        payload = kwargs["states"][kwargs["ticker"]]
        payload.update(pending_order=True, open_order_id="E1", open_order_side=kwargs["signal"])

    deps = _liquidation_deps(register_accepted_order=MagicMock(side_effect=_register))

    states, _ledger, handled = run_emergency_liquidation_if_needed(
        client, MagicMock(), states, PortfolioLedger(), deps
    )

    assert handled is True
    client.cancel_overseas_order.assert_called_once_with("AAPL", "B1", 5)
    sold = [call.args[1] for call in deps.execute_broker_order.call_args_list]
    assert sold == ["AAPL", "NVDA"]  # MSFT already has a working SELL
    assert deps.register_accepted_order.call_count == 2
    level, message = deps.dispatch_system_alert.call_args.args
    assert level == "CRITICAL" and "still held" in message

    # Next cycle: every ticker has a working SELL, so nothing is resubmitted.
    deps.execute_broker_order.reset_mock()
    run_emergency_liquidation_if_needed(client, MagicMock(), states, PortfolioLedger(), deps)
    deps.execute_broker_order.assert_not_called()

    deps.dispatch_system_alert.reset_mock()
    run_emergency_liquidation_if_needed(client, MagicMock(), states, PortfolioLedger(), deps)
    deps.dispatch_system_alert.assert_not_called()  # unchanged status is not re-alerted


def test_emergency_liquidation_skips_ticker_when_buy_cancel_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    from watchlist_cycle import run_emergency_liquidation_if_needed

    monkeypatch.setenv("EMERGENCY_LIQUIDATE", "true")
    monkeypatch.setenv("EMERGENCY_LIQUIDATE_CONFIRM", "I_UNDERSTAND_THIS_WILL_SELL")
    monkeypatch.setattr("watchlist_cycle.save_persisted_states", lambda *_a, **_k: None)

    aapl = PositionState(held_quantity=10, in_position=True)
    assign_open_order(aapl, odno="B1", side="BUY", qty=5, price=200.0, submitted_at="2099-01-01T10:00:00")
    states: dict[str, Any] = {
        "AAPL": aapl.to_dict(),
        "_portfolio": {"broker_holdings": {"AAPL": 10}},
    }
    client = MagicMock()
    client.cancel_overseas_order.side_effect = RuntimeError("cancel rejected")
    deps = _liquidation_deps(watchlist=["AAPL"])

    run_emergency_liquidation_if_needed(client, MagicMock(), states, PortfolioLedger(), deps)

    deps.execute_broker_order.assert_not_called()
    assert "cancel failed" in deps.dispatch_system_alert.call_args.args[1]
