"""Reconciliation must preserve _portfolio metadata (trim dates, Top3, etc.)."""

from __future__ import annotations

from session_manager import PortfolioReconciliationEngine


def test_reconcile_preserves_portfolio_metadata() -> None:
    states = {
        "TSM": {"held_quantity": 73, "in_position": True},
        "_portfolio": {
            "last_overdeployment_trim_date": "2026-06-22",
            "active_trade_tickers": ["TSM", "NVDA", "AMD"],
            "last_daily_report_date": "2026-06-21",
        },
    }

    class FakeClient:
        def fetch_overseas_present_balance(self, **_kwargs):
            return {
                "output1": [{"pdno": "TSM", "ovrs_stck_tot_qty": "73"}],
                "output2": [{"crcy_cd": "USD", "frcr_dncl_amt_2": "5000", "frcr_drwg_psbl_amt_1": "5000"}],
            }

    engine = PortfolioReconciliationEngine(["TSM"])
    states, _ledger, report = engine.reconcile(
        FakeClient(),
        states,
        fallback_cash=100_000.0,
        capital_at_risk=100_000.0,
        mark_prices={"TSM": 460.0},
    )

    assert report.reconciled is True
    portfolio = states["_portfolio"]
    assert portfolio["last_overdeployment_trim_date"] == "2026-06-22"
    assert portfolio["active_trade_tickers"] == ["TSM", "NVDA", "AMD"]
    assert portfolio["last_daily_report_date"] == "2026-06-21"
    assert portfolio["broker_holdings"] == {"TSM": 73}
    assert portfolio["broker_cash_usd"] == 5000.0


def test_reconcile_repairs_in_position_flag_when_qty_matches() -> None:
    """Qty match must still heal in_position=False with broker shares held."""
    states = {
        "LLY": {
            "held_quantity": 6,
            "in_position": False,
            "last_failed_order_key": "SELL:2026-12-03",
        },
        "KO": {"held_quantity": 0, "in_position": True},
        "_portfolio": {},
    }

    class FakeClient:
        def fetch_overseas_present_balance(self, **_kwargs):
            return {
                "output1": [
                    {"pdno": "LLY", "ovrs_stck_tot_qty": "6"},
                    {"pdno": "KO", "ovrs_stck_tot_qty": "0"},
                ],
                "output2": [
                    {
                        "crcy_cd": "USD",
                        "frcr_dncl_amt_2": "90000",
                        "frcr_drwg_psbl_amt_1": "90000",
                    }
                ],
            }

    engine = PortfolioReconciliationEngine(["LLY", "KO"])
    states, _ledger, report = engine.reconcile(
        FakeClient(),
        states,
        fallback_cash=100_000.0,
        capital_at_risk=100_000.0,
        mark_prices={"LLY": 1000.0, "KO": 70.0},
    )

    assert report.reconciled is True
    assert states["LLY"]["held_quantity"] == 6
    assert states["LLY"]["in_position"] is True
    assert states["KO"]["held_quantity"] == 0
    assert states["KO"]["in_position"] is False
