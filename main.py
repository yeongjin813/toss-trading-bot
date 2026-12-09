"""
Production execution loop — Korea Investment & Securities (KIS) mock trading API.

Setup:
  Create a `.env` file in the project root with the following keys:

    KIS_APP_KEY=your_app_key
    KIS_APP_SECRET=your_app_secret
    KIS_CANO=your_account_number
    KIS_ACNT_PRDT_CD=01
    WATCHLIST=AAPL,MSFT,NVDA,...,LLY,UNH,JNJ,JPM,V,XOM,COST,WMT,KO,CAT
    USE_SPY_MARKET_FILTER=true
    CAPITAL_AT_RISK=100000
    KIS_ORDER_TYPE=limit
    KIS_LIMIT_PRICE_BUFFER_BPS=10

Run:
  python main.py
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import tempfile
import time
import traceback
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import requests
from dotenv import load_dotenv

from analytics import (
    LiveSignalEngine,
    MarketRegime,
    PositionState,
    build_vix_regime_lookup,
    calculate_atr,
    describe_us_market_closure,
    is_us_equity_session,
    is_us_regular_market_hours,
    market_regime_snapshot,
    seconds_until_us_rth_open,
    spy_regime_snapshot,
    use_eod_atr_stops,
    volatility_adjusted_risk_fraction,
)
from config import StrategyConfigMapper
from market_registry import (
    BENCHMARK_CONFIRM_SMA_PERIOD,
    BENCHMARK_SMA_PERIOD,
    BENCHMARK_TICKER,
    MARKET_META,
    SECONDARY_BENCHMARK_TICKER,
    VIX_TICKER,
    parse_watchlist,
    validate_watchlist_routing,
)
from strategy import DEFAULT_COMMISSION_RATE
from execution_engine import (
    ExecutionSettings,
    OrderFillMonitor,
    RiskGuard,
    TradeLogWriter,
    assign_open_order,
    block_new_buy_rth_window,
    extract_order_odno,
    find_open_broker_order,
    limit_buffer_bps_for_ticker,
    limit_order_price,
    retry_already_landed,
)
from session_manager import (
    LiveExecutionGatekeeper,
    PortfolioLedger,
    PortfolioReconciliationEngine,
    RegularHoursGate,
    align_deployable_cash,
    holdings_notional_usd,
    resolve_broker_holdings,
    summarize_overseas_present_balance,
    unrealized_pnl_usd,
)
from state_persistence import load_persisted_states, save_persisted_states
from telegram_notifier import (
    TelegramConfig,
    send_eod_report,
    send_system_alert,
    send_trade_report,
)
from kis_http import (
    is_retryable_request_error,
    kis_request,
    last_api_response_ms,
    request_may_have_reached_server,
)
from order_retry_queue import OrderRetryQueue, PendingOrderRetry
from market_data_cache import MarketDataCache
from momentum_ranker import (
    MomentumRankSettings,
    is_new_buy_allowed,
    rebalance_active_tickers,
)
from daily_report import (
    compile_eod_metrics,
    compile_weekly_metrics,
    format_eod_report_text,
    format_weekly_report_text,
    is_dry_run_mode,
    mark_eod_report_sent,
    mark_weekly_report_sent,
    record_daily_equity_snapshot,
    should_send_eod_report,
    should_send_weekly_report,
    use_daily_telegram_report,
)
from deployment_config import DeploymentConfig, scaled_capital
from top3_strategy import load_top3_state
from strategy_ownership import (
    check_buy_collision,
    claim_ownership,
    reconcile_ownership,
    release_ownership,
)
from kis_environment import load_kis_environment, validate_kis_live_guard
from operational_safety import (
    check_order_placement_allowed,
    describe_active_switches,
    emergency_liquidate_misconfigured,
    last_reconcile_failed,
    record_reconcile_result,
    validate_live_account_requirements,
)
from heartbeat import (
    HeartbeatState,
    update_holdings_mismatch,
    update_pending_order_snapshot,
)
from safety_latch import issue_flags_from_heartbeat, update_from_issue_flags
from loop_timing import effective_loop_cooldown_seconds
from trading_features import TradingFeatureFlags, apply_vix_regime_gate
from vix_data import fetch_vix_daily_yfinance
from watchlist_cycle import WatchlistCycleDeps, run_overdeployment_trim_if_needed, run_watchlist_cycle

load_dotenv(override=True)

APP_KEY = os.getenv("KIS_APP_KEY")
APP_SECRET = os.getenv("KIS_APP_SECRET")
CANO = os.getenv("KIS_CANO")
ACNT_PRDT_CD = os.getenv("KIS_ACNT_PRDT_CD")

KIS_ENV = load_kis_environment()
BASE_URL = KIS_ENV.base_url

TR_ID_US_BUY = KIS_ENV.tr_id_us_buy
TR_ID_US_SELL = KIS_ENV.tr_id_us_sell
TR_ID_DAILY_PRICE = "HHDFS76240000"
TR_ID_US_PRESENT_BALANCE = "VTRP6504R"
TR_ID_US_INQUIRE_BALANCE = KIS_ENV.tr_id_us_balance
TR_ID_US_CCNL = KIS_ENV.tr_id_us_ccnl
TR_ID_US_NCCS = KIS_ENV.tr_id_us_nccs
TR_ID_US_CANCEL = KIS_ENV.tr_id_us_cancel

TOKEN_PATH = "/oauth2/tokenP"
HASHKEY_PATH = "/uapi/hashkey"
DAILY_PRICE_PATH = "/uapi/overseas-price/v1/quotations/dailyprice"
ORDER_PATH = "/uapi/overseas-stock/v1/trading/order"
PRESENT_BALANCE_PATH = "/uapi/overseas-stock/v1/trading/inquire-present-balance"
INQUIRE_BALANCE_PATH = "/uapi/overseas-stock/v1/trading/inquire-balance"
INQUIRE_CCNL_PATH = "/uapi/overseas-stock/v1/trading/inquire-ccnl"
INQUIRE_NCCS_PATH = "/uapi/overseas-stock/v1/trading/inquire-nccs"
ORDER_RVSECNCL_PATH = "/uapi/overseas-stock/v1/trading/order-rvsecncl"

WATCHLIST = parse_watchlist(os.getenv("WATCHLIST"))
USE_SPY_MARKET_FILTER = StrategyConfigMapper.use_spy_market_filter()
USE_QQQ_REGIME_FILTER = StrategyConfigMapper.use_qqq_regime_filter()
USE_VIX_REGIME_FILTER = StrategyConfigMapper.use_vix_regime_filter()
VIX_REGIME_MAX = StrategyConfigMapper.vix_regime_max()
VIX_LOOKUP: dict[str, bool] | None = None
DEPLOYMENT = DeploymentConfig.from_env()
MOMENTUM_SETTINGS = MomentumRankSettings.for_live_bot(DEPLOYMENT)

FEATURES = TradingFeatureFlags.from_env()

ANALYTICS_SMA_PERIOD = 20
MIN_DATA_BARS = 22

DATA_DIR = "./data"
STATE_FILE = "./trading_state.json"
TRADE_LOG_FILE = os.getenv("TRADE_LOG_FILE", "./trade_log.csv")
TOKEN_CACHE_FILE = "./kis_token_cache.json"
LOOKBACK_YEARS = 3
TARGET_BARS = LOOKBACK_YEARS * 252
CAPITAL_AT_RISK = float(os.getenv("CAPITAL_AT_RISK", "10000"))
LEGACY_CAPITAL_AT_RISK = scaled_capital(
    CAPITAL_AT_RISK, DEPLOYMENT.legacy_capital_fraction()
)
RISK_PER_TRADE = float(os.getenv("RISK_PER_TRADE", "0.01"))
USE_VOL_ADJUSTED_RISK = FEATURES.use_vol_adjusted_risk
VOL_TARGET_PCT = FEATURES.vol_target_pct
USE_REGIME_GOLDEN_CROSS = FEATURES.use_regime_golden_cross
REGIME_CAUTIOUS_MAX_POSITIONS = FEATURES.regime_cautious_max_positions
USE_SCALE_IN = FEATURES.use_scale_in
USE_SCALE_OUT = FEATURES.use_scale_out
TICKER_SLEEP_SECONDS = int(os.getenv("TICKER_SLEEP_SECONDS", "1"))
LOOP_COOLDOWN_SECONDS = int(os.getenv("LOOP_COOLDOWN_SECONDS", "60"))
LOOP_COOLDOWN_HELD_SECONDS = int(os.getenv("LOOP_COOLDOWN_HELD_SECONDS", "15"))
MARKET_CLOSED_SLEEP_SECONDS = int(os.getenv("MARKET_CLOSED_SLEEP_SECONDS", "3600"))
KIS_REQUEST_TIMEOUT_SECONDS = int(os.getenv("KIS_REQUEST_TIMEOUT_SECONDS", "30"))
KIS_ORDER_MAX_RETRIES = max(1, int(os.getenv("KIS_ORDER_MAX_RETRIES", "3")))
KIS_ORDER_RETRY_BACKOFF_SECONDS = float(os.getenv("KIS_ORDER_RETRY_BACKOFF_SECONDS", "2.0"))
RECONCILE_RETRY_COOLDOWN_SECONDS = int(os.getenv("RECONCILE_RETRY_COOLDOWN_SECONDS", "900"))
TELEGRAM_ALERT_THROTTLE_SECONDS = int(os.getenv("TELEGRAM_ALERT_THROTTLE_SECONDS", "900"))
KIS_SLOW_API_MS = int(os.getenv("KIS_SLOW_API_MS", "3000"))
OVERDEPLOYMENT_TRIM_ENABLED = os.getenv(
    "OVERDEPLOYMENT_TRIM_ENABLED", "false"
).strip().lower() in {"1", "true", "yes", "on"}
OVERDEPLOYMENT_TRIM_TARGET_PCT = float(
    os.getenv("OVERDEPLOYMENT_TRIM_TARGET_PCT", "0.98")
)
_alert_last_sent: dict[str, float] = {}


def bootstrap_vix_regime_cache(cache: MarketDataCache) -> None:
    """Inject ^VIX history for optional VIX ceiling gate (yfinance; not on KIS)."""
    global VIX_LOOKUP
    if not USE_VIX_REGIME_FILTER:
        VIX_LOOKUP = None
        return
    try:
        vix_df = fetch_vix_daily_yfinance(
            start=(datetime.now() - timedelta(days=LOOKBACK_YEARS * 365)).strftime(
                "%Y-%m-%d"
            ),
        )
        cache.inject_completed_frame(VIX_TICKER, vix_df, source="yfinance")
        VIX_LOOKUP = build_vix_regime_lookup(vix_df, max_vix=VIX_REGIME_MAX)
        print(
            f"  -> VIX regime cache: {len(VIX_LOOKUP)} days "
            f"(block BUY when close > {VIX_REGIME_MAX:.0f})"
        )
    except Exception as exc:
        VIX_LOOKUP = None
        print(f"[WARN] VIX regime bootstrap failed ({exc}) — filter disabled")


def _resolve_kis_order_type() -> str:
    explicit = os.getenv("KIS_ORDER_TYPE", "").strip().lower()
    if explicit in {"limit", "market"}:
        return explicit
    return KIS_ENV.default_order_type


KIS_ORDER_TYPE = _resolve_kis_order_type()

EXECUTION_SETTINGS = ExecutionSettings.from_env()
TRADE_LOG = TradeLogWriter(TRADE_LOG_FILE)
RISK_GUARD = RiskGuard(EXECUTION_SETTINGS)
ORDER_RETRY_QUEUE = OrderRetryQueue()

logger = logging.getLogger(__name__)


def _telegram_enabled() -> bool:
    return TelegramConfig.from_env().enabled


def _run_telegram(coro) -> bool:
    """Run an async Telegram coroutine from sync code; no-op when alerts disabled."""
    if not _telegram_enabled():
        return True

    try:
        result = asyncio.run(coro)
        if result is None:
            logger.error("Telegram dispatch failed: send returned no message")
            _, newly = update_from_issue_flags(telegram_failure=True)
            if newly:
                for reason in newly:
                    logger.critical("[SAFETY/LATCH] %s", reason)
            return False
        _persist_heartbeat(touch_telegram=True)
        update_from_issue_flags(telegram_failure=False)
        return True
    except Exception as exc:
        logger.error("Telegram dispatch failed: %s", exc)
        _, newly = update_from_issue_flags(telegram_failure=True)
        if newly:
            for reason in newly:
                logger.critical("[SAFETY/LATCH] %s", reason)
        return False


def _dispatch_trade_report(
    ticker: str,
    action: str,
    quantity: int,
    price: float,
    execution_time: datetime,
    *,
    fill_status: str = "FILLED",
) -> None:
    logger.info(
        "[TRADE/%s] %s %s qty=%s @ $%.2f",
        fill_status,
        action,
        ticker,
        quantity,
        price,
    )
    if not _telegram_enabled():
        logger.debug("USE_TELEGRAM_ALERTS=false — trade report logged locally only")
        return

    _run_telegram(
        send_trade_report(
            ticker,
            action,
            quantity,
            price,
            execution_time,
        )
    )
    logger.info("Telegram trade report sent for %s %s", action, ticker)


def _is_transient_kis_failure(exc: BaseException) -> bool:
    if is_retryable_request_error(exc):
        return True
    text = str(exc)
    return "500 Server Error" in text or "502 " in text or "503 " in text


def _dispatch_system_alert(
    level: str,
    message: str,
    *,
    telegram: bool | None = None,
) -> None:
    level_upper = level.upper()
    log_fn = {
        "CRITICAL": logger.critical,
        "WARNING": logger.warning,
        "INFO": logger.info,
    }.get(level_upper, logger.info)
    log_fn("[ALERT/%s] %s", level_upper, message)

    if not _telegram_enabled():
        logger.debug("USE_TELEGRAM_ALERTS=false — system alert logged locally only")
        return

    send_telegram = telegram
    if send_telegram is None:
        send_telegram = level_upper != "WARNING" or is_us_regular_market_hours()
    if not send_telegram:
        logger.debug("Outside RTH — %s alert logged locally only (no Telegram)", level_upper)
        return

    if level_upper == "CRITICAL" and TELEGRAM_ALERT_THROTTLE_SECONDS > 0:
        throttle_key = message[:120]
        now = time.time()
        last = _alert_last_sent.get(throttle_key, 0.0)
        if now - last < TELEGRAM_ALERT_THROTTLE_SECONDS:
            logger.warning(
                "Throttled duplicate CRITICAL Telegram alert (%ds): %s",
                TELEGRAM_ALERT_THROTTLE_SECONDS,
                throttle_key[:80],
            )
            return
        _alert_last_sent[throttle_key] = now

    _run_telegram(send_system_alert(level_upper, message))
    _persist_heartbeat(touch_telegram=True)


def _persist_heartbeat(
    states: dict[str, Any] | None = None,
    *,
    touch_loop: bool = False,
    touch_broker: bool = False,
    touch_reconcile: bool = False,
    touch_telegram: bool = False,
    touch_eod: bool = False,
) -> None:
    hb = HeartbeatState.load()
    if touch_loop:
        hb.touch_loop()
    if touch_broker:
        hb.touch_broker_api()
    if touch_reconcile:
        hb.touch_reconcile()
    if touch_telegram:
        hb.touch_telegram()
    if touch_eod:
        hb.touch_eod_report()
    hb.active_kill_switches = describe_active_switches()
    if states is not None:
        update_pending_order_snapshot(states, WATCHLIST, hb)
        update_holdings_mismatch(states, WATCHLIST, hb)
        from analytics import is_us_regular_market_hours

        flags = issue_flags_from_heartbeat(
            hb,
            require_rth_activity=is_us_regular_market_hours(),
        )
        _, newly = update_from_issue_flags(**flags)
        if newly:
            for reason in newly:
                logger.critical("[SAFETY/LATCH] %s", reason)
                blocked = "New BUY orders blocked." if "alert only" not in reason else "Buys continue."
                _dispatch_system_alert(
                    "CRITICAL",
                    f"Safety latch — {reason}. {blocked}",
                    telegram=True,
                )
    hb.save()


def _handle_trade_fill(
    ticker: str,
    side: str,
    quantity: int,
    fill_price: float,
    status: str,
) -> None:
    action = "SELL" if side in {"SELL", "DYNAMIC_ATR_SELL"} else "BUY"
    _dispatch_trade_report(
        ticker,
        action,
        quantity,
        fill_price,
        datetime.now(),
        fill_status=status,
    )


def _is_auth_failure(exc: BaseException) -> bool:
    text = str(exc).lower()
    if any(
        keyword in text
        for keyword in (
            "401",
            "403",
            "unauthorized",
            "authentication",
            "token issuance",
            "access_token",
        )
    ):
        return True
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    return status_code in {401, 403}


FILL_MONITOR = OrderFillMonitor(
    EXECUTION_SETTINGS,
    TRADE_LOG,
    on_fill=_handle_trade_fill,
    on_alert=_dispatch_system_alert,
)

_reconciliation_engine = PortfolioReconciliationEngine(WATCHLIST)
_execution_gatekeeper = LiveExecutionGatekeeper()
_rth_gate = RegularHoursGate()


def validate_environment() -> None:
    """Ensure all required KIS credentials are present in the environment."""
    missing = [
        name
        for name, value in {
            "KIS_APP_KEY": APP_KEY,
            "KIS_APP_SECRET": APP_SECRET,
            "KIS_CANO": CANO,
            "KIS_ACNT_PRDT_CD": ACNT_PRDT_CD,
        }.items()
        if not value
    ]
    if missing:
        raise RuntimeError(
            "Missing required environment variables: "
            + ", ".join(missing)
            + ". Create a .env file with these keys before running."
        )

    unknown = validate_watchlist_routing(WATCHLIST)
    if unknown:
        raise RuntimeError(
            f"Watchlist tickers missing MARKET_META routing: {', '.join(unknown)}"
        )
    if USE_SPY_MARKET_FILTER and BENCHMARK_TICKER not in MARKET_META:
        raise RuntimeError(
            f"SPY market filter enabled but {BENCHMARK_TICKER} is missing MARKET_META routing."
        )
    if USE_QQQ_REGIME_FILTER and SECONDARY_BENCHMARK_TICKER not in MARKET_META:
        raise RuntimeError(
            f"QQQ regime filter enabled but {SECONDARY_BENCHMARK_TICKER} is missing MARKET_META routing."
        )

    momentum_warn = MomentumRankSettings.warn_if_env_enhanced_ignored()
    if momentum_warn:
        print(f"[WARN] {momentum_warn}")

    validate_kis_live_guard(
        KIS_ENV,
        dry_run=is_dry_run_mode(),
        capital_at_risk=CAPITAL_AT_RISK,
    )
    validate_live_account_requirements(
        KIS_ENV,
        dry_run=is_dry_run_mode(),
        capital_at_risk=CAPITAL_AT_RISK,
        execution_settings=EXECUTION_SETTINGS,
    )


class KISApiClient:
    """Minimal KIS Open API client for US mock trading."""

    def __init__(self) -> None:
        self._access_token: str | None = None
        self._token_expires_at: datetime | None = None

    def _load_cached_token(self) -> bool:
        if not os.path.exists(TOKEN_CACHE_FILE):
            return False

        with open(TOKEN_CACHE_FILE, "r", encoding="utf-8") as handle:
            payload = json.load(handle)

        expires_at = datetime.fromisoformat(payload["expires_at"])
        if datetime.now() >= expires_at:
            return False

        self._access_token = payload["access_token"]
        self._token_expires_at = expires_at
        return True

    def _save_cached_token(self) -> None:
        if not self._access_token or not self._token_expires_at:
            return

        payload = {
            "access_token": self._access_token,
            "expires_at": self._token_expires_at.isoformat(),
        }
        target = Path(TOKEN_CACHE_FILE)
        directory = str(target.parent) if str(target.parent) not in {"", "."} else "."
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(
            prefix=".kis_token_cache.",
            suffix=".tmp",
            dir=directory,
            text=True,
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, target)
            if os.name != "nt":
                os.chmod(target, 0o600)
        except Exception:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise

    def get_access_token(self) -> str:
        if self._access_token and self._token_expires_at and datetime.now() < self._token_expires_at:
            return self._access_token

        if self._load_cached_token():
            return self._access_token  # type: ignore[return-value]

        url = f"{BASE_URL}{TOKEN_PATH}"
        body = {
            "grant_type": "client_credentials",
            "appkey": APP_KEY,
            "appsecret": APP_SECRET,
        }
        response = kis_request(
            "POST",
            url,
            label="token",
            json=body,
            timeout=KIS_REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        payload = response.json()

        if payload.get("access_token") is None:
            raise RuntimeError(f"Token issuance failed: {payload}")

        self._access_token = payload["access_token"]
        expires_in = int(payload.get("expires_in", 86400))
        self._token_expires_at = datetime.now() + timedelta(seconds=expires_in - 60)
        self._save_cached_token()
        return self._access_token

    def _build_headers(
        self,
        tr_id: str,
        include_hashkey: bool = False,
        hashkey: str = "",
    ) -> dict[str, str]:
        token = self.get_access_token()
        headers = {
            "content-type": "application/json; charset=utf-8",
            "authorization": f"Bearer {token}",
            "appkey": APP_KEY,  # type: ignore[dict-item]
            "appsecret": APP_SECRET,  # type: ignore[dict-item]
            "tr_id": tr_id,
            "custtype": "P",
        }
        if include_hashkey:
            headers["hashkey"] = hashkey
        return headers

    def _kis_get_with_retry(
        self,
        *,
        path: str,
        tr_id: str,
        params: dict[str, Any],
        label: str,
        error_prefix: str,
        max_retries: int = KIS_ORDER_MAX_RETRIES,
    ) -> dict[str, Any]:
        """GET a KIS endpoint with exponential backoff on transient HTTP failures."""
        url = f"{BASE_URL}{path}"
        last_error: requests.RequestException | None = None

        for attempt in range(max_retries):
            try:
                response = kis_request(
                    "GET",
                    url,
                    label=label,
                    headers=self._build_headers(tr_id),
                    params=params,
                    timeout=KIS_REQUEST_TIMEOUT_SECONDS,
                )
                response.raise_for_status()
                payload = response.json()
                if payload.get("rt_cd") not in (None, "0"):
                    raise RuntimeError(
                        f"{error_prefix}: "
                        f"{payload.get('msg_cd')} | {payload.get('msg1')}"
                    )
                return payload
            except requests.RequestException as exc:
                last_error = exc
                if not is_retryable_request_error(exc) or attempt >= max_retries - 1:
                    raise
                wait_seconds = KIS_ORDER_RETRY_BACKOFF_SECONDS * (2**attempt)
                print(
                    f"[KIS/RETRY] {label} attempt {attempt + 2}/{max_retries} "
                    f"in {wait_seconds:.1f}s — {exc}"
                )
                time.sleep(wait_seconds)

        if last_error is not None:
            raise last_error
        raise RuntimeError(f"{error_prefix}: unknown error")

    def get_hashkey(self, body: dict[str, Any]) -> str:
        """Issue a KIS hashkey; retry transient HTTP 5xx (common on VTS)."""
        url = f"{BASE_URL}{HASHKEY_PATH}"
        token = self.get_access_token()
        headers = {
            "content-type": "application/json; charset=utf-8",
            "authorization": f"Bearer {token}",
            "appkey": APP_KEY,
            "appsecret": APP_SECRET,
        }
        last_error: BaseException | None = None
        for attempt in range(KIS_ORDER_MAX_RETRIES):
            try:
                response = kis_request(
                    "POST",
                    url,
                    label="hashkey",
                    headers=headers,
                    json=body,
                    timeout=KIS_REQUEST_TIMEOUT_SECONDS,
                )
                response.raise_for_status()
                payload = response.json()
                hashkey = payload.get("HASH")
                if not hashkey:
                    raise RuntimeError(f"Hashkey issuance failed: {payload}")
                return hashkey
            except (RuntimeError, requests.RequestException) as exc:
                last_error = exc
                if (
                    not is_retryable_request_error(exc)
                    and "500 Server Error" not in str(exc)
                ) or attempt >= KIS_ORDER_MAX_RETRIES - 1:
                    raise
                wait_seconds = KIS_ORDER_RETRY_BACKOFF_SECONDS * (2**attempt)
                print(
                    f"[KIS/RETRY] hashkey attempt {attempt + 2}/"
                    f"{KIS_ORDER_MAX_RETRIES} in {wait_seconds:.1f}s — {exc}"
                )
                time.sleep(wait_seconds)
        if last_error is not None:
            raise last_error
        raise RuntimeError("Hashkey issuance failed: unknown error")

    def _fetch_daily_price_batch(
        self,
        ticker: str,
        excd: str,
        bymd: str,
        *,
        max_retries: int = 3,
    ) -> list[dict[str, Any]]:
        url = f"{BASE_URL}{DAILY_PRICE_PATH}"
        params = {
            "AUTH": "",
            "EXCD": excd,
            "SYMB": ticker,
            "GUBN": "0",
            "BYMD": bymd,
            "MODP": "1",
        }

        last_error: requests.RequestException | None = None
        for attempt in range(max_retries):
            try:
                response = kis_request(
                    "GET",
                    url,
                    label=f"dailyprice:{ticker}",
                    headers=self._build_headers(TR_ID_DAILY_PRICE),
                    params=params,
                    timeout=KIS_REQUEST_TIMEOUT_SECONDS,
                )
                response.raise_for_status()
                payload = response.json()

                if payload.get("rt_cd") not in (None, "0"):
                    raise RuntimeError(
                        f"Daily price API error for {ticker}: "
                        f"{payload.get('msg_cd')} | {payload.get('msg1')}"
                    )

                return payload.get("output2") or []
            except requests.RequestException as exc:
                last_error = exc
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status is not None and status >= 500 and attempt < max_retries - 1:
                    wait_seconds = float(
                        os.getenv("KIS_DAILYPRICE_RETRY_BACKOFF_SECONDS", "2.0")
                    ) * (2**attempt)
                    print(
                        f"[WARN] KIS dailyprice {status} for {ticker} "
                        f"(BYMD={bymd}) - retry {attempt + 2}/{max_retries} in {wait_seconds:.0f}s"
                    )
                    time.sleep(wait_seconds)
                    continue
                raise

        if last_error is not None:
            raise last_error
        return []

    def fetch_us_daily_bars(
        self,
        ticker: str,
        excd: str,
        target_bars: int = TARGET_BARS,
    ) -> pd.DataFrame:
        """Fetch US daily OHLCV via TR ID HHDFS76240000 with pagination."""
        collected: list[dict[str, Any]] = []
        bymd = datetime.now().strftime("%Y%m%d")

        while len(collected) < target_bars:
            try:
                batch = self._fetch_daily_price_batch(ticker, excd, bymd)
            except requests.RequestException as exc:
                if len(collected) >= MIN_DATA_BARS:
                    print(
                        f"[WARN] KIS pagination halted for {ticker} with "
                        f"{len(collected)} rows ({exc})"
                    )
                    break
                raise

            if not batch:
                break

            collected.extend(batch)

            oldest = batch[-1].get("xymd") or batch[-1].get("stck_bsop_date")
            if not oldest:
                break

            oldest_dt = datetime.strptime(str(oldest), "%Y%m%d")
            bymd = (oldest_dt - timedelta(days=1)).strftime("%Y%m%d")
            time.sleep(0.25)

            if len(batch) < 50:
                break

        if not collected:
            raise RuntimeError(f"No daily price data returned for {ticker} ({excd}).")

        df = _parse_kis_daily_output(collected)
        df = df.drop_duplicates(subset=["Date"]).sort_values("Date").tail(target_bars)
        return df.reset_index(drop=True)

    def fetch_us_daily_latest(
        self,
        ticker: str,
        excd: str,
    ) -> pd.DataFrame:
        """Fetch only the most recent daily price page (single API call)."""
        bymd = datetime.now().strftime("%Y%m%d")
        batch = self._fetch_daily_price_batch(ticker, excd, bymd)
        if not batch:
            return pd.DataFrame(columns=["Date", "Open", "High", "Low", "Close", "Volume"])
        return _parse_kis_daily_output(batch)

    def place_us_order(
        self,
        side: str,
        ticker: str,
        ovrs_excg_cd: str,
        quantity: int,
        price: float = 0.0,
    ) -> dict[str, Any]:
        """Submit a US equity order with KIS hashkey validation."""
        if quantity <= 0:
            raise ValueError("Order quantity must be greater than zero.")

        tr_id = TR_ID_US_BUY if side.upper() == "BUY" else TR_ID_US_SELL
        order_body = {
            "CANO": CANO,
            "ACNT_PRDT_CD": ACNT_PRDT_CD,
            "OVRS_EXCG_CD": ovrs_excg_cd,
            "PDNO": ticker,
            "ORD_QTY": str(quantity),
            "OVRS_ORD_UNPR": "0" if price <= 0 else f"{price:.2f}",
            "ORD_SVR_DVSN_CD": "0",
            "ORD_DVSN": "01" if price <= 0 else "00",
        }

        hashkey = self.get_hashkey(order_body)
        url = f"{BASE_URL}{ORDER_PATH}"
        response = kis_request(
            "POST",
            url,
            label=f"order:{side}:{ticker}",
            headers=self._build_headers(tr_id, include_hashkey=True, hashkey=hashkey),
            json=order_body,
            timeout=KIS_REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        payload = response.json()

        if payload.get("rt_cd") not in (None, "0"):
            raise RuntimeError(
                f"Order rejected for {ticker}: "
                f"{payload.get('msg_cd')} | {payload.get('msg1')}"
            )

        return payload

    def fetch_overseas_present_balance(
        self,
        natn_cd: str = "840",
        wcrc_frcr_dvsn_cd: str = "02",
        tr_mket_cd: str = "00",
        inqr_dvsn_cd: str = "00",
    ) -> dict[str, Any]:
        """Fetch overseas mock account balance/deposit via inquire-present-balance."""
        params = {
            "CANO": CANO,
            "ACNT_PRDT_CD": ACNT_PRDT_CD,
            "WCRC_FRCR_DVSN_CD": wcrc_frcr_dvsn_cd,
            "NATN_CD": natn_cd,
            "TR_MKET_CD": tr_mket_cd,
            "INQR_DVSN_CD": inqr_dvsn_cd,
        }
        return self._kis_get_with_retry(
            path=PRESENT_BALANCE_PATH,
            tr_id=TR_ID_US_PRESENT_BALANCE,
            params=params,
            label="present-balance",
            error_prefix="Present balance API error",
        )

    def fetch_overseas_inquire_balance(
        self,
        ovrs_excg_cd: str,
        tr_crcy_cd: str = "USD",
    ) -> dict[str, Any]:
        """Fetch overseas equity holdings via inquire-balance (ovrs_cblc_qty)."""
        params = {
            "CANO": CANO,
            "ACNT_PRDT_CD": ACNT_PRDT_CD,
            "OVRS_EXCG_CD": ovrs_excg_cd,
            "TR_CRCY_CD": tr_crcy_cd,
            "CTX_AREA_FK200": "",
            "CTX_AREA_NK200": "",
        }
        return self._kis_get_with_retry(
            path=INQUIRE_BALANCE_PATH,
            tr_id=TR_ID_US_INQUIRE_BALANCE,
            params=params,
            label=f"inquire-balance:{ovrs_excg_cd}",
            error_prefix="Inquire balance API error",
        )

    def fetch_overseas_order_ccnl(
        self,
        ord_strt_dt: str,
        ord_end_dt: str,
        pdno: str = "",
        ovrs_excg_cd: str = "",
        sll_buy_dvsn: str = "00",
        ccld_nccs_dvsn: str = "00",
    ) -> list[dict[str, Any]]:
        """Fetch overseas order/fill rows for the given NY order-date window."""
        params = {
            "CANO": CANO,
            "ACNT_PRDT_CD": ACNT_PRDT_CD,
            "PDNO": pdno,
            "ORD_STRT_DT": ord_strt_dt,
            "ORD_END_DT": ord_end_dt,
            "SLL_BUY_DVSN": sll_buy_dvsn,
            "CCLD_NCCS_DVSN": ccld_nccs_dvsn,
            "OVRS_EXCG_CD": ovrs_excg_cd,
            "SORT_SQN": "DS",
            "ORD_DT": "",
            "ORD_GNO_BRNO": "",
            "ODNO": "",
            "CTX_AREA_NK200": "",
            "CTX_AREA_FK200": "",
        }
        payload = self._kis_get_with_retry(
            path=INQUIRE_CCNL_PATH,
            tr_id=TR_ID_US_CCNL,
            params=params,
            label=f"ccnl:{pdno or 'all'}",
            error_prefix="Order ccnl inquiry failed",
        )
        output = payload.get("output") or []
        if isinstance(output, dict):
            return [output]
        if isinstance(output, list):
            return [row for row in output if isinstance(row, dict)]
        return []

    def fetch_overseas_open_orders(
        self,
        ovrs_excg_cd: str = "NASD",
        sort_sqn: str = "DS",
    ) -> list[dict[str, Any]]:
        """Fetch open (unfilled) overseas orders for an exchange bucket."""
        params = {
            "CANO": CANO,
            "ACNT_PRDT_CD": ACNT_PRDT_CD,
            "OVRS_EXCG_CD": ovrs_excg_cd,
            "SORT_SQN": sort_sqn,
            "CTX_AREA_FK200": "",
            "CTX_AREA_NK200": "",
        }
        payload = self._kis_get_with_retry(
            path=INQUIRE_NCCS_PATH,
            tr_id=TR_ID_US_NCCS,
            params=params,
            label=f"nccs:{ovrs_excg_cd}",
            error_prefix="Open-order inquiry failed",
        )
        output = payload.get("output") or []
        if isinstance(output, dict):
            return [output]
        if isinstance(output, list):
            return [row for row in output if isinstance(row, dict)]
        return []

    def cancel_overseas_order(
        self,
        ticker: str,
        orgn_odno: str,
        quantity: int,
    ) -> dict[str, Any]:
        """Cancel an open overseas limit order."""
        ovrs_excg_cd = MARKET_META[ticker]["ovrs_excg_cd"]
        order_body = {
            "CANO": CANO,
            "ACNT_PRDT_CD": ACNT_PRDT_CD,
            "OVRS_EXCG_CD": ovrs_excg_cd,
            "PDNO": ticker,
            "ORGN_ODNO": orgn_odno,
            "RVSE_CNCL_DVSN_CD": "02",
            "ORD_QTY": str(quantity),
            "OVRS_ORD_UNPR": "0",
            "MGCO_APTM_ODNO": "",
            "ORD_SVR_DVSN_CD": "0",
        }
        hashkey = self.get_hashkey(order_body)
        url = f"{BASE_URL}{ORDER_RVSECNCL_PATH}"
        response = kis_request(
            "POST",
            url,
            label=f"cancel:{ticker}",
            headers=self._build_headers(TR_ID_US_CANCEL, include_hashkey=True, hashkey=hashkey),
            json=order_body,
            timeout=KIS_REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("rt_cd") not in (None, "0"):
            raise RuntimeError(
                f"Cancel rejected for {ticker}: "
                f"{payload.get('msg_cd')} | {payload.get('msg1')}"
            )
        return payload


def print_mock_account_balance(client: KISApiClient) -> None:
    print("Fetching mock account balance/deposit (inquire-present-balance)...")
    payload = client.fetch_overseas_present_balance(natn_cd="840")
    summary = summarize_overseas_present_balance(payload)

    print("-" * 88)
    print("MOCK ACCOUNT BALANCE / DEPOSIT".center(88))
    print("-" * 88)
    print(f"Account (CANO)       : {CANO}-{ACNT_PRDT_CD}")
    print(f"TR ID                : {TR_ID_US_PRESENT_BALANCE}")
    print(f"Total Asset (KRW)    : {summary['total_asset_krw']:,.0f}")
    print(f"Total Deposit (KRW)  : {summary['total_deposit_krw']:,.0f}")
    print(f"Withdrawable (KRW)   : {summary['withdrawable_krw']:,.0f}")
    print(f"Usable Foreign Cash  : {summary['usable_foreign_cash']:,.2f}")
    print(f"Foreign Deposit (USD): {summary['foreign_deposit_usd']:,.2f}")
    print(f"Withdrawable (USD)   : {summary['withdrawable_foreign_usd']:,.2f}")
    print("-" * 88)


def log_configured_capital_model() -> None:
    print("-" * 88)
    print("CAPITAL MODEL - TICKER-ISOLATED REGIMES".center(88))
    print("-" * 88)
    print(f"Capital At Risk      : ${CAPITAL_AT_RISK:,.2f}")
    if DEPLOYMENT.is_dual:
        print(
            f"Legacy Capital Slice : ${LEGACY_CAPITAL_AT_RISK:,.2f} "
            f"({DEPLOYMENT.legacy_capital_pct:.0f}%)"
        )
        print(
            f"Top3 Capital Slice   : "
            f"${scaled_capital(CAPITAL_AT_RISK, DEPLOYMENT.top3_capital_fraction()):,.2f} "
            f"({DEPLOYMENT.top3_capital_pct:.0f}%)"
        )
    print(f"Risk Per Trade       : {RISK_PER_TRADE * 100:.1f}%")
    if OVERDEPLOYMENT_TRIM_ENABLED:
        print(
            f"Over-Deploy Trim     : enabled "
            f"(target {OVERDEPLOYMENT_TRIM_TARGET_PCT * 100:.0f}% of cap at RTH)"
        )
    for ticker in WATCHLIST:
        cfg = StrategyConfigMapper.for_ticker(ticker)
        print(
            f"{ticker:<6} SMA={cfg.sma_period} RSI>={cfg.rsi_buy_threshold:.0f} "
            f"Vol={cfg.volume_threshold:.1f}x ATR={cfg.atr_multiplier:.1f} "
            f"TrendFilter={cfg.use_trend_filter}"
        )
    print(
        "Order Placement      : Not gated on balance inquiry; "
        "mock VTS suffix mismatches are ignored."
    )
    print("-" * 88)


def try_print_mock_account_balance(client: KISApiClient) -> None:
    try:
        print_mock_account_balance(client)
    except requests.RequestException as exc:
        logger.warning("Startup balance inquiry failed (network): %s", exc)
    except Exception as exc:
        logger.warning("Startup balance inquiry failed: %s", exc, exc_info=True)


def _parse_kis_daily_output(rows: list[dict[str, Any]]) -> pd.DataFrame:
    records: list[dict[str, Any]] = []

    for row in rows:
        date_raw = row.get("xymd") or row.get("stck_bsop_date")
        if not date_raw:
            continue

        date_str = pd.Timestamp(str(date_raw)).strftime("%Y-%m-%d")
        records.append(
            {
                "Date": date_str,
                "Open": float(row.get("open") or row.get("stck_oprc") or 0),
                "High": float(row.get("high") or row.get("stck_hgpr") or 0),
                "Low": float(row.get("low") or row.get("stck_lwpr") or 0),
                "Close": float(row.get("clos") or row.get("stck_clpr") or 0),
                "Volume": float(row.get("tvol") or row.get("acml_vol") or 0),
            }
        )

    if not records:
        raise ValueError("Unable to parse KIS daily price rows.")

    return pd.DataFrame(records)


def _sync_ticker_state(
    states: dict[str, Any],
    ticker: str,
    runtime: PositionState,
    engine: LiveSignalEngine,
) -> None:
    """Update in-memory state; cycle-end or order paths flush to disk."""
    states[ticker] = engine.dump_state(runtime)


def _failed_order_key(signal: str, bar_date: str) -> str:
    return f"{signal}:{bar_date}"


def _resolve_execution_quantity(
    signal: str,
    proposed_size: int,
    runtime: PositionState,
    *,
    cycle: dict[str, Any] | None = None,
) -> int:
    if signal in {"BUY", "SCALE_IN_BUY"}:
        return max(int(proposed_size), 0)

    if signal == "PARTIAL_SELL":
        sell_qty = int(proposed_size or 0)
        if sell_qty <= 0 and cycle:
            sell_qty = int(cycle.get("signal_result", {}).get("sell_quantity") or 0)
        return min(max(sell_qty, 0), max(int(runtime.held_quantity or 0), 0))

    if signal in {"SELL", "DYNAMIC_ATR_SELL"}:
        return max(int(runtime.held_quantity), 0)

    return 0


def _dispatchable_signal(signal: str) -> bool:
    return signal in {
        "BUY",
        "SCALE_IN_BUY",
        "SELL",
        "DYNAMIC_ATR_SELL",
        "PARTIAL_SELL",
    }


def _broker_side_for_signal(signal: str) -> str:
    if signal in {"BUY", "SCALE_IN_BUY"}:
        return "BUY"
    return "SELL"


def execute_broker_order(
    client: KISApiClient,
    ticker: str,
    signal: str,
    quantity: int,
    reference_price: float,
    *,
    emergency_liquidation_sell: bool = False,
) -> dict[str, Any]:
    side = _broker_side_for_signal(signal)
    block = check_order_placement_allowed(
        side,
        emergency_liquidation_sell=emergency_liquidation_sell,
    )
    if block:
        print(f"[GATE/KILL] {ticker} {side} blocked — {block}")
        return {"rt_cd": "0", "skipped": True, "reason": block}
    if is_dry_run_mode():
        odno = f"DRY-{uuid.uuid4().hex[:8].upper()}"
        print(
            f"[DRY-RUN] {side} {ticker} | qty={quantity} | "
            f"ref={reference_price:.2f} | odno={odno} (no KIS API call)"
        )
        return {
            "rt_cd": "0",
            "dry_run": True,
            "msg1": "DRY_RUN simulated order",
            "output": {"ODNO": odno},
        }

    ovrs_excg_cd = MARKET_META[ticker]["ovrs_excg_cd"]
    use_limit = KIS_ORDER_TYPE == "limit"
    buffer_bps = limit_buffer_bps_for_ticker(ticker, EXECUTION_SETTINGS)
    order_price = (
        limit_order_price(side, reference_price, buffer_bps) if use_limit else 0.0
    )
    order_kind = "limit order" if use_limit else "market order"
    price_suffix = f" @{order_price:.2f}" if use_limit else ""

    if side == "BUY" and quantity > 0:
        print(
            f"[KIS ORDER] BUY  {ticker} | qty={quantity} | {order_kind}{price_suffix} | "
            f"tr_id={TR_ID_US_BUY} | signal={signal}"
        )
        return _place_order_with_retries(
            client,
            side="BUY",
            ticker=ticker,
            ovrs_excg_cd=ovrs_excg_cd,
            quantity=quantity,
            order_price=order_price,
        )

    if side == "SELL" and quantity > 0:
        print(
            f"[KIS ORDER] SELL {ticker} | qty={quantity} | close-position | "
            f"{order_kind}{price_suffix} | tr_id={TR_ID_US_SELL} | signal={signal}"
        )
        return _place_order_with_retries(
            client,
            side="SELL",
            ticker=ticker,
            ovrs_excg_cd=ovrs_excg_cd,
            quantity=quantity,
            order_price=order_price,
        )

    print(f"[KIS ORDER] NO ACTION | {ticker} | signal={signal} | qty={quantity}")
    return {"rt_cd": "0", "skipped": True}


def _find_order_after_ambiguous_submit(
    client: KISApiClient,
    *,
    ticker: str,
    side: str,
    ovrs_excg_cd: str,
) -> dict[str, Any] | None:
    """Return a synthetic accepted payload when the order is resting at the broker."""
    try:
        rows = client.fetch_overseas_open_orders(ovrs_excg_cd=ovrs_excg_cd)
    except Exception as exc:  # noqa: BLE001 — lookup failure must not trigger a resubmit
        print(f"[ORDER/RECOVER] {ticker} open-order lookup failed: {exc}")
        return None
    found = find_open_broker_order(rows, ticker=ticker, side=side)
    if not found:
        return None
    print(
        f"[ORDER/RECOVER] {ticker} {side} found at broker odno={found['odno']} "
        "after ambiguous submit error — not resubmitting"
    )
    return {"rt_cd": "0", "recovered": True, "output": {"ODNO": found["odno"]}}


def _place_order_with_retries(
    client: KISApiClient,
    *,
    side: str,
    ticker: str,
    ovrs_excg_cd: str,
    quantity: int,
    order_price: float,
) -> dict[str, Any]:
    last_exc: BaseException | None = None
    for attempt in range(KIS_ORDER_MAX_RETRIES):
        try:
            return client.place_us_order(
                side=side,
                ticker=ticker,
                ovrs_excg_cd=ovrs_excg_cd,
                quantity=quantity,
                price=order_price,
            )
        except (RuntimeError, requests.RequestException) as exc:
            last_exc = exc
            if not is_retryable_request_error(exc) or attempt >= KIS_ORDER_MAX_RETRIES - 1:
                raise
            if request_may_have_reached_server(exc):
                recovered = _find_order_after_ambiguous_submit(
                    client, ticker=ticker, side=side, ovrs_excg_cd=ovrs_excg_cd
                )
                if recovered is not None:
                    return recovered
                # Order may have filled instantly; the retry queue re-checks
                # broker holdings against the pre-submit qty before resubmitting.
                raise
            wait_seconds = KIS_ORDER_RETRY_BACKOFF_SECONDS * (2**attempt)
            print(
                f"[ORDER/RETRY] {ticker} {side} attempt {attempt + 2}/"
                f"{KIS_ORDER_MAX_RETRIES} in {wait_seconds:.1f}s — {exc}"
            )
            time.sleep(wait_seconds)

    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"Order placement failed for {ticker}")


def _finalize_order_acceptance(
    *,
    ticker: str,
    signal: str,
    execution_qty: int,
    reference_price: float,
    order_payload: dict[str, Any],
    runtime: PositionState,
    engine: LiveSignalEngine,
    states: dict[str, Any],
    ledger: PortfolioLedger,
    reason_prefix: str = "",
) -> None:
    odno = extract_order_odno(order_payload)
    side = _broker_side_for_signal(signal)
    tracked_side = signal if signal in {"PARTIAL_SELL", "SCALE_IN_BUY"} else side
    buffer_bps = limit_buffer_bps_for_ticker(ticker, EXECUTION_SETTINGS)
    order_price = (
        limit_order_price(side, reference_price, buffer_bps)
        if KIS_ORDER_TYPE == "limit"
        else 0.0
    )
    submitted_at = datetime.now().isoformat(timespec="seconds")
    if odno:
        assign_open_order(
            runtime,
            odno=odno,
            side=tracked_side,
            qty=execution_qty,
            price=order_price,
            submitted_at=submitted_at,
        )
    else:
        runtime.pending_order = True
        runtime.open_order_side = tracked_side
        runtime.open_order_qty = execution_qty
        runtime.open_order_price = order_price
        runtime.open_order_submitted_at = submitted_at
        runtime.open_order_base_qty = int(runtime.held_quantity or 0)
        print(f"[ORDER/WARN] {ticker} accepted without odno — fill poll via ccnl/broker")

    runtime.last_failed_order_key = None
    states[ticker] = engine.dump_state(runtime)
    save_persisted_states(states)
    TRADE_LOG.append(
        ticker=ticker,
        signal=signal,
        qty=execution_qty,
        order_price=order_price or None,
        fill_price=None,
        status="ACCEPTED",
        reason=f"{reason_prefix}odno={odno or 'unknown'}",
        cash_after=ledger.available_cash_usd,
        held_qty=int(runtime.held_quantity or 0),
    )
    print(
        f"  -> Order accepted (rt_cd=0). Awaiting fill confirmation for {ticker}: "
        f"odno={odno or 'unknown'}, side={side}, qty={execution_qty}"
    )


def register_accepted_order(
    *,
    ticker: str,
    signal: str,
    qty: int,
    reference_price: float,
    payload: dict[str, Any],
    states: dict[str, Any],
    ledger: PortfolioLedger,
    reason_prefix: str = "",
) -> None:
    """Track an order placed outside process_ticker so fill polling owns its state."""
    engine = LiveSignalEngine(ticker)
    runtime = engine.load_state(states.get(ticker, {}))
    _finalize_order_acceptance(
        ticker=ticker,
        signal=signal,
        execution_qty=qty,
        reference_price=reference_price,
        order_payload=payload,
        runtime=runtime,
        engine=engine,
        states=states,
        ledger=ledger,
        reason_prefix=reason_prefix,
    )


def _apply_dry_run_fill(
    *,
    ticker: str,
    signal: str,
    execution_qty: int,
    reference_price: float,
    runtime: PositionState,
    engine: LiveSignalEngine,
    states: dict[str, Any],
    ledger: PortfolioLedger,
    current_bar_date: str,
) -> None:
    side = _broker_side_for_signal(signal)
    buffer_bps = limit_buffer_bps_for_ticker(ticker, EXECUTION_SETTINGS)
    fill_price = (
        limit_order_price(side, reference_price, buffer_bps)
        if KIS_ORDER_TYPE == "limit"
        else reference_price
    )

    engine.apply_post_order_transition(
        runtime,
        signal=signal,
        filled_quantity=execution_qty,
        current_bar_date=current_bar_date,
        allow_crossover=True,
    )
    if signal == "BUY":
        runtime.entry_price = fill_price
        runtime.entry_bar_date = current_bar_date
        runtime.bars_held = 0
        runtime.hold_count_bar_date = current_bar_date

    runtime.last_failed_order_key = None
    states[ticker] = engine.dump_state(runtime)
    save_persisted_states(states)
    TRADE_LOG.append(
        ticker=ticker,
        signal=signal,
        qty=execution_qty,
        order_price=fill_price,
        fill_price=fill_price,
        status="DRY_RUN",
        reason="KIS_DRY_RUN instant fill",
        cash_after=ledger.available_cash_usd,
        held_qty=int(runtime.held_quantity or 0),
    )
    _handle_trade_fill(ticker, side, execution_qty, fill_price, "DRY_RUN")
    print(
        f"[DRY-RUN/FILL] {ticker} {signal} qty={execution_qty} "
        f"@ {fill_price:.2f} — state updated immediately"
    )


def dispatch_order_with_state_machine(
    client: KISApiClient,
    engine: LiveSignalEngine,
    ticker: str,
    runtime: PositionState,
    signal: str,
    proposed_size: int,
    current_bar_date: str,
    allow_crossover: bool,
    states: dict[str, Any],
    reference_price: float,
    ledger: PortfolioLedger,
) -> str:
    """
    Enforce order lifecycle:
      pending lock -> cooldown -> dispatch -> store odno -> fill poll updates state
    """
    if runtime.pending_order:
        print(f"[LOCK] {ticker} pending_order=True — signal suppressed")
        return "LOCKED"

    execution_qty = _resolve_execution_quantity(signal, proposed_size, runtime)
    if signal in {"SELL", "DYNAMIC_ATR_SELL", "PARTIAL_SELL"} and execution_qty <= 0:
        print(f"[SKIP] {ticker} liquidation skipped — no held quantity tracked")
        runtime.in_position = False
        return "HOLD"

    if signal in {"BUY", "SCALE_IN_BUY"} and execution_qty <= 0:
        print(f"[SKIP] {ticker} {signal} skipped — zero share size")
        return "HOLD"

    if not _dispatchable_signal(signal):
        return signal

    fail_key = _failed_order_key(signal, current_bar_date)
    if runtime.last_failed_order_key == fail_key:
        print(
            f"[ORDER/SKIP] {ticker} — prior rejection on {fail_key}; "
            "waiting for new bar"
        )
        return "HOLD"

    try:
        order_payload = execute_broker_order(
            client,
            ticker,
            signal,
            execution_qty,
            reference_price,
        )
    except (RuntimeError, requests.RequestException) as exc:
        runtime.last_failed_order_key = fail_key
        states[ticker] = engine.dump_state(runtime)
        save_persisted_states(states)
        TRADE_LOG.append(
            ticker=ticker,
            signal=signal,
            qty=execution_qty,
            order_price=None,
            fill_price=None,
            status="REJECTED",
            reason=str(exc),
            cash_after=ledger.available_cash_usd,
            held_qty=int(runtime.held_quantity or 0),
        )
        print(f"[ORDER/REJECTED] {ticker} {signal} qty={execution_qty} — {exc}")
        if is_retryable_request_error(exc):
            ORDER_RETRY_QUEUE.enqueue(
                PendingOrderRetry(
                    ticker=ticker,
                    signal=signal,
                    quantity=execution_qty,
                    reference_price=reference_price,
                    fail_key=fail_key,
                    current_bar_date=current_bar_date,
                    last_error=str(exc),
                    held_qty_at_submit=int(runtime.held_quantity or 0),
                )
            )
        return "HOLD"

    if order_payload.get("skipped"):
        return signal

    if str(order_payload.get("rt_cd", "")) != "0":
        runtime.last_failed_order_key = fail_key
        states[ticker] = engine.dump_state(runtime)
        save_persisted_states(states)
        TRADE_LOG.append(
            ticker=ticker,
            signal=signal,
            qty=execution_qty,
            order_price=None,
            fill_price=None,
            status="REJECTED",
            reason=f"rt_cd={order_payload.get('rt_cd')}",
            cash_after=ledger.available_cash_usd,
            held_qty=int(runtime.held_quantity or 0),
        )
        print(
            f"[ORDER/REJECTED] {ticker} {signal} qty={execution_qty} — "
            f"rt_cd={order_payload.get('rt_cd')}"
        )
        return "HOLD"

    if order_payload.get("dry_run"):
        _apply_dry_run_fill(
            ticker=ticker,
            signal=signal,
            execution_qty=execution_qty,
            reference_price=reference_price,
            runtime=runtime,
            engine=engine,
            states=states,
            ledger=ledger,
            current_bar_date=current_bar_date,
        )
        return signal

    odno = extract_order_odno(order_payload)
    _finalize_order_acceptance(
        ticker=ticker,
        signal=signal,
        execution_qty=execution_qty,
        reference_price=reference_price,
        order_payload=order_payload,
        runtime=runtime,
        engine=engine,
        states=states,
        ledger=ledger,
    )
    return "PENDING"


def _analytics_sma20(df: pd.DataFrame) -> float:
    if len(df) < ANALYTICS_SMA_PERIOD:
        return float("nan")
    return float(df["Close"].rolling(window=ANALYTICS_SMA_PERIOD).mean().iloc[-1])


def print_session_telemetry(
    ticker: str,
    cycle: dict[str, Any],
    df: pd.DataFrame,
) -> None:
    metrics = cycle["metrics"]["today"]
    signal = cycle["signal_result"]["signal"]
    close = float(metrics["close"])
    sma_20 = _analytics_sma20(df)
    rsi = float(metrics["rsi"])
    atr = float(metrics["atr"])
    volume = float(metrics["volume"])
    volume_avg_20 = float(metrics["volume_sma"])
    volume_ratio = volume / volume_avg_20 if volume_avg_20 > 0 else 0.0
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    api_ms = last_api_response_ms()
    api_suffix = f" | api_response_time={api_ms:.0f}ms" if api_ms is not None else ""
    print("-" * 88)
    print(
        f"[METRICS] {ticker} | {timestamp} | "
        f"Close={close:.2f} | SMA20={sma_20:.2f} | RSI={rsi:.2f} | "
        f"ATR_Wilder={atr:.4f} | Volume={volume:,.0f}/{volume_avg_20:,.0f} "
        f"({volume_ratio:.3f}x){api_suffix}"
    )
    print(
        f"[{ticker}] Current Close | 20 SMA | Standard RSI | Wilder's ATR | "
        f"Current Volume / 20-day Avg Volume"
    )
    print(
        f"[{ticker}] {close:.2f} | {sma_20:.2f} | {rsi:.2f} | {atr:.4f} | "
        f"{volume:,.0f} / {volume_avg_20:,.0f}"
    )
    print(f"Session Date         : {metrics['date']}")
    print(f"Bar Date             : {cycle['current_bar_date']}")
    print(f"Session Low          : {cycle['session_low']:.4f}")
    print(f"Calendar Open        : {cycle.get('calendar_open', cycle.get('market_open'))}")
    print(f"Regular Market Hours : {cycle.get('regular_market_hours', cycle.get('market_open'))}")
    print(f"Crossover Allowed    : {cycle['allow_crossover']}")
    print(
        f"SPY Regime (> {BENCHMARK_SMA_PERIOD}MA): "
        f"{'BULL' if cycle.get('market_bullish', True) else 'BEAR'}"
    )
    if cycle.get("spy_close") is not None:
        spy_sma = cycle.get("spy_sma")
        sma_text = f"{spy_sma:.2f}" if spy_sma is not None else "N/A"
        print(
            f"SPY Snapshot         : close={cycle['spy_close']:.2f} | "
            f"{BENCHMARK_SMA_PERIOD}MA={sma_text}"
        )
    print(f"Signal               : {signal}")
    print(f"Position Size (shares): {cycle['position_size']}")
    print(f"Liquidity OK         : {cycle['signal_result'].get('liquidity_ok', 'N/A')}")
    runtime = cycle["runtime_state"]
    print(
        f"Runtime Registry     : pending={runtime.get('pending_order')} | "
        f"held_qty={runtime.get('held_quantity')} | "
        f"last_processed={runtime.get('last_processed_date')}"
    )

    trigger_floor = runtime.get("trigger_floor")
    if trigger_floor is not None:
        try:
            floor_value = float(trigger_floor)
            distance = close - floor_value
            print(
                f"Trigger Floor Dist   : {distance:.4f} "
                f"(close={close:.2f} - floor={floor_value:.2f})"
            )
        except (TypeError, ValueError):
            pass

    if cycle.get("eod_atr_stops"):
        print("ATR Stop Mode        : EOD (USE_EOD_ATR_STOPS=true — backtest parity)")

    if signal == "DYNAMIC_ATR_SELL":
        stop = cycle["signal_result"].get("dynamic_atr_stop") or {}
        print(
            f"ATR Stop Telemetry   : peak=${stop.get('captured_peak', 0):.2f} | "
            f"floor=${stop.get('trigger_floor', 0):.2f} | "
            f"session_low=${stop.get('session_low', cycle['session_low']):.2f}"
        )
    if cycle["signal_result"].get("intraday_atr_scan"):
        print("Intraday ATR Scan    : ACTIVE (session_low vs prior trigger_floor)")
    if cycle["signal_result"].get("blocked_signal"):
        print(
            f"RTH Blocked Signal   : {cycle['signal_result'].get('blocked_signal')} "
            f"(pre/post-market gate)"
        )
    if cycle.get("available_capital") is not None:
        print(f"Deployable Cash      : ${cycle['available_capital']:,.2f}")
    if cycle.get("portfolio_equity") is not None:
        print(f"Portfolio Equity     : ${cycle['portfolio_equity']:,.2f}")


def _watchlist_mark_prices(
    cache: MarketDataCache,
    watchlist: list[str],
) -> dict[str, float]:
    prices: dict[str, float] = {}
    for ticker in watchlist:
        try:
            frame = cache.get_frame(ticker)
            prices[ticker] = float(frame.iloc[-1]["Close"])
        except (KeyError, IndexError, TypeError, ValueError):
            continue
    return prices


def _refresh_ledger_deployable_cash(
    ledger: PortfolioLedger,
    states: dict[str, Any],
    cache: MarketDataCache,
) -> PortfolioLedger:
    """Recompute deployable cash from marks when VTS broker USD is zero."""
    prices = _watchlist_mark_prices(cache, WATCHLIST)
    marked = holdings_notional_usd(states, WATCHLIST, prices)
    ledger.available_cash_usd = align_deployable_cash(
        broker_cash_usd=ledger.broker_cash_usd,
        capital_at_risk=CAPITAL_AT_RISK,
        holdings_notional_usd=marked,
        fallback_cash_usd=CAPITAL_AT_RISK,
    )
    portfolio = states.setdefault("_portfolio", {})
    portfolio["available_cash_usd"] = ledger.available_cash_usd
    portfolio["marked_holdings_usd"] = marked
    return ledger


def _estimate_portfolio_equity(
    ledger: PortfolioLedger,
    states: dict[str, Any],
    cache: MarketDataCache,
) -> float:
    """Mark-to-market equity: broker cash (when known) + open position notionals.

    When VTS reports broker USD cash as 0, deployable cash is inferred as
    CAPITAL − holdings, which would cancel mark moves and pin equity at CAPITAL.
    In that case use CAPITAL_AT_RISK + unrealized PnL vs entry_price instead.
    """
    prices = _watchlist_mark_prices(cache, WATCHLIST)
    holdings_val = holdings_notional_usd(states, WATCHLIST, prices)
    if ledger.broker_cash_usd > 0:
        return ledger.broker_cash_usd + holdings_val
    unrealized = unrealized_pnl_usd(states, WATCHLIST, prices)
    return float(CAPITAL_AT_RISK) + unrealized


def _should_run_session_reconciliation(states: dict[str, Any], now: datetime) -> bool:
    """Reconcile once per calendar day; on failure retry at most every 15 minutes."""
    if not is_us_regular_market_hours(now):
        return False
    portfolio_meta = states.get("_portfolio", {})
    today = now.strftime("%Y-%m-%d")
    if portfolio_meta.get("last_reconcile_session_date") == today and not last_reconcile_failed():
        return False
    last_attempt = portfolio_meta.get("last_reconcile_attempt_at")
    if last_attempt:
        try:
            attempted = datetime.fromisoformat(str(last_attempt))
            elapsed = (now - attempted).total_seconds()
            if elapsed < RECONCILE_RETRY_COOLDOWN_SECONDS:
                return False
        except ValueError:
            pass
    return True


def run_session_reconciliation(
    client: KISApiClient,
    states: dict[str, Any],
    *,
    force: bool = False,
    cache: MarketDataCache | None = None,
) -> tuple[dict[str, Any], PortfolioLedger]:
    """Broker-vs-local sync with automatic override on quantity mismatch."""
    now = datetime.now()
    if not force and not _should_run_session_reconciliation(states, now):
        cached = states.get("_portfolio", {})
        ledger = PortfolioLedger(
            broker_cash_usd=float(cached.get("broker_cash_usd", 0.0) or 0.0),
            available_cash_usd=float(
                cached.get("available_cash_usd", CAPITAL_AT_RISK) or CAPITAL_AT_RISK
            ),
            last_reconciled_at=cached.get("last_reconciled_at"),
        )
        if cache is not None:
            ledger = _refresh_ledger_deployable_cash(ledger, states, cache)
        return states, ledger

    print("[RECONCILE] Starting broker portfolio synchronization...")
    states.setdefault("_portfolio", {})["last_reconcile_attempt_at"] = now.isoformat()
    mark_prices = _watchlist_mark_prices(cache, WATCHLIST) if cache is not None else {}
    states, ledger, report = _reconciliation_engine.reconcile(
        client,
        states,
        fallback_cash=CAPITAL_AT_RISK,
        capital_at_risk=CAPITAL_AT_RISK,
        mark_prices=mark_prices,
    )
    was_failing = last_reconcile_failed()
    record_reconcile_result(report.reconciled, report.error)
    if was_failing and report.reconciled:
        _dispatch_system_alert("INFO", "Broker reconciliation recovered — new BUYs re-enabled")
    if not report.reconciled and report.error:
        level = (
            "WARNING"
            if _is_transient_kis_failure(RuntimeError(report.error))
            or "500 Server Error" in str(report.error)
            else "CRITICAL"
        )
        _dispatch_system_alert(
            level,
            f"Broker reconciliation failed: {report.error} — new BUYs paused "
            "until the next successful reconcile",
        )
    if report.reconciled and is_us_regular_market_hours(now):
        states.setdefault("_portfolio", {})["last_reconcile_session_date"] = now.strftime(
            "%Y-%m-%d"
        )
    shadow = load_top3_state(states)
    reconcile_ownership(states, WATCHLIST, top3_active=shadow.active_tickers)
    save_persisted_states(states)
    if report.reconciled:
        _persist_heartbeat(states, touch_reconcile=True, touch_broker=True)
    return states, ledger


def _ticker_in_active_momentum(states: dict[str, Any], ticker: str) -> bool:
    portfolio = states.get("_portfolio", {})
    if not isinstance(portfolio, dict):
        return False
    active = portfolio.get("active_trade_tickers") or []
    if not isinstance(active, list):
        return False
    return ticker.upper() in {str(t).upper() for t in active}


def process_ticker(
    client: KISApiClient,
    cache: MarketDataCache,
    ticker: str,
    states: dict[str, Any],
    ledger: PortfolioLedger,
    *,
    active_trade_tickers: frozenset[str] | None = None,
    market_frame: pd.DataFrame | None = None,
    is_new_bar: bool = False,
    cycle_timestamp: datetime | None = None,
) -> str:
    """Run fetch-evaluate-execute-persist cycle for one ticker with state machine gates."""
    engine = LiveSignalEngine(ticker)
    print(f"[{datetime.now().strftime('%H:%M:%S')}] Processing ticker: {ticker}")

    if market_frame is None:
        market_frame, is_new_bar = cache.refresh_latest(ticker, now=cycle_timestamp)
    df = market_frame
    data_source = cache.get_data_source(ticker)
    refresh_kind = "new daily bar" if is_new_bar else "intraday overlay"
    print(
        f"  -> {len(df)} bars in memory ({refresh_kind}) [source={data_source}]"
    )

    ticker_state = states.get(ticker, {})
    if not isinstance(ticker_state, dict):
        ticker_state = {}

    current_price = float(df.iloc[-1]["Close"])
    current_bar_date = pd.Timestamp(df.iloc[-1]["Date"]).strftime("%Y-%m-%d")

    runtime = engine.load_state(ticker_state)
    if runtime.pending_order or runtime.open_order_id:
        broker_qty = int(
            states.get("_portfolio", {})
            .get("broker_holdings", {})
            .get(ticker, runtime.held_quantity)
            or 0
        )
        FILL_MONITOR.resolve_ticker(
            client,
            engine,
            ticker,
            runtime,
            states,
            broker_qty=broker_qty,
            cash_after=ledger.available_cash_usd,
            current_bar_date=current_bar_date,
        )
        states[ticker] = engine.dump_state(runtime)
        save_persisted_states(states)
        if runtime.pending_order:
            print(f"  -> Pending order still open for {ticker}")
            return "PENDING"
        ticker_state = states.get(ticker, engine.dump_state(runtime))

    runtime = engine.load_state(ticker_state if isinstance(ticker_state, dict) else {})
    if (
        runtime.pending_resubmit_side == "BUY"
        and int(runtime.pending_resubmit_qty or 0) > 0
        and not runtime.pending_order
    ):
        resubmit_qty = int(runtime.pending_resubmit_qty)
        runtime.pending_resubmit_side = None
        runtime.pending_resubmit_qty = 0
        _sync_ticker_state(states, ticker, runtime, engine)
        print(
            f"[RESUBMIT] {ticker} BUY qty={resubmit_qty} after limit cancel"
        )
        dispatch_order_with_state_machine(
            client,
            engine,
            ticker,
            runtime,
            "BUY",
            resubmit_qty,
            current_bar_date,
            True,
            states,
            reference_price=current_price,
            ledger=ledger,
        )
        if runtime.pending_order:
            return "PENDING"

    portfolio_equity = _estimate_portfolio_equity(ledger, states, cache)
    RISK_GUARD.update_daily_equity_anchor(states, portfolio_equity)

    legacy_fraction = DEPLOYMENT.legacy_capital_fraction()
    effective_capital = (
        LEGACY_CAPITAL_AT_RISK if DEPLOYMENT.is_dual else CAPITAL_AT_RISK
    )
    effective_cash = (
        ledger.available_cash_usd * legacy_fraction
        if DEPLOYMENT.is_dual
        else ledger.available_cash_usd
    )

    market_bullish = True
    position_size_multiplier = 1.0
    market_regime_label = "normal"
    regime_max_open_positions: int | None = None
    atr_regime_multiplier = 1.0
    spy_close: float | None = None
    spy_sma: float | None = None
    effective_risk = RISK_PER_TRADE
    if USE_SPY_MARKET_FILTER:
        try:
            spy_df = cache.get_frame(BENCHMARK_TICKER)
            qqq_df = None
            if USE_QQQ_REGIME_FILTER:
                try:
                    qqq_df = cache.get_frame(SECONDARY_BENCHMARK_TICKER)
                except KeyError:
                    print(f"[WARN] {SECONDARY_BENCHMARK_TICKER} not bootstrapped — QQQ regime skipped")
            regime, spy_close, spy_sma = market_regime_snapshot(
                spy_df,
                qqq_df,
                current_bar_date,
                sma_period=StrategyConfigMapper.MARKET_BENCHMARK_SMA_PERIOD,
                confirm_sma_period=BENCHMARK_CONFIRM_SMA_PERIOD,
                require_golden_cross=USE_REGIME_GOLDEN_CROSS,
                cautious_max_positions=REGIME_CAUTIOUS_MAX_POSITIONS,
            )
            market_bullish = regime.allow_new_buys
            position_size_multiplier = regime.position_size_multiplier
            market_regime_label = regime.label
            regime_max_open_positions = regime.max_open_positions
            atr_regime_multiplier = regime.atr_stop_multiplier
            if USE_VOL_ADJUSTED_RISK and spy_close and spy_close > 0:
                atr_series = calculate_atr(spy_df, 14)
                if len(atr_series) > 0:
                    benchmark_atr_pct = float(atr_series.iloc[-1]) / float(spy_close)
                    effective_risk = volatility_adjusted_risk_fraction(
                        RISK_PER_TRADE,
                        benchmark_atr_pct,
                        target_vol_pct=VOL_TARGET_PCT,
                    )
        except KeyError:
            print(f"[WARN] {BENCHMARK_TICKER} not bootstrapped — market filter skipped")

    if USE_VIX_REGIME_FILTER and VIX_LOOKUP:
        base = MarketRegime(
            allow_new_buys=market_bullish,
            position_size_multiplier=position_size_multiplier,
            spy_bullish=market_bullish,
            qqq_bullish=market_bullish,
            label=market_regime_label,
            max_open_positions=regime_max_open_positions,
            atr_stop_multiplier=atr_regime_multiplier,
        )
        gated = apply_vix_regime_gate(base, current_bar_date, VIX_LOOKUP)
        market_bullish = gated.allow_new_buys
        position_size_multiplier = gated.position_size_multiplier
        market_regime_label = gated.label
        regime_max_open_positions = gated.max_open_positions
        atr_regime_multiplier = gated.atr_stop_multiplier

    cycle = engine.evaluate_trading_cycle(
        df,
        runtime_state=states.get(ticker, ticker_state if isinstance(ticker_state, dict) else {}),
        capital_at_risk=effective_capital,
        risk_per_trade=effective_risk,
        now=datetime.now(),
        available_capital=effective_cash,
        portfolio_equity=portfolio_equity * legacy_fraction
        if DEPLOYMENT.is_dual
        else portfolio_equity,
        current_price=current_price,
        market_bullish=market_bullish,
        position_size_multiplier=position_size_multiplier,
        momentum_ranked_hold=_ticker_in_active_momentum(states, ticker),
        atr_regime_multiplier=atr_regime_multiplier,
        enable_scale_in=USE_SCALE_IN,
        enable_scale_out=USE_SCALE_OUT,
        entry_filter_df=df,
        entry_filter_date=current_bar_date,
    )
    cycle["market_regime"] = market_regime_label
    cycle["position_size_multiplier"] = position_size_multiplier
    cycle["effective_risk_per_trade"] = effective_risk
    cycle["spy_close"] = spy_close
    cycle["spy_sma"] = spy_sma
    cycle["available_capital"] = effective_cash
    cycle["portfolio_equity"] = (
        portfolio_equity * legacy_fraction if DEPLOYMENT.is_dual else portfolio_equity
    )
    cycle["atr_regime_multiplier"] = atr_regime_multiplier

    runtime = engine.load_state(cycle["runtime_state"])
    entry_block = cycle.get("signal_result", {}).get("entry_filter_blocked")
    if entry_block:
        print(f"[GATE/ENTRY] {ticker} blocked — {entry_block}")
    _execution_gatekeeper.evaluate_live_signals(
        engine,
        runtime,
        cycle,
        current_price=current_price,
    )
    cycle["runtime_state"] = runtime.to_dict()

    print_session_telemetry(ticker, cycle, df)

    runtime = engine.load_state(cycle["runtime_state"])
    signal = cycle["signal_result"]["signal"]
    proposed_size = int(cycle["position_size"])

    if cycle["signal_result"].get("pending_order_locked"):
        print(f"[LOCK] {ticker} pending order lock active — no dispatch")
        _sync_ticker_state(states, ticker, runtime, engine)
        return "LOCKED"

    regular_market_hours = bool(
        cycle.get("regular_market_hours", cycle.get("market_open", False))
    )
    if _rth_gate.block_signal_for_session(signal, regular_market_hours):
        print(_rth_gate.gate_message(signal, ticker))
        _sync_ticker_state(states, ticker, runtime, engine)
        return "HOLD"

    if signal in {"SELL", "DYNAMIC_ATR_SELL", "PARTIAL_SELL"} and runtime.held_quantity <= 0:
        print(
            f"[SKIP] {ticker} {signal} suppressed — held_qty=0 "
            "(no broker shares)"
        )
        runtime.in_position = False
        _sync_ticker_state(states, ticker, runtime, engine)
        return "HOLD"

    if signal in {"BUY", "SCALE_IN_BUY", "SELL", "DYNAMIC_ATR_SELL", "PARTIAL_SELL"}:
        if signal in {"BUY", "SCALE_IN_BUY"} and data_source == "yfinance":
            print(
                f"[GATE/DATA] {ticker} BUY blocked — bar history loaded via yfinance fallback"
            )
            _sync_ticker_state(states, ticker, runtime, engine)
            return "HOLD"

        if signal in {"BUY", "SCALE_IN_BUY"}:
            if position_size_multiplier <= 0:
                print(f"[GATE/REGIME] {ticker} BUY blocked — market risk-off")
                _sync_ticker_state(states, ticker, runtime, engine)
                return "HOLD"

            if active_trade_tickers is not None and not is_new_buy_allowed(
                ticker,
                active_trade_tickers,
                settings=MOMENTUM_SETTINGS,
            ):
                print(
                    f"[GATE/MOMENTUM] {ticker} BUY blocked — outside Top "
                    f"{MOMENTUM_SETTINGS.top_n} momentum rank"
                )
                _sync_ticker_state(states, ticker, runtime, engine)
                return "HOLD"

            if DEPLOYMENT.is_dual:
                collision = check_buy_collision(states, ticker, "legacy")
                if collision:
                    print(f"[GATE/OWNERSHIP] {ticker} BUY blocked — {collision}")
                    _sync_ticker_state(states, ticker, runtime, engine)
                    return "HOLD"

            rth_block = block_new_buy_rth_window(datetime.now(), EXECUTION_SETTINGS)
            if rth_block:
                print(f"[GATE/RTH] {ticker} BUY blocked — {rth_block}")
                _sync_ticker_state(states, ticker, runtime, engine)
                return "HOLD"

            risk_block = RISK_GUARD.check_buy_allowed(
                ticker,
                proposed_size,
                current_price,
                states,
                now=datetime.now(),
                deployable_cash_usd=(
                    ledger.available_cash_usd * legacy_fraction
                    if DEPLOYMENT.is_dual
                    else ledger.available_cash_usd
                ),
                portfolio_deployed_usd=holdings_notional_usd(
                    states,
                    WATCHLIST,
                    _watchlist_mark_prices(cache, WATCHLIST),
                ),
                max_open_positions_override=regime_max_open_positions,
            )
            if risk_block:
                print(f"[GATE/RISK] {ticker} BUY blocked — {risk_block}")
                _sync_ticker_state(states, ticker, runtime, engine)
                return "HOLD"

        execution_qty = _resolve_execution_quantity(
            signal,
            proposed_size,
            runtime,
            cycle=cycle,
        )
        final_signal = dispatch_order_with_state_machine(
            client,
            engine,
            ticker,
            runtime,
            signal,
            proposed_size,
            cycle["current_bar_date"],
            cycle["allow_crossover"],
            states,
            reference_price=current_price,
            ledger=ledger,
        )
        if final_signal == "PENDING":
            broker_qty = int(
                states.get("_portfolio", {})
                .get("broker_holdings", {})
                .get(ticker, runtime.held_quantity)
                or 0
            )
            FILL_MONITOR.resolve_ticker(
                client,
                engine,
                ticker,
                runtime,
                states,
                broker_qty=broker_qty,
                cash_after=ledger.available_cash_usd,
                current_bar_date=cycle["current_bar_date"],
            )
            states[ticker] = engine.dump_state(runtime)
            if runtime.pending_order:
                save_persisted_states(states)
                return "PENDING"
            return signal
        ownership_changed = False
        if signal in {"BUY", "SCALE_IN_BUY"} and final_signal in {"PENDING", "BUY", "SCALE_IN_BUY"}:
            claim_ownership(states, ticker, "legacy")
            ownership_changed = True
        if signal in {"SELL", "DYNAMIC_ATR_SELL", "PARTIAL_SELL"} and int(runtime.held_quantity or 0) <= 0:
            release_ownership(states, ticker)
            ownership_changed = True
        if ownership_changed:
            _sync_ticker_state(states, ticker, runtime, engine)
            save_persisted_states(states)
    else:
        final_signal = signal
        _sync_ticker_state(states, ticker, runtime, engine)

    print(f"  -> Cycle state updated for {ticker}")
    return final_signal


def _recover_lost_submission(
    client: KISApiClient,
    item: PendingOrderRetry,
    runtime: PositionState,
    engine: LiveSignalEngine,
    states: dict[str, Any],
) -> str | None:
    """
    Detect a prior submit that KIS accepted but whose response was lost.

    Returns a reason when the retry must not resubmit. Broker lookup errors
    propagate so the queue counts an attempt instead of resubmitting blind.
    """
    ovrs_excg_cd = MARKET_META[item.ticker]["ovrs_excg_cd"]
    open_rows = client.fetch_overseas_open_orders(ovrs_excg_cd=ovrs_excg_cd)
    side = _broker_side_for_signal(item.signal)
    found = find_open_broker_order(open_rows, ticker=item.ticker, side=side)
    if found:
        assign_open_order(
            runtime,
            odno=found["odno"],
            side=item.signal if item.signal in {"PARTIAL_SELL", "SCALE_IN_BUY"} else side,
            qty=int(found["qty"]),
            price=float(found["price"] or item.reference_price),
            submitted_at=datetime.now().isoformat(timespec="seconds"),
        )
        states[item.ticker] = engine.dump_state(runtime)
        save_persisted_states(states)
        print(
            f"[ORDER/QUEUE] {item.ticker} {side} already open at broker "
            f"odno={found['odno']} — adopted, not resubmitted"
        )
        return f"adopted_open_order odno={found['odno']}"

    payload = client.fetch_overseas_present_balance(natn_cd="840")
    broker_qty = int(resolve_broker_holdings(client, [item.ticker], payload).get(item.ticker, 0))
    if retry_already_landed(side, item.held_qty_at_submit, broker_qty):
        print(
            f"[ORDER/QUEUE] {item.ticker} {side} broker qty "
            f"{item.held_qty_at_submit}->{broker_qty} — prior submit filled, not resubmitted"
        )
        _dispatch_system_alert(
            "WARNING",
            f"{item.ticker} {side} retry skipped: broker qty moved "
            f"{item.held_qty_at_submit}->{broker_qty} after a failed submit "
            "(response lost). Reconcile will align local state.",
        )
        return "prior_submit_filled"
    return None


def process_order_retry_queue(
    client: KISApiClient,
    states: dict[str, Any],
    ledger: PortfolioLedger,
) -> None:
    """Retry queued orders from prior transient KIS failures."""

    def _executor(item: PendingOrderRetry) -> dict[str, Any]:
        engine = LiveSignalEngine(item.ticker)
        runtime = engine.load_state(states.get(item.ticker, {}))
        if runtime.pending_order:
            print(f"[ORDER/QUEUE] {item.ticker} order already in flight — retry dropped")
            return {"rt_cd": "0", "skipped": True, "reason": "pending_order"}
        if not is_dry_run_mode():
            adopted = _recover_lost_submission(client, item, runtime, engine, states)
            if adopted:
                return {"rt_cd": "0", "skipped": True, "reason": adopted}
        payload = execute_broker_order(
            client,
            item.ticker,
            item.signal,
            item.quantity,
            item.reference_price,
        )
        if str(payload.get("rt_cd", "")) == "0" and not payload.get("skipped"):
            _finalize_order_acceptance(
                ticker=item.ticker,
                signal=item.signal,
                execution_qty=item.quantity,
                reference_price=item.reference_price,
                order_payload=payload,
                runtime=runtime,
                engine=engine,
                states=states,
                ledger=ledger,
            )
        return payload

    retried = ORDER_RETRY_QUEUE.process_due(_executor)
    if retried:
        print(f"[ORDER/QUEUE] Completed {retried} queued retry submission(s)")


def _build_cycle_deps() -> WatchlistCycleDeps:
    return WatchlistCycleDeps(
        watchlist=WATCHLIST,
        momentum_settings=MOMENTUM_SETTINGS,
        deployment=DEPLOYMENT,
        use_spy_market_filter=USE_SPY_MARKET_FILTER,
        use_qqq_regime_filter=USE_QQQ_REGIME_FILTER,
        benchmark_ticker=BENCHMARK_TICKER,
        secondary_benchmark_ticker=SECONDARY_BENCHMARK_TICKER,
        capital_at_risk=CAPITAL_AT_RISK,
        overdeployment_trim_enabled=OVERDEPLOYMENT_TRIM_ENABLED,
        overdeployment_trim_target_pct=OVERDEPLOYMENT_TRIM_TARGET_PCT,
        fill_monitor=FILL_MONITOR,
        trade_log=TRADE_LOG,
        process_ticker=process_ticker,
        process_order_retry_queue=process_order_retry_queue,
        run_session_reconciliation=run_session_reconciliation,
        refresh_ledger_deployable_cash=_refresh_ledger_deployable_cash,
        watchlist_mark_prices=_watchlist_mark_prices,
        estimate_portfolio_equity=_estimate_portfolio_equity,
        execute_broker_order=execute_broker_order,
        register_accepted_order=register_accepted_order,
        dispatch_system_alert=_dispatch_system_alert,
        is_auth_failure=_is_auth_failure,
        telegram_enabled=_telegram_enabled,
        run_telegram=_run_telegram,
        send_system_alert=send_system_alert,
    )


CYCLE_DEPS = _build_cycle_deps()


def _maybe_send_eod_report(
    states: dict[str, Any],
    ledger: PortfolioLedger,
    *,
    client: KISApiClient | None = None,
    cache: MarketDataCache | None = None,
    now: datetime | None = None,
) -> bool:
    if not should_send_eod_report(now, states):
        return True

    if client is not None:
        states, ledger = run_session_reconciliation(
            client, states, force=True, cache=cache
        )
        if cache is not None:
            ledger = _refresh_ledger_deployable_cash(ledger, states, cache)
        FILL_MONITOR.resolve_all_pending(
            client,
            states,
            WATCHLIST,
            LiveSignalEngine,
            cash_after=ledger.available_cash_usd,
        )
        save_persisted_states(states)

    metrics = compile_eod_metrics(
        states,
        WATCHLIST,
        trade_log_path=TRADE_LOG_FILE,
        available_cash=ledger.available_cash_usd,
        now=now,
    )
    text = format_eod_report_text(metrics)
    print(f"[EOD] Sending daily report for {metrics['date']}...")
    if _telegram_enabled():
        if not _run_telegram(send_eod_report(text)):
            print("[EOD] Telegram failed — will retry on next cycle")
            return False
    else:
        print(text.replace("\\", ""))
    mark_eod_report_sent(states)
    record_daily_equity_snapshot(states, float(metrics["equity"]), now=now)
    save_persisted_states(states)
    _persist_heartbeat(states, touch_eod=True, touch_telegram=_telegram_enabled())
    _maybe_send_weekly_report(states, ledger, now=now)
    return True


def _maybe_send_weekly_report(
    states: dict[str, Any],
    ledger: PortfolioLedger,
    *,
    now: datetime | None = None,
) -> None:
    if not should_send_weekly_report(now, states):
        return
    metrics = compile_weekly_metrics(
        states,
        WATCHLIST,
        trade_log_path=TRADE_LOG_FILE,
        available_cash=ledger.available_cash_usd,
        now=now,
    )
    text = format_weekly_report_text(metrics)
    print(f"[WEEKLY] Sending paper report for {metrics['week_key']}...")
    if _telegram_enabled():
        if not _run_telegram(send_eod_report(text)):
            print("[WEEKLY] Telegram failed — will retry on next cycle")
            return
    else:
        print(text.replace("\\", ""))
    mark_weekly_report_sent(states, now=now)
    save_persisted_states(states)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )

    try:
        validate_environment()
    except RuntimeError as exc:
        _dispatch_system_alert("CRITICAL", f"Startup validation failed: {exc}")
        raise

    switch_banner = describe_active_switches()
    if switch_banner:
        _dispatch_system_alert(
            "WARNING",
            "Kill switches active at startup: " + ", ".join(switch_banner),
        )
    misconfigured = emergency_liquidate_misconfigured()
    if misconfigured:
        print(f"[WARN] {misconfigured}")
        _dispatch_system_alert("WARNING", misconfigured)

    print("KIS Mock Trading - Production Execution Engine")
    print(f"Execution Timestamp : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"Deployment          : {DEPLOYMENT.describe()}")
    active_switches = describe_active_switches()
    if active_switches:
        print(f"Kill Switches       : ACTIVE — {', '.join(active_switches)}")
    else:
        print("Kill Switches       : none (normal trading)")
    print(f"Base URL            : {BASE_URL} ({KIS_ENV.banner_label()})")
    print(f"Account             : {CANO}-{ACNT_PRDT_CD}")
    print(f"Watchlist           : {', '.join(WATCHLIST)}")
    print(
        f"Momentum Rank       : "
        f"{'ON (Top ' + str(MOMENTUM_SETTINGS.top_n) + ' on Friday)' if MOMENTUM_SETTINGS.enabled else 'OFF'}"
        f" | ranking={MOMENTUM_SETTINGS.ranking_mode}"
    )
    print(
        f"SPY Market Filter   : "
        f"{'ON (regime gate)' if USE_SPY_MARKET_FILTER else 'OFF'}"
    )
    print(
        f"QQQ Regime Filter   : "
        f"{'ON (half size when SPY<200MA & QQQ>200MA)' if USE_QQQ_REGIME_FILTER else 'OFF'}"
    )
    print(
        f"VIX Regime Filter   : "
        f"{'ON (block BUY when VIX > ' + str(VIX_REGIME_MAX) + ')' if USE_VIX_REGIME_FILTER else 'OFF (validated: SPY 200MA only)'}"
    )
    entry_confirm = StrategyConfigMapper.entry_confirmation_days()
    if entry_confirm > 0:
        print(f"Entry Confirmation  : {entry_confirm} consecutive signal days")
    else:
        print("Entry Confirmation  : OFF (validated: SPY 200MA only)")
    print(f"Capital At Risk     : ${CAPITAL_AT_RISK:,.2f}")
    if DEPLOYMENT.is_dual:
        print(f"Legacy Sizing Pool  : ${LEGACY_CAPITAL_AT_RISK:,.2f}")
        print(
            f"Top3 Strategy       : "
            f"{'shadow dry-run' if DEPLOYMENT.phase == 3 else 'live split'}"
        )
    print(
        f"KIS Order Type      : {KIS_ORDER_TYPE.upper()} "
        f"(default buffer={EXECUTION_SETTINGS.default_limit_buffer_bps} bps, "
        f"high-vol={EXECUTION_SETTINGS.high_vol_limit_buffer_bps} bps)"
    )
    print(f"Trade Log File      : {TRADE_LOG_FILE}")
    print(
        f"Risk Limits         : daily_loss=${EXECUTION_SETTINGS.max_daily_loss_usd:.0f}, "
        f"max_positions={EXECUTION_SETTINGS.max_open_positions}, "
        f"max_exposure=${EXECUTION_SETTINGS.max_ticker_exposure_usd:.0f}/ticker"
    )
    print(f"State File          : {STATE_FILE}")
    print(f"Ticker Interval     : {TICKER_SLEEP_SECONDS}s (order pacing; OHLCV refresh is parallel)")
    parallel_refresh = os.getenv("PARALLEL_TICKER_REFRESH", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    workers = os.getenv("TICKER_REFRESH_WORKERS", "3")
    stagger = os.getenv("KIS_REFRESH_STAGGER_SECONDS", "0.35")
    print(
        f"OHLCV Refresh       : "
        f"{'parallel' if parallel_refresh else 'sequential+stagger'} "
        f"(workers={workers}, stagger={stagger}s, forming-bar overlay)"
    )
    print(f"Loop Cooldown       : {LOOP_COOLDOWN_SECONDS}s flat / {LOOP_COOLDOWN_HELD_SECONDS}s when holding")
    print(f"Market Closed Sleep : {MARKET_CLOSED_SLEEP_SECONDS}s")
    print(f"KIS Request Timeout : {KIS_REQUEST_TIMEOUT_SECONDS}s")
    print(f"KIS Slow API Warn   : {KIS_SLOW_API_MS}ms")
    print(
        f"Order Retry Policy  : inline={KIS_ORDER_MAX_RETRIES}x, "
        f"queue={ORDER_RETRY_QUEUE.path}, backoff={KIS_ORDER_RETRY_BACKOFF_SECONDS}s"
    )
    print(
        f"ATR Stop Mode       : "
        f"{'EOD (backtest parity)' if use_eod_atr_stops() else 'Intraday session_low'}"
    )
    print(
        f"Telegram Alerts     : "
        f"{'ON' if _telegram_enabled() else 'OFF (USE_TELEGRAM_ALERTS=false)'}"
    )
    print(
        f"EOD Telegram Report : "
        f"{'ON (after 16:00 ET)' if use_daily_telegram_report() else 'OFF'}"
    )
    from daily_report import use_weekly_telegram_report

    print(
        f"Weekly Paper Report : "
        f"{'ON (Friday after 16:00 ET)' if use_weekly_telegram_report() else 'OFF'}"
    )
    print(
        "Extended Hours      : OFF (daily-bar strategy; pre/post market orders disabled)"
    )
    off_hours_sleep = int(os.getenv("OFF_HOURS_MAX_SLEEP_SECONDS", "7200"))
    print(f"Off-Hours Sleep Cap : {off_hours_sleep}s (adaptive until 09:30 ET)")
    if is_dry_run_mode():
        print("*** KIS DRY-RUN MODE — orders simulated locally, no broker API ***")
    print("=" * 88)

    client = KISApiClient()
    cache = MarketDataCache(
        client,
        market_meta=MARKET_META,
        data_dir=DATA_DIR,
        target_bars=TARGET_BARS,
        min_data_bars=MIN_DATA_BARS,
    )

    print("Requesting KIS access token...")
    try:
        client.get_access_token()
    except Exception as exc:
        _dispatch_system_alert("CRITICAL", f"KIS authentication failed: {exc}")
        raise
    print("Access token ready.")

    print("Bootstrapping historical market data cache (one-time full fetch)...")
    bootstrap_tickers = list(WATCHLIST)
    if USE_SPY_MARKET_FILTER and BENCHMARK_TICKER not in bootstrap_tickers:
        bootstrap_tickers.append(BENCHMARK_TICKER)
    if USE_QQQ_REGIME_FILTER and SECONDARY_BENCHMARK_TICKER not in bootstrap_tickers:
        bootstrap_tickers.append(SECONDARY_BENCHMARK_TICKER)
    cache.bootstrap(bootstrap_tickers)
    bootstrap_vix_regime_cache(cache)

    states = load_persisted_states()
    print(f"Loaded state entries: {len(states)}")

    try_print_mock_account_balance(client)
    log_configured_capital_model()

    print("[P3] Running startup portfolio reconciliation...")
    states, ledger = run_session_reconciliation(client, states, force=True, cache=cache)
    ledger = _refresh_ledger_deployable_cash(ledger, states, cache)
    states, ledger = run_overdeployment_trim_if_needed(
        client,
        cache,
        states,
        ledger,
        CYCLE_DEPS,
        execute=is_us_regular_market_hours(),
    )
    FILL_MONITOR.resolve_all_pending(
        client,
        states,
        WATCHLIST,
        LiveSignalEngine,
        cash_after=ledger.available_cash_usd,
    )
    save_persisted_states(states)

    if MOMENTUM_SETTINGS.enabled:
        print("[MOMENTUM] Seeding Top-N active trade universe at startup...")
        rebalance_active_tickers(
            cache,
            WATCHLIST,
            states,
            settings=MOMENTUM_SETTINGS,
            force=True,
        )
        save_persisted_states(states)

    print("Starting production monitoring loop. Press Ctrl+C to stop.")
    print(
        "Order pipeline: reconcile -> fill poll -> RTH/risk gates -> dispatch -> trade_log"
    )
    print("=" * 88)

    cycle_count = 0

    try:
        while True:
            cycle_count += 1
            cycle_started = datetime.now()
            closure_reason = describe_us_market_closure(cycle_started)

            if closure_reason is not None:
                print()
                print(
                    f"--- Cycle {cycle_count} skipped at "
                    f"{cycle_started.strftime('%Y-%m-%d %H:%M:%S')} ---"
                )
                print(
                    f"[GATE] US market closed ({closure_reason}). "
                    f"Sleeping {MARKET_CLOSED_SLEEP_SECONDS} seconds..."
                )
                time.sleep(MARKET_CLOSED_SLEEP_SECONDS)
                continue

            if not is_us_regular_market_hours(cycle_started):
                finalized = cache.finalize_intraday_bars(now=cycle_started)
                if finalized:
                    print(
                        f"[CACHE] Finalized {finalized} forming bar(s) into "
                        "completed EOD history (disk-safe)"
                    )
                eod_sent = _maybe_send_eod_report(
                    states, ledger, client=client, cache=cache, now=cycle_started
                )
                sleep_seconds = seconds_until_us_rth_open(cycle_started)
                if (
                    not eod_sent
                    and should_send_eod_report(cycle_started, states)
                ):
                    retry_sleep = int(os.getenv("EOD_RETRY_SLEEP_SECONDS", "900"))
                    sleep_seconds = min(sleep_seconds, max(retry_sleep, 60))
                    print(
                        f"[EOD] Retrying after {sleep_seconds}s "
                        "(Telegram not delivered yet)"
                    )
                print()
                print(
                    f"--- Cycle {cycle_count} skipped at "
                    f"{cycle_started.strftime('%Y-%m-%d %H:%M:%S')} ---"
                )
                print(
                    "[GATE/RTH] Outside NY regular hours (09:30-16:00 ET) — "
                    f"no KIS API calls; sleeping {sleep_seconds}s until next RTH window"
                )
                time.sleep(sleep_seconds)
                continue

            print()
            print(
                f"--- Cycle {cycle_count} started at "
                f"{cycle_started.strftime('%Y-%m-%d %H:%M:%S')} ---"
            )

            try:
                states, ledger = run_watchlist_cycle(
                    client, cache, states, ledger, CYCLE_DEPS
                )
                _persist_heartbeat(states, touch_loop=True, touch_broker=True)
            except Exception as exc:
                if _is_transient_kis_failure(exc):
                    logger.warning("Cycle skipped after transient KIS error: %s", exc)
                    _dispatch_system_alert(
                        "WARNING",
                        f"Cycle skipped (transient KIS): {str(exc)[:200]}",
                    )
                    cooldown = effective_loop_cooldown_seconds(
                        states,
                        WATCHLIST,
                        flat_seconds=LOOP_COOLDOWN_SECONDS,
                        held_seconds=LOOP_COOLDOWN_HELD_SECONDS,
                    )
                    time.sleep(cooldown)
                    continue
                raise

            cooldown = effective_loop_cooldown_seconds(
                states,
                WATCHLIST,
                flat_seconds=LOOP_COOLDOWN_SECONDS,
                held_seconds=LOOP_COOLDOWN_HELD_SECONDS,
            )
            held_tag = "held/pending" if cooldown < LOOP_COOLDOWN_SECONDS else "flat"
            print(
                f"Cycle {cycle_count} complete. "
                f"Cooling down {cooldown}s ({held_tag})..."
            )
            time.sleep(cooldown)

    except KeyboardInterrupt:
        print()
        print("KeyboardInterrupt received. Shutting down gracefully...")
        save_persisted_states(states)
        print(f"Final state saved to {STATE_FILE}")
        sys.exit(0)
    except Exception as exc:
        if _is_transient_kis_failure(exc):
            print(f"[FATAL] Unrecoverable after transient errors: {exc}")
        print(f"[FATAL] Trading loop crashed: {exc}")
        traceback.print_exc()
        if not _is_transient_kis_failure(exc):
            _dispatch_system_alert("CRITICAL", f"Trading loop crashed: {exc}")
        save_persisted_states(states)
        raise


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        if not isinstance(exc, KeyboardInterrupt):
            logger.critical("Bot terminated: %s", exc)
        raise
