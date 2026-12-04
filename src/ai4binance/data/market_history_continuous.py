"""Resumable, public-only collection into the canonical market archive."""

from __future__ import annotations

import json
import re
import time
from collections import Counter, deque
from collections.abc import Callable, Mapping
from concurrent.futures import (
    FIRST_COMPLETED,
    Future,
    ThreadPoolExecutor,
    wait,
)
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Final, cast

from ai4binance.core.errors import (
    ExchangeError,
    ExchangeHttpError,
    ExchangeRateLimitError,
    ExchangeTransportError,
)
from ai4binance.data.archive import DatasetManifest, ParquetOHLCVArchive
from ai4binance.data.market_history_sync import (
    MARKET_HISTORY_TIMEFRAMES,
    MarketHistorySourceUnavailableError,
    MarketHistorySynchronizer,
    _csv_rows,
)
from ai4binance.data.market_universe_retention import MarketUniverseRetention
from ai4binance.data.timeframes import timeframe_duration
from ai4binance.events.file_lock import exclusive_file_lock
from ai4binance.exchange.client import JsonTransport
from ai4binance.exchange.rate_limit import (
    RequestPriority,
    WeightedRateLimitGovernor,
    public_request_weight,
)
from ai4binance.infrastructure.persistence.safe_json import (
    DestinationVerificationError as LegacyDestinationVerificationError,
)
from ai4binance.schemas import OHLCVCandle
from ai4binance.storage import DestinationVerificationError, write_json_object_verified

_DEFAULT_KLINE_INTERVAL = timedelta(minutes=5)
_TIMEFRAME_REFRESH_SECONDS: dict[str, int] = {
    "5m": 300,
    "15m": 900,
    "1h": 3_600,
    "4h": 14_400,
    "1d": 86_400,
}
_SAFE_STATE: dict[str, object] = {
    "execution_allowed": False,
    "promotion_status": "RESEARCH_ONLY",
    "live_eligibility_status": "LIVE_ORDER_BLOCKED",
}
_SCREEN_TIMEFRAMES: Final = ("15m", "1h", "4h", "1d")
_ENRICHMENT_TIMEFRAMES: Final = ("5m",)
VIRTUAL_MARKET_COLLECTION_TIMEFRAMES: Final = (
    *_SCREEN_TIMEFRAMES,
    *_ENRICHMENT_TIMEFRAMES,
)
_DASHBOARD_REFRESH_TIMEFRAMES = VIRTUAL_MARKET_COLLECTION_TIMEFRAMES
_MARKET_SNAPSHOT_REFRESH_SECONDS = 240
_MARKET_UNIVERSE_REFRESH_SECONDS = 180
_MARKET_UNIVERSE_RETRY_SECONDS = 30
_TAIL_REFRESH_PROGRESS_WAIT_SECONDS = 15
# The canonical live path persists native decision timeframes directly. REST
# remains bounded to bootstrap and gap recovery.
_PROGRESS_HEARTBEAT_SECONDS = 5
_SUPPLEMENTAL_STREAM_WORKERS = 1
_VISION_ARCHIVE_BATCH_SIZE = 16
_TRANSIENT_COOLDOWN_WAIT_SECONDS = 30.0
_COMPATIBLE_DERIVED_SOURCE_PREFIXES = (
    "COMPATIBLE_DIRECT_PLUS_DERIVED_FROM_CANONICAL_1M:",
    "DERIVED_FROM_CANONICAL_1M:",
)
_REFRESH_REQUEST_MAX_BYTES = 16_384
_REFRESH_REQUEST_MAX_AGE = timedelta(minutes=10)
_STATE_RESULT_SAMPLE_LIMIT = 128
_DASHBOARD_OPPORTUNITY_LIMIT = 100
_DASHBOARD_REJECTION_LIMIT = 100
_REFRESH_REQUESTERS = frozenset({"DASHBOARD", "VIRTUAL_MARKET"})
_REFRESH_REQUEST_SAFE_FIELDS = {
    "execution_allowed": False,
    "promotion_status": "RESEARCH_ONLY",
    "live_eligibility_status": "LIVE_ORDER_BLOCKED",
}
_REFRESH_REQUEST_REQUESTERS = frozenset({"DASHBOARD", "VIRTUAL_MARKET"})
_REFRESH_REQUEST_PENDING_FIELDS = frozenset(
    {
        "schema_version",
        "request_id",
        "requested_at",
        "requester",
        "market",
        "symbol",
        "status",
        "blockers",
        *_REFRESH_REQUEST_SAFE_FIELDS,
    }
)
_REFRESH_REQUEST_SYMBOL = re.compile(r"[A-Z0-9]{4,24}")
_SNAPSHOT_RECEIPT_KINDS: Final = {
    "exchange-info.json": "exchangeInfo",
    "ticker-24hr.json": "ticker/24hr",
    "ticker-bookTicker.json": "ticker/bookTicker",
}
_ANALYSIS_READY_STREAM_STATES = frozenset({"CURRENT", "SHARED", "NOT_APPLICABLE"})

SymbolReadyHandler = Callable[[str, str, datetime], Mapping[str, object]]


def _refresh_request_path(path: Path) -> Path:
    """Return the single-writer market-history request state next to state."""

    return path.with_name("market-history-refresh-request.json")


def _read_refresh_request(path: Path) -> dict[str, object] | None:
    if not path.exists():
        return None
    if path.is_symlink() or path.stat().st_size > _REFRESH_REQUEST_MAX_BYTES:
        raise ValueError("MARKET_HISTORY_REFRESH_REQUEST_INVALID")
    value = _load(path)
    fields = _REFRESH_REQUEST_PENDING_FIELDS
    if "receipt_filename" in value:
        filename = value["receipt_filename"]
        if (
            value.get("requester") != "VIRTUAL_MARKET"
            or not isinstance(filename, str)
            or filename not in _SNAPSHOT_RECEIPT_KINDS
        ):
            raise ValueError("MARKET_HISTORY_REFRESH_REQUEST_INVALID")
        fields = fields | {"receipt_filename"}
    if value.get("status") != "PENDING":
        if (
            value.get("status") not in {"DATA_READY", "DATA_BLOCKED"}
            or set(value) != (fields | {"completed_at"})
            or not isinstance(value.get("completed_at"), str)
            or any(
                value.get(key) != expected
                for key, expected in _REFRESH_REQUEST_SAFE_FIELDS.items()
            )
            or not isinstance(value.get("blockers"), list)
        ):
            raise ValueError("MARKET_HISTORY_REFRESH_REQUEST_INVALID")
        return value
    if set(value) != fields:
        raise ValueError("MARKET_HISTORY_REFRESH_REQUEST_INVALID")
    requested_at = datetime.fromisoformat(str(value.get("requested_at", "")))
    if requested_at.tzinfo is None or requested_at.utcoffset() is None:
        raise ValueError("MARKET_HISTORY_REFRESH_REQUEST_INVALID")
    if (
        value.get("schema_version") != "MarketHistoryRefreshRequest/v1"
        or not isinstance(value.get("request_id"), str)
        or not isinstance(value.get("requester"), str)
        or value.get("requester") not in _REFRESH_REQUEST_REQUESTERS
        or value.get("market") not in {"SPOT", "USD_M_FUTURES"}
        or not isinstance(value.get("symbol"), str)
        or _REFRESH_REQUEST_SYMBOL.fullmatch(str(value["symbol"])) is None
        or value.get("blockers") != []
        or any(
            value.get(key) != expected
            for key, expected in _REFRESH_REQUEST_SAFE_FIELDS.items()
        )
    ):
        raise ValueError("MARKET_HISTORY_REFRESH_REQUEST_INVALID")
    return value


def market_history_refresh_status(path: Path) -> dict[str, object]:
    """Read the bounded dashboard request state without mutating collection."""

    try:
        value = _read_refresh_request(path)
    except OSError, ValueError, TypeError, json.JSONDecodeError:
        return {
            "state": "DATA_BLOCKED",
            "blockers": ["MARKET_HISTORY_REFRESH_REQUEST_INVALID"],
            **_REFRESH_REQUEST_SAFE_FIELDS,
        }
    if value is None:
        return {"state": "NOT_RUN", "blockers": [], **_REFRESH_REQUEST_SAFE_FIELDS}
    return {**value, "state": value.get("status", "DATA_BLOCKED")}


def enqueue_market_history_refresh_request(
    path: Path,
    *,
    market: str,
    symbol: str,
    eligible_symbols: tuple[str, ...],
    requested_at: datetime,
    requester: str = "DASHBOARD",
    receipt_filename: str | None = None,
) -> dict[str, object]:
    """Persist one bounded freshness request; never replace a pending job."""

    if requested_at.tzinfo is None or requested_at.utcoffset() is None:
        raise ValueError("refresh request timestamp must be timezone-aware")
    normalized_requester = requester.strip().upper()
    if normalized_requester not in _REFRESH_REQUESTERS:
        raise ValueError("market history refresh requester is invalid")
    if receipt_filename is not None and (
        normalized_requester != "VIRTUAL_MARKET"
        or receipt_filename not in _SNAPSHOT_RECEIPT_KINDS
    ):
        raise ValueError("market history refresh receipt filename is invalid")
    normalized_symbol = symbol.strip().upper()
    if (
        market not in {"SPOT", "USD_M_FUTURES"}
        or _REFRESH_REQUEST_SYMBOL.fullmatch(normalized_symbol) is None
        or normalized_symbol not in eligible_symbols
    ):
        return {
            "state": "DATA_BLOCKED",
            "blockers": ["MARKET_HISTORY_REFRESH_REQUEST_INELIGIBLE"],
            **_REFRESH_REQUEST_SAFE_FIELDS,
        }
    with exclusive_file_lock(path.with_suffix(".lock")):
        existing = _read_refresh_request(path)
        if existing is not None and existing.get("status") == "PENDING":
            existing_at = datetime.fromisoformat(str(existing["requested_at"]))
            age = requested_at.astimezone(UTC) - existing_at.astimezone(UTC)
            if -timedelta(minutes=1) <= age <= _REFRESH_REQUEST_MAX_AGE:
                if (
                    existing.get("market") == market
                    and existing.get("symbol") == normalized_symbol
                    and existing.get("receipt_filename") == receipt_filename
                ):
                    return {**existing, "state": "PENDING"}
                return {
                    "state": "BUSY",
                    "request_id": existing.get("request_id"),
                    "blockers": ["MARKET_HISTORY_REFRESH_REQUEST_ALREADY_PENDING"],
                    **_REFRESH_REQUEST_SAFE_FIELDS,
                }
        identity = (
            f"{normalized_requester}:{market}:{normalized_symbol}:"
            f"{requested_at.isoformat()}"
        )
        if receipt_filename is not None:
            identity = f"{identity}:{receipt_filename}"
        request_id = "market-history:" + sha256(identity.encode()).hexdigest()[:24]
        request: dict[str, object] = {
            "schema_version": "MarketHistoryRefreshRequest/v1",
            "request_id": request_id,
            "requested_at": requested_at.astimezone(UTC).isoformat(),
            "requester": normalized_requester,
            "market": market,
            "symbol": normalized_symbol,
            "status": "PENDING",
            "blockers": [],
            **_REFRESH_REQUEST_SAFE_FIELDS,
        }
        if receipt_filename is not None:
            request["receipt_filename"] = receipt_filename
        write_json_object_verified(
            path,
            request,
            blocker="MARKET_HISTORY_REFRESH_REQUEST_WRITE_FAILED",
            subject_id=request_id,
            indent=2,
            durable=True,
        )
    return {**request, "state": "PENDING"}


def timeframe_refresh_schedule() -> list[dict[str, object]]:
    """Describe direct native-timeframe collection sources."""

    return [
        {
            "timeframe": timeframe,
            "interval_seconds": _TIMEFRAME_REFRESH_SECONDS[timeframe],
            "closed_history_source": f"BINANCE_VISION_{timeframe.upper()}_DIRECT",
            "live_tail_source": f"BINANCE_WEBSOCKET_{timeframe.upper()}_DIRECT",
            "gap_recovery_source": f"BINANCE_PUBLIC_REST_{timeframe.upper()}_ONLY",
            "network_download": True,
        }
        for timeframe in VIRTUAL_MARKET_COLLECTION_TIMEFRAMES
    ]


def _save(path: Path, payload: Mapping[str, object]) -> None:
    write_json_object_verified(
        path, payload, blocker="MARKET_HISTORY_WRITE_FAILED", durable=True
    )


def _recoverable_error_code(error: Exception) -> str:
    """Expose only repository-owned verification codes, never exception detail."""

    if isinstance(
        error, (DestinationVerificationError, LegacyDestinationVerificationError)
    ):
        code = str(error).strip()
        if re.fullmatch(r"[A-Z][A-Z0-9_]{2,127}", code):
            return code
    return "MARKET_HISTORY_RECOVERABLE_ERROR"


def _load(path: Path) -> dict[str, object]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("market history state must be an object")
    return cast(dict[str, object], payload)


@dataclass
class PublicRequestBudget:
    """Compatibility facade over the central weighted request governor."""

    seconds_per_weight: float = 0.05
    lock: Lock = field(default_factory=Lock, repr=False)
    next_at: float = 0
    cooldown_until: float = 0
    governor: WeightedRateLimitGovernor = field(
        default_factory=WeightedRateLimitGovernor, repr=False
    )

    def configure_from_exchange_info(self, payload: object) -> None:
        """Use Binance's declared request-weight limits with a safety margin.

        The collector never exceeds the observed exchange limit. Its legacy
        bootstrap pacing uses the configured soft-limit fraction until the
        central governor has parsed the advertised REQUEST_WEIGHT windows.
        """

        if not isinstance(payload, Mapping):
            return
        raw_limits = payload.get("rateLimits")
        if not isinstance(raw_limits, list):
            return
        interval_seconds = {
            "SECOND": 1,
            "MINUTE": 60,
            "HOUR": 3_600,
            "DAY": 86_400,
        }
        candidates: list[float] = []
        for raw_limit in raw_limits:
            if not isinstance(raw_limit, Mapping):
                continue
            if raw_limit.get("rateLimitType") != "REQUEST_WEIGHT":
                continue
            interval = raw_limit.get("interval")
            interval_count = raw_limit.get("intervalNum")
            limit = raw_limit.get("limit")
            if (
                not isinstance(interval, str)
                or not isinstance(interval_count, (int, str))
                or not isinstance(limit, (int, str))
                or isinstance(interval_count, bool)
                or isinstance(limit, bool)
            ):
                continue
            try:
                window_seconds = interval_seconds[interval] * int(interval_count)
                request_weight_limit = int(limit)
            except KeyError, TypeError, ValueError:
                continue
            if window_seconds <= 0 or request_weight_limit <= 0:
                continue
            candidates.append(
                window_seconds / (request_weight_limit * self.governor.bands.soft_limit)
            )
        if not candidates:
            return
        with self.lock:
            self.seconds_per_weight = max(candidates)
        self.governor.configure_from_exchange_info(payload)

    def acquire(
        self,
        path: str,
        params: Mapping[str, str | int] | None = None,
        *,
        priority: RequestPriority = RequestPriority.SUPPLEMENTAL,
    ) -> None:
        weight = public_request_weight(path, params)
        with self.lock:
            if time.monotonic() < self.cooldown_until:
                raise ExchangeHttpError("shared public request budget cooldown")
        if self.governor.status()["windows"]:
            self.governor.reserve(weight, priority=priority)
            return
        with self.lock:
            time.sleep(max(0, self.next_at - time.monotonic()))
            self.next_at = time.monotonic() + max(
                weight * self.seconds_per_weight,
                0.7 if path.endswith("fundingRate") else 0,
            )

    def observe_headers(self, headers: Mapping[str, str]) -> None:
        """Forward provider usage headers to the central governor."""

        self.governor.observe_headers(headers)

    def apply_retry_after(self, seconds: float, *, banned: bool) -> None:
        """Synchronize legacy and central cooldown state."""

        duration = max(120.0 if banned else 1.0, seconds)
        until = time.monotonic() + duration
        with self.lock:
            self.cooldown_until = max(self.cooldown_until, until)
        self.governor.apply_retry_after(seconds, banned=banned)


@dataclass
class MeteredPublicTransport:
    """Pace public requests and persist shared exchange metadata snapshots."""

    transport: JsonTransport
    snapshot_directory: Path
    minimum_interval_seconds: float = 0.1
    sleeper: Callable[[float], None] = field(default=time.sleep, repr=False)
    request_count: int = 0
    decoded_json_bytes: int = 0
    cooldown_until: float = 0
    _pace_lock: Lock = field(default_factory=Lock, repr=False)
    _last_request: float = 0
    _last_funding_request: float = 0
    budget: PublicRequestBudget | None = None

    def get_json(
        self, path: str, params: Mapping[str, str | int] | None = None
    ) -> object:
        if self.budget is not None:
            priority = (
                RequestPriority.METADATA
                if path.endswith("exchangeInfo")
                else RequestPriority.GAP_RECOVERY
                if "startTime" in (params or {})
                else RequestPriority.SUPPLEMENTAL
            )
            self.budget.acquire(path, params, priority=priority)
        with self._pace_lock:
            cooldown_remaining = self.cooldown_until - time.monotonic()
            if 0 < cooldown_remaining <= _TRANSIENT_COOLDOWN_WAIT_SECONDS:
                # One transient transport failure places the shared endpoint on
                # a short cooldown. Wait once under the pacing lock so queued
                # streams resume together instead of being misclassified as a
                # burst of independent source failures. Long rate-limit and ban
                # cooldowns continue to fail closed immediately.
                self.sleeper(cooldown_remaining)
                cooldown_remaining = self.cooldown_until - time.monotonic()
            if cooldown_remaining > 0:
                raise ExchangeHttpError("public collection rate-limit cooldown")
            due = self._last_request + self.minimum_interval_seconds
            if path.endswith("fundingRate"):
                due = max(due, self._last_funding_request + 0.7)
            self.sleeper(max(0, due - time.monotonic()))
            self._last_request = time.monotonic()
            if path.endswith("fundingRate"):
                self._last_funding_request = self._last_request
            self.request_count += 1
        try:
            payload = self.transport.get_json(path, params)
        except ExchangeRateLimitError as error:
            banned = error.status_code == 418
            duration = error.retry_after_seconds or (86_400 if banned else 900)
            self.cooldown_until = time.monotonic() + duration
            if self.budget is not None:
                self.budget.apply_retry_after(duration, banned=banned)
            raise
        except ExchangeHttpError as error:
            if "429" in str(error) or "418" in str(error):
                banned = "418" in str(error)
                duration = 86_400 if banned else 900
                self.cooldown_until = time.monotonic() + duration
                if self.budget is not None:
                    self.budget.apply_retry_after(duration, banned=banned)
            raise
        except ExchangeTransportError:
            self.cooldown_until = time.monotonic() + 30
            raise
        with self._pace_lock:
            self.decoded_json_bytes += len(json.dumps(payload).encode("utf-8"))
        if path.endswith("exchangeInfo"):
            if self.budget is not None:
                self.budget.configure_from_exchange_info(payload)
            _save(
                self.snapshot_directory / "exchange-info.json",
                {
                    "observed_at": datetime.now(UTC).isoformat(),
                    "source": path,
                    "payload": payload,
                    **_SAFE_STATE,
                },
            )
        return payload


@dataclass
class ContinuousMarketHistory:
    """One writer, bounded pages per stream, durable progress across shutdowns.

    Historical days use compressed, checksum-verified Vision sources. REST only
    fills unpublished days and the current tail. The bootstrap boundary is saved
    once, so an extended shutdown never moves the missing-data boundary forward.
    """

    history: MarketHistorySynchronizer
    spot: JsonTransport
    futures: JsonTransport
    initial_days: int = 201
    enrichment_days: int = 30
    pages_per_stream: int = 2
    archives_per_stream: int = 4
    archive_downloaded_bytes: int = 0
    archive_request_count: int = 0
    max_workers: int = 4
    minimum_candles: int | None = None
    required_candles_by_timeframe: Mapping[str, int] | None = None
    _metrics_lock: Lock = field(default_factory=Lock, repr=False)
    _dataset_locks_guard: Lock = field(default_factory=Lock, repr=False)
    _dataset_locks: dict[tuple[str, str, str, str], Lock] = field(
        default_factory=dict, repr=False
    )
    coin_m: JsonTransport | None = None
    coin_m_contracts: dict[str, tuple[str, str]] = field(default_factory=dict)
    priority_symbols: tuple[str, ...] = ()
    refresh_request_path: Path | None = None
    vision_history_enabled: bool = True
    follow_wall_clock: bool = False
    candle_window_health_enabled: bool = False
    _candle_health: dict[str, object] | None = field(
        default=None, init=False, repr=False
    )
    on_symbol_ready: SymbolReadyHandler | None = field(default=None, repr=False)
    on_symbol_screen: SymbolReadyHandler | None = field(default=None, repr=False)
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC), repr=False)
    retention: MarketUniverseRetention | None = field(default=None, repr=False)
    scoped_selection: Mapping[str, object] | None = field(default=None, repr=False)
    scoped_window_starts: Mapping[tuple[str, str], datetime] | None = field(
        default=None, repr=False
    )
    scoped_tail_priority: bool = False
    scoped_details_start: datetime | None = None
    scoped_retry_settings: Mapping[str, int] | None = field(default=None, repr=False)
    scoped_arrival_grace_seconds: int = 0
    scoped_clock_resolver: Callable[[datetime], datetime] | None = field(
        default=None, repr=False
    )
    scoped_clock_offset_seconds: float = 0.0
    scoped_clock_verified: bool = False
    scoped_turn_deadline_seconds: float = 30.0
    _current_open_interest_results: dict[str, dict[str, object]] = field(
        default_factory=dict, init=False, repr=False
    )

    def __post_init__(self) -> None:
        if (
            not 0 <= self.scoped_arrival_grace_seconds <= 120
            or not 1 <= self.scoped_turn_deadline_seconds <= 120
        ):
            raise ValueError("scoped acquisition scheduling bounds are invalid")
        if (
            not 1 <= self.initial_days <= 3650
            or not 1 <= self.enrichment_days <= 3650
            or not 1 <= self.pages_per_stream <= 32
            or not 1 <= self.archives_per_stream <= 32
        ):
            raise ValueError("continuous collection bounds are invalid")
        if not 1 <= self.max_workers <= 8:
            raise ValueError("collection workers must be between 1 and 8")
        if (
            self.minimum_candles is not None
            and not 1 <= self.minimum_candles <= 200_000
        ):
            raise ValueError("minimum_candles must be between 1 and 200000")
        if self.required_candles_by_timeframe is not None and (
            not set(self.required_candles_by_timeframe)
            <= set(MARKET_HISTORY_TIMEFRAMES)
            or any(
                isinstance(count, bool) or not 2 <= count <= 10_000
                for count in self.required_candles_by_timeframe.values()
            )
        ):
            raise ValueError("required timeframe candle counts are invalid")
        self.priority_symbols = tuple(
            dict.fromkeys(
                symbol.strip().upper()
                for symbol in self.priority_symbols
                if symbol.strip()
            )
        )
        if (
            self.refresh_request_path is not None
            and not self.refresh_request_path.is_absolute()
        ):
            raise ValueError("market refresh request path must be absolute")

    def sync_cycle(self, *, observed_at: datetime) -> dict[str, object]:
        if observed_at.utcoffset() is None:
            raise ValueError("observed_at must be timezone-aware")
        now = observed_at.astimezone(UTC)
        if self.scoped_selection is not None:
            from ai4binance.data.scoped_history import sync_scoped_history

            return sync_scoped_history(self, cutoff=now)
        before = self._network_totals()
        universe = self.history._eligible_universe(now, force_refresh=True)
        retention_result = None
        if self.retention is not None and not universe.blockers:
            retention_result = self.retention.prune(universe)
        self.coin_m_contracts = {
            symbol: (pair, contract)
            for symbol, pair, contract in universe.coin_m_contracts
        }
        results: list[dict[str, object]] = []
        blockers = list(universe.blockers)
        market_work = (
            # Interleaving below prevents the much larger futures stream set
            # from starving the Spot universe shown by the dashboard.
            ("spot", self._prioritized_symbols(universe.spot_symbols), self.spot),
            (
                "usd_m_futures",
                self._prioritized_symbols(universe.futures_symbols),
                self.futures,
            ),
            (
                "coin_m_futures",
                self._prioritized_symbols(universe.coin_m_symbols),
                self.coin_m,
            ),
        )
        # VirtualMarket depends on these bounded bulk snapshots. Refresh once
        # at cycle start so a service restart cannot leave an already-old
        # ticker cache to expire during a long candle collection cycle.
        # ``universe`` was force-refreshed immediately above. Its next refresh
        # is timed from that fetch, independently of slower ticker snapshots.
        snapshot_refresh_due = 0.0
        universe_refresh_due = time.monotonic() + _MARKET_UNIVERSE_REFRESH_SECONDS

        def refresh_universe_metadata(snapshot_time: datetime) -> None:
            nonlocal universe_refresh_due
            if time.monotonic() < universe_refresh_due:
                return
            try:
                refreshed_universe = self.history._eligible_universe(
                    snapshot_time, force_refresh=True
                )
            except OSError, ValueError, ExchangeError:
                refreshed_universe = None
            if refreshed_universe is None or refreshed_universe.blockers:
                if "MARKET_UNIVERSE_METADATA_UNAVAILABLE" not in blockers:
                    blockers.append("MARKET_UNIVERSE_METADATA_UNAVAILABLE")
                universe_refresh_due = time.monotonic() + _MARKET_UNIVERSE_RETRY_SECONDS
                return
            while "MARKET_UNIVERSE_METADATA_UNAVAILABLE" in blockers:
                blockers.remove("MARKET_UNIVERSE_METADATA_UNAVAILABLE")
            universe_refresh_due = time.monotonic() + _MARKET_UNIVERSE_REFRESH_SECONDS

        def refresh_snapshots(snapshot_time: datetime) -> None:
            nonlocal snapshot_refresh_due
            if universe.blockers:
                return
            refresh_universe_metadata(snapshot_time)
            if time.monotonic() < snapshot_refresh_due:
                return
            snapshot_failed = False
            for snapshot_market, snapshot_symbols, snapshot_transport in market_work:
                if snapshot_transport is None or not snapshot_symbols:
                    continue
                try:
                    self._snapshots(
                        snapshot_market,
                        snapshot_symbols,
                        snapshot_transport,
                        snapshot_time,
                    )
                except OSError, ValueError, ExchangeError:
                    snapshot_failed = True
                    if "MARKET_SNAPSHOT_UNAVAILABLE" not in blockers:
                        blockers.append("MARKET_SNAPSHOT_UNAVAILABLE")
            if not snapshot_failed:
                while "MARKET_SNAPSHOT_UNAVAILABLE" in blockers:
                    blockers.remove("MARKET_SNAPSHOT_UNAVAILABLE")
            # Ticker snapshots have their own cadence; their runtime must not
            # shift the earlier metadata refresh deadline.
            snapshot_refresh_due = time.monotonic() + _MARKET_SNAPSHOT_REFRESH_SECONDS

        refresh_snapshots(now)

        # A multi-year full-history pass can take longer than the live candle
        # freshness budget. Refresh each active decision timeframe before the
        # historical walk, without advancing its durable backfill cursor.
        active_tail_refresh: dict[str, object] = {"status": "NOT_APPLICABLE"}
        active_tail_refresh_due: float | None = None
        broad_tail_refresh_due: float | None = None
        if self.follow_wall_clock and self.on_symbol_screen is None and not blockers:
            active_tail_refresh = self._refresh_active_tails(
                market_work,
                now,
                on_stream_complete=lambda: refresh_snapshots(
                    self.clock().astimezone(UTC)
                ),
                on_timeframe_complete=lambda _timeframe: refresh_snapshots(
                    self.clock().astimezone(UTC)
                ),
            )
            # The first 5m symbols can age while the broader pass completes.
            # Revisit them before historical work starts, then use separate
            # short and broad cadences during the long backfill.
            active_tail_refresh = self._refresh_active_tails(
                market_work,
                self.clock().astimezone(UTC),
                timeframes=("5m",),
                on_stream_complete=lambda: refresh_snapshots(
                    self.clock().astimezone(UTC)
                ),
            )
            active_tail_refresh_due = (
                time.monotonic() + _TIMEFRAME_REFRESH_SECONDS["5m"]
            )
            broad_tail_refresh_due = (
                time.monotonic() + _TIMEFRAME_REFRESH_SECONDS["15m"]
            )

        work_items = self._interleaved_market_work(market_work)
        requested_identity: tuple[str, str] | None = None
        refresh_request: dict[str, object] | None = None
        if self.refresh_request_path is not None:
            try:
                candidate = _read_refresh_request(self.refresh_request_path)
                if candidate is not None and candidate.get("status") == "PENDING":
                    request_now = self.clock().astimezone(UTC)
                    requested_at = datetime.fromisoformat(
                        str(candidate["requested_at"])
                    )
                    age = request_now - requested_at.astimezone(UTC)
                    if age < timedelta(minutes=-1) or age > _REFRESH_REQUEST_MAX_AGE:
                        self._complete_refresh_request(
                            candidate,
                            request_now,
                            status="DATA_BLOCKED",
                            blockers=("MARKET_HISTORY_REFRESH_REQUEST_EXPIRED",),
                        )
                    elif universe.blockers:
                        self._complete_refresh_request(
                            candidate,
                            now,
                            status="DATA_BLOCKED",
                            blockers=("MARKET_HISTORY_UNIVERSE_UNAVAILABLE",),
                        )
                    else:
                        requested_market = (
                            "spot" if candidate["market"] == "SPOT" else "usd_m_futures"
                        )
                        eligible = next(
                            (
                                symbols
                                for name, symbols, _ in market_work
                                if name == requested_market
                            ),
                            (),
                        )
                        if candidate["symbol"] not in eligible:
                            self._complete_refresh_request(
                                candidate,
                                now,
                                status="DATA_BLOCKED",
                                blockers=("MARKET_HISTORY_REFRESH_REQUEST_INELIGIBLE",),
                            )
                        elif "receipt_filename" in candidate:
                            self._complete_snapshot_refresh(candidate, market_work)
                        else:
                            refresh_request = candidate
                            requested_identity = (
                                requested_market,
                                str(candidate["symbol"]),
                            )
            except OSError, ValueError, TypeError, json.JSONDecodeError:
                blockers.append("MARKET_HISTORY_REFRESH_REQUEST_INVALID")
        stream_items = self._interleaved_stream_work(work_items)
        staged = self.on_symbol_screen is not None
        active_collection_timeframes = (
            _SCREEN_TIMEFRAMES if staged else MARKET_HISTORY_TIMEFRAMES
        )
        analysis_timeframes = (
            VIRTUAL_MARKET_COLLECTION_TIMEFRAMES
            if staged
            else MARKET_HISTORY_TIMEFRAMES
        )
        reported_timeframes = analysis_timeframes
        staged_markets = {"spot", "usd_m_futures"} if staged else set()
        if staged:
            stream_items = tuple(
                item
                for item in stream_items
                if item[0] in staged_markets
                and item[3] == "klines"
                and item[4] in active_collection_timeframes
            )
        total_symbols = sum(
            len(symbols)
            for _, symbols, transport in market_work
            if transport is not None
        )
        total_streams = len(stream_items)
        if staged:
            total_symbols = sum(
                1 for market, _, _ in work_items if market in staged_markets
            )
        market_labels = {
            "spot": "SPOT",
            "usd_m_futures": "USD_M_FUTURES",
            "coin_m_futures": "COIN_M_FUTURES",
        }
        coverage: dict[str, dict[str, Counter[str]]] = {
            market_labels[market]: {
                timeframe: Counter() for timeframe in reported_timeframes
            }
            for market, _, transport in market_work
            if transport is not None and (not staged or market in staged_markets)
        }
        coverage_expected: dict[str, Counter[str]] = {
            market_labels[market]: Counter(
                {
                    timeframe: len(symbols)
                    if timeframe in active_collection_timeframes
                    else 0
                    for timeframe in reported_timeframes
                }
            )
            for market, symbols, transport in market_work
            if transport is not None and (not staged or market in staged_markets)
        }
        completed_symbols = 0
        completed_streams = 0
        required_streams = {
            (market, symbol): len(active_collection_timeframes)
            if market in staged_markets
            else len(self._collection_kinds(market))
            for market, symbol, _ in work_items
        }
        completed_by_symbol: dict[tuple[str, str], int] = {}
        dashboard_statuses_by_symbol: dict[tuple[str, str], dict[str, str]] = {}
        analysis_started: set[tuple[str, str]] = set()
        screening_started: set[tuple[str, str]] = set()
        opportunity_analysis_summary: Counter[str] = Counter()
        opportunity_projection: dict[str, dict[str, object]] = {
            label: {
                "eligible_symbol_count": len(symbols),
                "analyzed_symbol_count": 0,
                "data_blocked_symbol_count": 0,
                "analysis_blocked_symbol_count": 0,
                "delegated_symbol_count": 0,
                "no_opportunity_symbol_count": 0,
                "published_opportunity_count": 0,
                "suppressed_opportunity_count": 0,
                "evaluated_attempt_count": 0,
                "rejected_attempt_count": 0,
                "rejected_by_stage": {},
                "rejected_by_reason": {},
                "recent_rejections": [],
                "opportunities": [],
            }
            for label, symbols in (
                ("SPOT", universe.spot_symbols),
                ("USD_M_FUTURES", universe.futures_symbols),
            )
        }
        stream_failure_summary: Counter[str] = Counter()
        progress_lock = Lock()
        coverage_lock = Lock()
        last_progress_write = 0.0

        def coverage_projection() -> dict[str, list[dict[str, object]]]:
            """Return bounded, collector-owned coverage for dashboard readers."""

            with coverage_lock:
                projection: dict[str, list[dict[str, object]]] = {}
                for market, rows in coverage.items():
                    entries: list[dict[str, object]] = []
                    for timeframe in reported_timeframes:
                        counts = rows[timeframe]
                        resolved = sum(counts.values())
                        expected = coverage_expected[market][timeframe]
                        entries.append(
                            {
                                "timeframe": timeframe,
                                "universe_count": expected,
                                "current_count": counts["CURRENT"],
                                # Stream outcomes do not independently classify
                                # the persisted candle window as stale.
                                "stale_count": None,
                                "invalid_count": counts["BLOCKED"],
                                "unavailable_count": counts["UNAVAILABLE"],
                                "refresh_required_count": counts["BACKFILLING"],
                                "pending_count": max(0, expected - resolved),
                            }
                        )
                    projection[market] = entries
                return projection

        def opportunity_projection_payload() -> dict[str, dict[str, object]]:
            """Return the collector-owned dashboard read model without archive scans."""

            projection: dict[str, dict[str, object]] = {}
            for market, value in opportunity_projection.items():
                analyzed = cast(int, value["analyzed_symbol_count"])
                eligible = cast(int, value["eligible_symbol_count"])
                data_blocked = cast(int, value["data_blocked_symbol_count"])
                analysis_blocked = cast(int, value["analysis_blocked_symbol_count"])
                opportunities = list(
                    cast(list[dict[str, object]], value["opportunities"])
                )
                if universe.blockers:
                    status = "DATA_UNAVAILABLE"
                elif opportunities:
                    status = (
                        "CANDIDATES_AVAILABLE_WITH_DATA_GAPS"
                        if data_blocked
                        else "CANDIDATES_AVAILABLE"
                    )
                elif data_blocked:
                    status = "DATA_UNAVAILABLE"
                elif analysis_blocked:
                    status = "ANALYSIS_BLOCKED"
                elif analyzed < eligible:
                    status = (
                        "ANALYSIS_UNAVAILABLE"
                        if cast(int, value["delegated_symbol_count"]) == eligible
                        else "ANALYSIS_PENDING"
                    )
                else:
                    status = "NO_TRADE"
                projection[market] = {
                    **value,
                    "status": status,
                    "blockers": list(universe.blockers),
                    "opportunities": opportunities,
                    **_SAFE_STATE,
                }
            return projection

        def record_generation_health(
            projection: dict[str, object],
            market: str,
            symbol: str,
            health: object,
        ) -> None:
            """Merge bounded diagnostics independently of analysis success."""

            if not isinstance(health, Mapping):
                return
            for name in ("evaluated_attempt_count", "rejected_attempt_count"):
                count = health.get(name)
                if (
                    isinstance(count, int)
                    and not isinstance(count, bool)
                    and count >= 0
                ):
                    projection[name] = cast(int, projection[name]) + count
            for name in ("rejected_by_stage", "rejected_by_reason"):
                raw_counts = health.get(name)
                target = cast(dict[str, int], projection[name])
                if isinstance(raw_counts, Mapping):
                    for key, count in raw_counts.items():
                        if (
                            isinstance(key, str)
                            and 0 < len(key) <= 180
                            and isinstance(count, int)
                            and not isinstance(count, bool)
                            and count >= 0
                        ):
                            target[key] = target.get(key, 0) + count
            recent = health.get("recent_rejections")
            target_recent = cast(
                list[dict[str, object]], projection["recent_rejections"]
            )
            if isinstance(recent, list):
                for row in recent:
                    if (
                        not isinstance(row, Mapping)
                        or row.get("market") != market
                        or row.get("symbol") != symbol
                        or row.get("execution_allowed") is not False
                        or row.get("live_eligibility_status") != "LIVE_ORDER_BLOCKED"
                    ):
                        continue
                    projected = {
                        name: row.get(name)
                        for name in (
                            "candidate_attempt_id",
                            "market",
                            "symbol",
                            "timeframe",
                            "observed_at",
                            "candle_close_time",
                            "outcome",
                            "failed_stage",
                            "retryability",
                            "execution_allowed",
                            "promotion_status",
                            "live_eligibility_status",
                        )
                        if isinstance(row.get(name), (str, bool))
                    }
                    for name in ("reason_codes", "missing_fields"):
                        values = row.get(name)
                        projected[name] = (
                            [
                                value
                                for value in values[:20]
                                if isinstance(value, str) and 0 < len(value) <= 180
                            ]
                            if isinstance(values, (list, tuple))
                            else []
                        )
                    target_recent.append(projected)
            if len(target_recent) > _DASHBOARD_REJECTION_LIMIT:
                del target_recent[:-_DASHBOARD_REJECTION_LIMIT]

        def record_opportunity_analysis(
            market: str, symbol: str, analysis: Mapping[str, object]
        ) -> None:
            """Merge a completed canonical analysis into its bounded read model."""

            projection = opportunity_projection.get(market)
            if projection is None:
                return
            record_generation_health(
                projection, market, symbol, analysis.get("generation_health")
            )
            status = str(analysis.get("status", "UNKNOWN"))
            if status == "CURRENT":
                projection["analyzed_symbol_count"] = (
                    cast(int, projection["analyzed_symbol_count"]) + 1
                )
                candidate_count = analysis.get("candidate_count", 0)
                if (
                    isinstance(candidate_count, int)
                    and not isinstance(candidate_count, bool)
                    and candidate_count == 0
                ):
                    projection["no_opportunity_symbol_count"] = (
                        cast(int, projection["no_opportunity_symbol_count"]) + 1
                    )
            elif status == "DATA_BLOCKED":
                projection["data_blocked_symbol_count"] = (
                    cast(int, projection["data_blocked_symbol_count"]) + 1
                )
            elif status == "DELEGATED":
                projection["delegated_symbol_count"] = (
                    cast(int, projection["delegated_symbol_count"]) + 1
                )
            else:
                projection["analysis_blocked_symbol_count"] = (
                    cast(int, projection["analysis_blocked_symbol_count"]) + 1
                )

            if status not in {"CURRENT", "DATA_BLOCKED"}:
                return
            candidates = analysis.get("dashboard_candidates")
            if not isinstance(candidates, list):
                return
            valid_candidates = [
                candidate
                for candidate in candidates
                if isinstance(candidate, dict)
                and candidate.get("market") == market
                and candidate.get("symbol") == symbol
                and candidate.get("execution_allowed") is False
                and candidate.get("live_eligibility_status") == "LIVE_ORDER_BLOCKED"
            ]
            available = _DASHBOARD_OPPORTUNITY_LIMIT - len(
                cast(list[dict[str, object]], projection["opportunities"])
            )
            cast(list[dict[str, object]], projection["opportunities"]).extend(
                valid_candidates[:available]
            )
            projection["suppressed_opportunity_count"] = cast(
                int, projection["suppressed_opportunity_count"]
            ) + max(0, len(valid_candidates) - max(0, available))
            projection["published_opportunity_count"] = len(
                cast(list[dict[str, object]], projection["opportunities"])
            )

        def record_coverage(
            result: Mapping[str, object],
            *,
            market: str,
            kind: str,
            timeframe: str | None,
        ) -> None:
            """Count only a completed direct candle stream; unknown stays pending."""

            status = result.get("status")
            if (
                not isinstance(timeframe, str)
                or kind != "klines"
                or market_labels.get(market) not in coverage
                or timeframe not in coverage[market_labels[market]]
                or status not in {"CURRENT", "BACKFILLING", "BLOCKED", "UNAVAILABLE"}
            ):
                return
            with coverage_lock:
                coverage[market_labels[market]][timeframe][status] += 1

        def publish_progress(
            market: str | None,
            symbol: str | None = None,
            *,
            streams: int = 0,
            stream_status: str | None = None,
            stream_reason: str | None = None,
            kind: str | None = None,
            timeframe: str | None = None,
            force: bool = False,
        ) -> bool:
            """Publish bounded, truthful progress while workers are still busy."""

            nonlocal completed_symbols, completed_streams, last_progress_write
            analysis_ready = False
            with progress_lock:
                completed_streams += streams
                if streams and market is not None and symbol is not None:
                    identity = (market, symbol)
                    completed_by_symbol[identity] = (
                        completed_by_symbol.get(identity, 0) + streams
                    )
                    if stream_status in {"BLOCKED", "UNAVAILABLE"}:
                        failure_key = ":".join(
                            (
                                market,
                                kind or "unknown",
                                timeframe or "none",
                                stream_reason or "UNKNOWN",
                            )
                        )
                        stream_failure_summary[failure_key] += 1
                    if (
                        kind == "klines"
                        and isinstance(timeframe, str)
                        and timeframe in analysis_timeframes
                    ):
                        dashboard_statuses_by_symbol.setdefault(identity, {})[
                            timeframe
                        ] = stream_status or "UNKNOWN"
                        dashboard_statuses = dashboard_statuses_by_symbol[identity]
                        if identity not in analysis_started and len(
                            dashboard_statuses
                        ) == len(analysis_timeframes):
                            analysis_started.add(identity)
                            analysis_ready = all(
                                dashboard_statuses.get(required)
                                in _ANALYSIS_READY_STREAM_STATES
                                for required in analysis_timeframes
                            )
                    if completed_by_symbol[identity] == required_streams[identity]:
                        completed_symbols += 1
                monotonic_now = time.monotonic()
                if (
                    not force
                    and completed_streams > 1
                    and (
                        completed_streams % 10
                        and monotonic_now - last_progress_write < 5
                    )
                ):
                    return analysis_ready
                self._write_collection_progress(
                    cycle_started_at=now,
                    active_market=market,
                    universe_source=universe.source,
                    selected_assets=universe.selected_assets,
                    wallet_assets=universe.wallet_assets,
                    market_cap_assets=universe.market_cap_assets,
                    universe_retention=retention_result,
                    completed_symbols=completed_symbols,
                    total_symbols=total_symbols,
                    completed_streams=completed_streams,
                    total_streams=total_streams,
                    blockers=blockers,
                    collector_coverage=coverage_projection(),
                    opportunity_analysis_summary=dict(
                        sorted(opportunity_analysis_summary.items())
                    ),
                    dashboard_opportunity_projection=opportunity_projection_payload(),
                    stream_failure_summary=dict(sorted(stream_failure_summary.items())),
                    active_tail_refresh=active_tail_refresh,
                )
                last_progress_write = monotonic_now
            return analysis_ready

        publish_progress(None, force=True)
        if not universe.blockers:
            with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
                enrichment_stream_keys: set[tuple[str, str, str]] = set()

                def collect_stream(
                    market: str,
                    symbol: str,
                    transport: JsonTransport,
                    kind: str,
                    timeframe: str | None,
                ) -> dict[str, object]:
                    if (
                        market,
                        symbol,
                        str(timeframe),
                    ) in enrichment_stream_keys:
                        result = self._collect_stream(
                            market,
                            symbol,
                            transport,
                            now,
                            kind=kind,
                            timeframe=timeframe,
                            history_days=self.enrichment_days,
                        )
                    else:
                        result = self._collect_stream(
                            market,
                            symbol,
                            transport,
                            now,
                            kind=kind,
                            timeframe=timeframe,
                        )
                    record_coverage(
                        result,
                        market=market,
                        kind=kind,
                        timeframe=timeframe,
                    )
                    analysis_ready = publish_progress(
                        market,
                        symbol,
                        streams=1,
                        stream_status=str(result.get("status", "UNKNOWN")),
                        stream_reason=str(result.get("reason", "UNKNOWN")),
                        kind=kind,
                        timeframe=timeframe,
                    )
                    screen_ready = False
                    if market in staged_markets and kind == "klines":
                        with progress_lock:
                            identity = (market, symbol)
                            statuses = dashboard_statuses_by_symbol.get(identity, {})
                            if identity not in screening_started and all(
                                tf in statuses for tf in active_collection_timeframes
                            ):
                                screening_started.add(identity)
                                screen_ready = True
                    if screen_ready and self.on_symbol_screen is not None:
                        try:
                            screening = dict(
                                self.on_symbol_screen(
                                    market_labels[market], symbol, datetime.now(UTC)
                                )
                            )
                        except Exception as error:
                            screening = {
                                "status": "DATA_BLOCKED",
                                "enrichment_required": False,
                                "blockers": ["OPPORTUNITY_SCREEN_FAILED"],
                                "error_category": type(error).__name__[:100],
                                **_SAFE_STATE,
                            }
                        result["opportunity_screening"] = screening
                        with progress_lock:
                            opportunity_analysis_summary[
                                "SCREEN_" + str(screening.get("status", "UNKNOWN"))
                            ] += 1
                            if screening.get("enrichment_required") is not True:
                                record_opportunity_analysis(
                                    market_labels[market], symbol, screening
                                )
                    if analysis_ready and self.on_symbol_ready is not None:
                        try:
                            analysis = dict(
                                self.on_symbol_ready(
                                    market_labels[market], symbol, datetime.now(UTC)
                                )
                            )
                        except Exception as error:
                            analysis = {
                                "status": "BLOCKED",
                                "blockers": ["OPPORTUNITY_ANALYSIS_FAILED"],
                                "error_category": type(error).__name__[:100],
                                **_SAFE_STATE,
                            }
                        result["opportunity_analysis"] = analysis
                        with progress_lock:
                            opportunity_analysis_summary[
                                str(analysis.get("status", "UNKNOWN"))
                            ] += 1
                            record_opportunity_analysis(
                                market_labels[market], symbol, analysis
                            )
                        publish_progress(market, force=True)
                    return result

                # Do not submit the whole universe at once. A 1,300-symbol
                # universe has more than 10,000 streams; an unbounded future
                # set makes a new dashboard request wait behind an hours-long
                # batch and holds avoidable memory. This bounded, deterministic
                # queue keeps all direct Binance work moving while reserving the
                # next available worker for a valid dashboard request.
                background = deque(stream_items)
                priority: deque[tuple[str, str, JsonTransport, str, str | None]] = (
                    deque()
                )
                pending: dict[
                    Future[dict[str, object]],
                    tuple[str, str, JsonTransport, str, str | None],
                ] = {}
                completed_stream_keys: set[tuple[str, str, str, str | None]] = set()
                active_request = refresh_request
                active_identity = requested_identity
                request_remaining: set[tuple[str, str | None]] = set()

                def enqueue_enrichment(identity: tuple[str, str]) -> None:
                    nonlocal total_streams, completed_symbols
                    if identity[0] not in staged_markets:
                        return
                    transport = next(t for m, s, t in work_items if (m, s) == identity)
                    queued_keys = {
                        (m, s, k, tf)
                        for m, s, _, k, tf in (
                            *background,
                            *priority,
                            *pending.values(),
                        )
                    } | completed_stream_keys
                    added = 0
                    for tf in _ENRICHMENT_TIMEFRAMES:
                        if (*identity, "klines", tf) not in queued_keys:
                            background.append((*identity, transport, "klines", tf))
                            enrichment_stream_keys.add((*identity, tf))
                            label = market_labels[identity[0]]
                            with coverage_lock:
                                coverage_expected[label][tf] += 1
                            added += 1
                    if added:
                        with progress_lock:
                            if (
                                completed_by_symbol.get(identity, 0)
                                == required_streams[identity]
                            ):
                                completed_symbols -= 1
                            required_streams[identity] += added
                            total_streams += added

                def activate_pending_request() -> None:
                    nonlocal active_request, active_identity, request_remaining
                    if active_request is not None or self.refresh_request_path is None:
                        return
                    try:
                        candidate = _read_refresh_request(self.refresh_request_path)
                    except OSError, ValueError, TypeError, json.JSONDecodeError:
                        if "MARKET_HISTORY_REFRESH_REQUEST_INVALID" not in blockers:
                            blockers.append("MARKET_HISTORY_REFRESH_REQUEST_INVALID")
                        return
                    if candidate is None or candidate.get("status") != "PENDING":
                        return
                    requested_market = (
                        "spot" if candidate["market"] == "SPOT" else "usd_m_futures"
                    )
                    identity = (requested_market, str(candidate["symbol"]))
                    if identity not in required_streams:
                        self._complete_refresh_request(
                            candidate,
                            now,
                            status="DATA_BLOCKED",
                            blockers=("MARKET_HISTORY_REFRESH_REQUEST_INELIGIBLE",),
                        )
                        return
                    if "receipt_filename" in candidate:
                        self._complete_snapshot_refresh(candidate, market_work)
                        return
                    active_request = candidate
                    active_identity = identity
                    enqueue_enrichment(identity)
                    request_remaining = {
                        ("klines", timeframe)
                        for timeframe in VIRTUAL_MARKET_COLLECTION_TIMEFRAMES
                    }
                    request_remaining.difference_update(
                        (kind, timeframe)
                        for market, symbol, kind, timeframe in completed_stream_keys
                        if (market, symbol) == identity
                    )
                    queued = tuple(background)
                    background.clear()
                    for item in queued:
                        if item[:2] == identity:
                            priority.append(item)
                        else:
                            background.append(item)

                def refresh_due_tails() -> None:
                    nonlocal active_tail_refresh, active_tail_refresh_due
                    nonlocal broad_tail_refresh_due
                    if active_tail_refresh_due is None:
                        return
                    now_mono = time.monotonic()
                    broad_due = (
                        broad_tail_refresh_due is not None
                        and now_mono >= broad_tail_refresh_due
                    )
                    if not broad_due and now_mono < active_tail_refresh_due:
                        return
                    # Active tails use dataset-scoped writer locks, so a slow
                    # unrelated history stream cannot withhold fresh candles.
                    active_tail_refresh = {
                        "status": "REFRESHING",
                        "timeframes": list(
                            _DASHBOARD_REFRESH_TIMEFRAMES if broad_due else ("5m",)
                        ),
                    }
                    publish_progress(None, force=True)
                    active_tail_refresh = self._refresh_active_tails(
                        market_work,
                        datetime.now(UTC),
                        timeframes=_DASHBOARD_REFRESH_TIMEFRAMES
                        if broad_due
                        else ("5m",),
                        on_stream_complete=lambda: refresh_snapshots(
                            self.clock().astimezone(UTC)
                        ),
                        on_timeframe_complete=lambda _timeframe: refresh_snapshots(
                            self.clock().astimezone(UTC)
                        ),
                    )
                    if broad_due:
                        # A broad pass can outlast the 5m freshness budget.
                        active_tail_refresh = self._refresh_active_tails(
                            market_work,
                            datetime.now(UTC),
                            timeframes=("5m",),
                            on_stream_complete=lambda: refresh_snapshots(
                                self.clock().astimezone(UTC)
                            ),
                        )
                        broad_tail_refresh_due = (
                            time.monotonic() + _TIMEFRAME_REFRESH_SECONDS["15m"]
                        )
                    active_tail_refresh_due = (
                        time.monotonic() + _TIMEFRAME_REFRESH_SECONDS["5m"]
                    )
                    publish_progress(None, force=True)

                def submit_available() -> None:
                    activate_pending_request()
                    refresh_due_tails()
                    # Stop admitting history work once a tail refresh is due.
                    # Otherwise the bounded pool stays full indefinitely and
                    # refresh_due_tails never sees an empty pending set.
                    if active_tail_refresh_due is not None and (
                        time.monotonic() >= active_tail_refresh_due
                        or (
                            broad_tail_refresh_due is not None
                            and time.monotonic() >= broad_tail_refresh_due
                        )
                    ):
                        return

                    def take_runnable(
                        queue: deque[
                            tuple[
                                str,
                                str,
                                JsonTransport,
                                str,
                                str | None,
                            ]
                        ],
                    ) -> tuple[str, str, JsonTransport, str, str | None] | None:
                        supplemental_inflight = sum(
                            1
                            for (
                                _,
                                _,
                                _,
                                pending_kind,
                                pending_timeframe,
                            ) in pending.values()
                            if self._is_supplemental_stream(
                                pending_kind, pending_timeframe
                            )
                        )
                        for _ in range(len(queue)):
                            candidate = queue.popleft()
                            market, symbol, _, kind, timeframe = candidate
                            # Finish the whole baseline universe before optional
                            # enrichment or legacy COIN-M work consumes a worker.
                            if (
                                staged
                                and queue is background
                                and not (
                                    market in staged_markets
                                    and kind == "klines"
                                    and timeframe in active_collection_timeframes
                                )
                                and any(
                                    m in staged_markets
                                    and k == "klines"
                                    and tf in active_collection_timeframes
                                    for m, _, _, k, tf in (*queue, *pending.values())
                                )
                            ):
                                queue.append(candidate)
                                continue
                            if not staged or not self._is_supplemental_stream(
                                kind, timeframe
                            ):
                                return candidate
                            identity = (market, symbol)
                            with progress_lock:
                                dashboard_finished = len(
                                    dashboard_statuses_by_symbol.get(identity, {})
                                ) == len(active_collection_timeframes)
                            if (
                                dashboard_finished
                                and supplemental_inflight < _SUPPLEMENTAL_STREAM_WORKERS
                            ):
                                return candidate
                            queue.append(candidate)
                        return None

                    while len(pending) < self.max_workers and (priority or background):
                        item = take_runnable(priority) or take_runnable(background)
                        if item is None:
                            break
                        pending[executor.submit(collect_stream, *item)] = item

                def complete_active_request() -> None:
                    nonlocal active_request, active_identity, request_remaining
                    if (
                        active_request is None
                        or active_identity is None
                        or request_remaining
                    ):
                        return
                    request_results = [
                        result
                        for result in results
                        if (result.get("market"), result.get("symbol"))
                        == active_identity
                    ]
                    request_blockers = self._refresh_request_data_blockers(
                        active_identity[0],
                        active_identity[1],
                        self.clock().astimezone(UTC),
                        request_results,
                    )
                    self._complete_refresh_request(
                        active_request,
                        now,
                        status="DATA_READY" if not request_blockers else "DATA_BLOCKED",
                        blockers=request_blockers,
                    )
                    active_request = None
                    active_identity = None

                # A request already present at cycle start is promoted before
                # the first background stream. Requests arriving later are
                # promoted at the next completion boundary, never after the
                # complete-universe batch drains.
                if refresh_request is not None and requested_identity is not None:
                    active_request = None
                    active_identity = None
                    activate_pending_request()
                submit_available()
                while pending:
                    completed, _ = wait(
                        pending,
                        timeout=_PROGRESS_HEARTBEAT_SECONDS,
                        return_when=FIRST_COMPLETED,
                    )
                    if not completed:
                        publish_progress(
                            active_identity[0] if active_identity else None,
                            force=True,
                        )
                    refresh_snapshots(datetime.now(UTC))
                    for future in completed:
                        item = pending.pop(future)
                        result = future.result()
                        results.append(result)
                        market, symbol, _, kind, timeframe = item
                        completed_stream_keys.add((market, symbol, kind, timeframe))
                        screening = result.get("opportunity_screening")
                        if isinstance(screening, Mapping) and (
                            screening.get("status") == "CURRENT"
                            and screening.get("enrichment_required") is True
                            and screening.get("execution_allowed") is False
                            and screening.get("live_eligibility_status")
                            == "LIVE_ORDER_BLOCKED"
                        ):
                            enqueue_enrichment((market, symbol))
                        if active_identity == (market, symbol):
                            request_remaining.discard((kind, timeframe))
                    complete_active_request()
                    submit_available()
        if any(item["status"] == "BLOCKED" for item in results):
            blockers.append("MARKET_DATA_SOURCE_OR_INTEGRITY_FAILURE")
        if any(item["status"] == "BACKFILLING" for item in results):
            blockers.append("MARKET_DATA_BACKFILL_PENDING")
        if any(item["status"] == "UNAVAILABLE" for item in results):
            blockers.append("MARKET_DATA_RANGE_UNAVAILABLE")
        if any(
            isinstance(analysis := item.get("opportunity_analysis"), Mapping)
            and analysis.get("status") == "BLOCKED"
            for item in results
        ):
            blockers.append("OPPORTUNITY_ANALYSIS_FAILURE")
        if any(
            isinstance(analysis := item.get("opportunity_analysis"), Mapping)
            and analysis.get("status") == "DATA_BLOCKED"
            for item in results
        ):
            blockers.append("OPPORTUNITY_ANALYSIS_DATA_BLOCKED")
        if any(
            isinstance(screen := item.get("opportunity_screening"), Mapping)
            and screen.get("status") != "CURRENT"
            for item in results
        ):
            blockers.append("OPPORTUNITY_SCREENING_DATA_BLOCKED")
        blockers.extend(self._current_open_interest_blockers())
        completed_at = self.clock()
        if completed_at.utcoffset() is None:
            raise ValueError("market history completion clock must be timezone-aware")
        payload: dict[str, object] = {
            "schema_version": "2.0",
            "observed_at": completed_at.astimezone(UTC).isoformat(),
            "status": "DEGRADED" if blockers else "READY",
            "timeframes": list(reported_timeframes),
            "timeframe_refresh_schedule": [
                row
                for row in timeframe_refresh_schedule()
                if row["timeframe"] in reported_timeframes
            ],
            "collection_plan": self._collection_plan(),
            "current_open_interest": dict(self._current_open_interest_results),
            "initial_history_days": self.initial_days,
            "enrichment_history_days": self.enrichment_days,
            "spot_universe_count": len(universe.spot_symbols),
            "futures_universe_count": len(universe.futures_symbols),
            "coin_m_universe_count": len(universe.coin_m_symbols),
            "excluded_asset_count": len(universe.excluded_assets),
            "selected_assets": list(universe.selected_assets),
            "wallet_assets": list(universe.wallet_assets),
            "market_cap_assets": list(universe.market_cap_assets),
            "universe_retention": retention_result,
            "archive_root": str(self.history.archive_root),
            "completed_symbols": completed_symbols,
            "total_symbols": total_symbols,
            "completed_streams": completed_streams,
            "total_streams": total_streams,
            "completion_ratio": self._completion_ratio(
                completed_streams, total_streams
            ),
            "collector_coverage": coverage_projection(),
            "opportunity_analysis_summary": dict(
                sorted(opportunity_analysis_summary.items())
            ),
            "dashboard_opportunity_projection": opportunity_projection_payload(),
            "stream_failure_summary": dict(sorted(stream_failure_summary.items())),
            "active_tail_refresh": active_tail_refresh,
            # The state is a dashboard-facing projection, not an unbounded
            # event dump. Dataset manifests and collection-progress files keep
            # stream-level evidence; this bounded sample prevents the state
            # itself from becoming unreadable by the loopback dashboard.
            "result_count": len(results),
            "result_summary": dict(
                sorted(Counter(str(item["status"]) for item in results).items())
            ),
            "results": results[:_STATE_RESULT_SAMPLE_LIMIT],
            "results_truncated": len(results) > _STATE_RESULT_SAMPLE_LIMIT,
            "blockers": sorted(set(blockers)),
            **_SAFE_STATE,
        }
        if self.candle_window_health_enabled:
            payload["candle_window_tail_recovery"] = self._refresh_candle_window_health(
                market_work,
                symbols={
                    "spot": universe.spot_symbols,
                    "usd_m_futures": universe.futures_symbols,
                },
                universe_blockers=lambda: (
                    *universe.blockers,
                    *(
                        item
                        for item in blockers
                        if item == "MARKET_UNIVERSE_METADATA_UNAVAILABLE"
                    ),
                ),
                on_stream_complete=lambda: refresh_snapshots(
                    self.clock().astimezone(UTC)
                ),
            )
            payload["blockers"] = sorted(set(blockers))
            payload["status"] = "DEGRADED" if blockers else "READY"
            payload["observed_at"] = self.clock().astimezone(UTC).isoformat()
            payload = self._candle_progress_payload(payload)
        payload["network"] = {
            key: value - before[key] for key, value in self._network_totals().items()
        }
        _save(self.history.state_path, payload)
        return payload

    def _refresh_candle_window_health(
        self,
        market_work: tuple[tuple[str, tuple[str, ...], JsonTransport | None], ...],
        *,
        symbols: Mapping[str, tuple[str, ...]],
        universe_blockers: Callable[[], tuple[str, ...]],
        on_stream_complete: Callable[[], None] | None = None,
    ) -> dict[str, object]:
        """Recover a newly closed tail once before publishing a terminal proof."""
        from ai4binance.data.acquisition_profile import candle_window_health

        def verify() -> dict[str, object]:
            return candle_window_health(
                self.history.archive_root,
                symbols=symbols,
                cutoff=self.clock(),
                universe_blockers=universe_blockers(),
            )

        self._candle_health = verify()
        due = self._newly_closed_candle_timeframes(self._candle_health)
        if not self.follow_wall_clock or universe_blockers() or not due:
            return {"status": "NOT_REQUIRED", "timeframes": []}
        recovered = self._refresh_active_tails(
            market_work,
            self.clock(),
            timeframes=due,
            on_stream_complete=on_stream_complete,
        )
        self._candle_health = verify()
        return {**recovered, "timeframes": list(due)}

    @staticmethod
    def _newly_closed_candle_timeframes(
        health: Mapping[str, object],
    ) -> tuple[str, ...]:
        """Select missing latest bars; older gaps and invalid bytes stay blocked."""
        streams = cast(list[dict[str, object]], health["streams"])
        missing = {
            str(row["timeframe"])
            for row in streams
            if row["status"] == "PARTIAL"
            and row["error_code"] is None
            and row["duplicate_count"] == 0
            and row["missing_count"] == 1
            and row["missing_open_time_sample"] == [row["expected_latest_closed_open"]]
        }
        return tuple(
            frame for frame in VIRTUAL_MARKET_COLLECTION_TIMEFRAMES if frame in missing
        )

    def _candle_progress_payload(self, payload: dict[str, object]) -> dict[str, object]:
        """Publish candle health without changing collection or consumer vetoes."""
        if not self.candle_window_health_enabled or self._candle_health is None:
            return payload
        from ai4binance.data.acquisition_profile import (
            CANDLE_HEALTH_SCOPE,
            candle_health_status,
        )

        status = candle_health_status(self._candle_health, self.clock())
        payload.update(
            data_core=self._candle_health,
            collection_status=payload["status"],
            status_scope=CANDLE_HEALTH_SCOPE,
            blockers_scope="COLLECTION_AND_ANALYSIS",
        )
        if status == "VERIFIED":
            payload["status"] = "VERIFIED"
        elif payload["status"] != "COLLECTING":
            payload["status"] = status
        return payload

    def _complete_refresh_request(
        self,
        request: dict[str, object],
        observed_at: datetime,
        *,
        status: str,
        blockers: tuple[str, ...],
    ) -> None:
        if self.refresh_request_path is None:
            return
        completed_at = self.clock()
        if completed_at.utcoffset() is None:
            raise ValueError("market refresh completion clock must be timezone-aware")
        requested_at = datetime.fromisoformat(str(request["requested_at"]))
        if requested_at.utcoffset() is None:
            raise ValueError("market refresh request timestamp must be timezone-aware")
        completion_utc = completed_at.astimezone(UTC)
        requested_utc = requested_at.astimezone(UTC)
        result = {
            **request,
            "status": status,
            "completed_at": max(completion_utc, requested_utc).isoformat(),
            "blockers": list(blockers),
        }
        with exclusive_file_lock(self.refresh_request_path.with_suffix(".lock")):
            current = _read_refresh_request(self.refresh_request_path)
            if (
                current is None
                or current["status"] != "PENDING"
                or current["request_id"] != request["request_id"]
            ):
                return
            write_json_object_verified(
                self.refresh_request_path,
                result,
                blocker="MARKET_HISTORY_REFRESH_REQUEST_COMPLETE_WRITE_FAILED",
                subject_id=str(request["request_id"]),
                indent=2,
                durable=True,
            )

    def _complete_snapshot_refresh(
        self,
        request: dict[str, object],
        market_work: tuple[tuple[str, tuple[str, ...], JsonTransport | None], ...],
    ) -> None:
        """Complete a receipt request only after verifying the canonical file."""
        from ai4binance.data.acquisition import LocalMarketSnapshotTransport

        now = self.clock().astimezone(UTC)
        requested_at = datetime.fromisoformat(str(request["requested_at"]))
        market = "spot" if request["market"] == "SPOT" else "usd_m_futures"
        symbol = str(request["symbol"])
        _, symbols, transport = next(item for item in market_work if item[0] == market)
        kind = _SNAPSHOT_RECEIPT_KINDS[str(request["receipt_filename"])]
        endpoint = _prefix(market) + kind
        reader = LocalMarketSnapshotTransport(
            self.history.archive_root / market / "metadata",
            clock=self.clock,
        )
        blockers: tuple[str, ...] = ()
        if not -timedelta(minutes=1) <= now - requested_at <= _REFRESH_REQUEST_MAX_AGE:
            blockers = ("MARKET_HISTORY_REFRESH_REQUEST_EXPIRED",)
        elif transport is None or symbol not in symbols:
            blockers = ("MARKET_HISTORY_REFRESH_REQUEST_INELIGIBLE",)
        else:
            try:
                try:
                    reader.get_json(
                        endpoint, {"symbol": symbol}, minimum_observed_at=requested_at
                    )
                except ExchangeError:
                    if kind == "exchangeInfo":
                        transport.get_json(endpoint)
                    else:
                        self._persist_bulk_snapshot(
                            market, symbols, transport, kind, now
                        )
                    reader.get_json(
                        endpoint, {"symbol": symbol}, minimum_observed_at=requested_at
                    )
            except ExchangeError, OSError, ValueError:
                blockers = ("MARKET_HISTORY_REFRESH_RECEIPT_NOT_VERIFIED",)
        self._complete_refresh_request(
            request,
            now,
            status="DATA_BLOCKED" if blockers else "DATA_READY",
            blockers=blockers,
        )

    def _refresh_request_data_blockers(
        self,
        market: str,
        symbol: str,
        now: datetime,
        results: list[dict[str, object]],
    ) -> tuple[str, ...]:
        archive = ParquetOHLCVArchive(self.history.archive_root / market)
        blockers: list[str] = []
        for timeframe in VIRTUAL_MARKET_COLLECTION_TIMEFRAMES:
            try:
                manifest = archive.manifest(symbol, timeframe)
                last_close = datetime.fromisoformat(
                    manifest.last_timestamp
                ) + timeframe_duration(timeframe)
                required = max(
                    self.minimum_candles or 1,
                    (self.required_candles_by_timeframe or {}).get(timeframe, 1),
                )
                if manifest.row_count < required:
                    blockers.append(
                        f"MARKET_HISTORY_REFRESH_INSUFFICIENT_CANDLES:{timeframe}"
                    )
                elif manifest.gap_count:
                    blockers.append(f"MARKET_HISTORY_REFRESH_DATASET_GAPS:{timeframe}")
                elif now - last_close > timeframe_duration(timeframe) * 2:
                    blockers.append(f"MARKET_HISTORY_REFRESH_DATA_STALE:{timeframe}")
            except OSError, ValueError, TypeError:
                blockers.append(
                    f"MARKET_HISTORY_REFRESH_DATASET_UNAVAILABLE:{timeframe}"
                )
        if market == "usd_m_futures" and any(
            item.get("kind")
            in {
                "markPriceKlines",
                "indexPriceKlines",
                "funding",
                "open_interest",
            }
            and item.get("status") in {"BLOCKED", "UNAVAILABLE"}
            for item in results
        ):
            blockers.append("FUTURES_DERIVATIVES_CONTEXT_UNAVAILABLE")
        return tuple(sorted(set(blockers)))

    @staticmethod
    def _interleaved_market_work(
        market_work: tuple[tuple[str, tuple[str, ...], JsonTransport | None], ...],
    ) -> tuple[tuple[str, str, JsonTransport], ...]:
        """Return market-symbol work in fair, deterministic rounds."""

        maximum = max(
            (len(symbols) for _, symbols, transport in market_work if transport),
            default=0,
        )
        work: list[tuple[str, str, JsonTransport]] = []
        for index in range(maximum):
            for market, symbols, transport in market_work:
                if transport is not None and index < len(symbols):
                    work.append((market, symbols[index], transport))
        return tuple(work)

    @staticmethod
    def _collection_kinds(market: str) -> tuple[tuple[str, str | None], ...]:
        if market == "spot":
            return tuple(
                ("klines", timeframe) for timeframe in MARKET_HISTORY_TIMEFRAMES
            )
        if market in {"usd_m_futures", "coin_m_futures"}:
            return (
                *(("klines", timeframe) for timeframe in MARKET_HISTORY_TIMEFRAMES),
                *(
                    ("markPriceKlines", timeframe)
                    for timeframe in MARKET_HISTORY_TIMEFRAMES
                ),
                *(
                    ("indexPriceKlines", timeframe)
                    for timeframe in MARKET_HISTORY_TIMEFRAMES
                ),
                ("funding", None),
                ("open_interest", None),
            )
        raise ValueError("collection market is invalid")

    @staticmethod
    def _is_supplemental_stream(kind: str, timeframe: str | None) -> bool:
        """Keep large/non-dashboard streams off the fast dashboard lane."""

        return kind != "klines" or timeframe not in _SCREEN_TIMEFRAMES

    def _interleaved_stream_work(
        self,
        market_work: tuple[tuple[str, str, JsonTransport], ...],
    ) -> tuple[tuple[str, str, JsonTransport, str, str | None], ...]:
        """Finish watched symbols first, then keep the screen universe fresh."""

        streams: list[tuple[str, str, JsonTransport, str, str | None]] = []
        priority_set = frozenset(self.priority_symbols)
        priority_work = tuple(item for item in market_work if item[1] in priority_set)
        background_work = tuple(
            item for item in market_work if item[1] not in priority_set
        )
        # A configured watch symbol should become dashboard-usable without
        # waiting behind the complete eligible universe. This changes only
        # deterministic ordering; it neither skips a stream nor relaxes gates.
        for market, symbol, transport in priority_work:
            for kind, timeframe in self._collection_kinds(market):
                streams.append((market, symbol, transport, kind, timeframe))
        if self.on_symbol_screen is not None:
            # A complete top-50 cycle can exceed the 15m freshness budget. Run
            # each screening timeframe across the full background universe
            # before moving to the next timeframe, so early symbols do not
            # become stale while later symbols are still being collected.
            screen_kinds = tuple(
                ("klines", timeframe) for timeframe in _SCREEN_TIMEFRAMES
            )
            for kind, timeframe in screen_kinds:
                for market, symbol, transport in background_work:
                    if (kind, timeframe) in self._collection_kinds(market):
                        streams.append((market, symbol, transport, kind, timeframe))
            for market, symbol, transport in background_work:
                for kind, timeframe in self._collection_kinds(market):
                    if (kind, timeframe) not in screen_kinds:
                        streams.append((market, symbol, transport, kind, timeframe))
            return tuple(streams)
        # Non-staged full-history runs retain symbol-contiguous streams so the
        # first complete symbol can become available during long backfills.
        for market, symbol, transport in background_work:
            for kind, timeframe in self._collection_kinds(market):
                streams.append((market, symbol, transport, kind, timeframe))
        return tuple(streams)

    def _prioritized_symbols(self, symbols: tuple[str, ...]) -> tuple[str, ...]:
        """Place configured watched symbols ahead of bounded backfill work."""

        eligible = frozenset(symbols)
        priority = tuple(
            symbol for symbol in self.priority_symbols if symbol in eligible
        )
        priority_set = frozenset(priority)
        return priority + tuple(
            symbol for symbol in symbols if symbol not in priority_set
        )

    def _refresh_active_tails(
        self,
        market_work: tuple[tuple[str, tuple[str, ...], JsonTransport | None], ...],
        now: datetime,
        *,
        timeframes: tuple[str, ...] = _DASHBOARD_REFRESH_TIMEFRAMES,
        on_stream_complete: Callable[[], None] | None = None,
        on_timeframe_complete: Callable[[str], None] | None = None,
    ) -> dict[str, object]:
        """Refresh native active bars across the universe before long backfills."""

        statuses: Counter[str] = Counter()
        total_streams = 0
        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            for timeframe in timeframes:
                pending = [
                    executor.submit(
                        self._collect_stream,
                        market,
                        symbol,
                        transport,
                        now,
                        kind="klines",
                        timeframe=timeframe,
                        tail_only=True,
                    )
                    for market, symbols, transport in market_work
                    if market in {"spot", "usd_m_futures"} and transport is not None
                    for symbol in symbols
                ]
                total_streams += len(pending)
                remaining = set(pending)
                while remaining:
                    completed, remaining = wait(
                        remaining,
                        timeout=_TAIL_REFRESH_PROGRESS_WAIT_SECONDS,
                        return_when=FIRST_COMPLETED,
                    )
                    for future in completed:
                        statuses.update((str(future.result().get("status")),))
                    # Check even when no stream finishes: a stalled batch must
                    # not hold the verified universe cache past its TTL.
                    if on_stream_complete is not None:
                        on_stream_complete()
                if on_timeframe_complete is not None:
                    on_timeframe_complete(timeframe)
        return {
            "status": "COMPLETE"
            if statuses["TAIL_CURRENT"] == total_streams
            else "DEGRADED",
            "total_streams": total_streams,
            "current_streams": statuses["TAIL_CURRENT"],
            "stale_streams": statuses["TAIL_STALE"],
            "unavailable_streams": statuses["UNAVAILABLE"],
            "blocked_streams": statuses["BLOCKED"],
        }

    def _collection_plan(self) -> dict[str, object]:
        staged = self.on_symbol_screen is not None
        return {
            "mode": "SCREEN_THEN_ENRICH" if staged else "FULL_HISTORY",
            "screen_timeframes": list(_SCREEN_TIMEFRAMES) if staged else [],
            "enrichment_timeframes": list(_ENRICHMENT_TIMEFRAMES) if staged else [],
            "enrichment_scope": "OPPORTUNITY_CANDIDATES" if staged else "ALL",
            "deferred_streams": [
                "markPriceKlines",
                "indexPriceKlines",
                "funding",
                "open_interest",
                "coin_m_futures",
            ]
            if staged
            else [],
        }

    def _write_collection_progress(
        self,
        *,
        cycle_started_at: datetime,
        active_market: str | None,
        universe_source: str,
        selected_assets: tuple[str, ...],
        wallet_assets: tuple[str, ...],
        market_cap_assets: tuple[str, ...],
        universe_retention: Mapping[str, object] | None,
        completed_symbols: int,
        total_symbols: int,
        completed_streams: int,
        total_streams: int,
        blockers: list[str],
        collector_coverage: Mapping[str, object],
        opportunity_analysis_summary: Mapping[str, int],
        dashboard_opportunity_projection: Mapping[str, object],
        stream_failure_summary: Mapping[str, int],
        active_tail_refresh: Mapping[str, object],
    ) -> None:
        _save(
            self.history.state_path,
            self._candle_progress_payload(
                {
                    "schema_version": "2.0",
                    "status": "COLLECTING",
                    "collection_plan": self._collection_plan(),
                    "current_open_interest": dict(self._current_open_interest_results),
                    "initial_history_days": self.initial_days,
                    "enrichment_history_days": self.enrichment_days,
                    "cycle_started_at": cycle_started_at.isoformat(),
                    "observed_at": datetime.now(UTC).isoformat(),
                    "active_market": active_market,
                    "universe_source": universe_source,
                    "selected_assets": list(selected_assets),
                    "wallet_assets": list(wallet_assets),
                    "market_cap_assets": list(market_cap_assets),
                    "universe_retention": universe_retention,
                    "completed_symbols": completed_symbols,
                    "total_symbols": total_symbols,
                    "completed_streams": completed_streams,
                    "total_streams": total_streams,
                    "completion_ratio": self._completion_ratio(
                        completed_streams, total_streams
                    ),
                    "blockers": sorted(
                        {
                            "MARKET_DATA_CYCLE_IN_PROGRESS",
                            *blockers,
                            *self._current_open_interest_blockers(),
                        }
                    ),
                    "collector_coverage": collector_coverage,
                    "opportunity_analysis_summary": dict(opportunity_analysis_summary),
                    "dashboard_opportunity_projection": dict(
                        dashboard_opportunity_projection
                    ),
                    "stream_failure_summary": dict(stream_failure_summary),
                    "active_tail_refresh": dict(active_tail_refresh),
                    **_SAFE_STATE,
                }
            ),
        )

    def record_recoverable_cycle_failure(
        self,
        observed_at: datetime,
        error: Exception,
    ) -> None:
        """Persist a fail-closed retry state without exposing exception text."""

        if observed_at.utcoffset() is None:
            raise ValueError("observed_at must be timezone-aware")
        try:
            previous = _load(self.history.state_path)
        except OSError, ValueError, TypeError:
            previous = {}
        previous_blockers = previous.get("blockers", ())
        if not isinstance(previous_blockers, (list, tuple)):
            previous_blockers = ()
        blockers = {
            str(item)
            for item in previous_blockers
            if isinstance(item, str) and item != "MARKET_DATA_CYCLE_IN_PROGRESS"
        }
        blockers.add("MARKET_HISTORY_CYCLE_RETRY_PENDING")
        payload: dict[str, object] = {
            "schema_version": "2.0",
            "status": "DEGRADED",
            "observed_at": observed_at.astimezone(UTC).isoformat(),
            "last_error_type": type(error).__name__,
            "last_error_code": _recoverable_error_code(error),
            "recovery_action": "RETRY_NEXT_CYCLE",
            "blockers": sorted(blockers),
            **_SAFE_STATE,
        }
        for key in (
            "cycle_started_at",
            "active_market",
            "completed_symbols",
            "total_symbols",
            "completed_streams",
            "total_streams",
            "completion_ratio",
        ):
            if key in previous:
                payload[key] = previous[key]
        _save(self.history.state_path, payload)

    @staticmethod
    def _completion_ratio(completed: int, total: int) -> str:
        if total <= 0:
            return "0.000000"
        return f"{Decimal(completed) / Decimal(total):.6f}"

    def _collect_symbol(
        self,
        market: str,
        symbol: str,
        transport: JsonTransport,
        now: datetime,
        *,
        on_stream_complete: Callable[[], None] | None = None,
    ) -> list[dict[str, object]]:
        results: list[dict[str, object]] = []
        for kind, timeframe in self._collection_kinds(market):
            results.append(
                self._collect_stream(
                    market,
                    symbol,
                    transport,
                    now,
                    kind=kind,
                    timeframe=timeframe,
                )
            )
            if on_stream_complete is not None:
                on_stream_complete()
        return results

    def _collect_stream(
        self,
        market: str,
        symbol: str,
        transport: JsonTransport,
        now: datetime,
        *,
        kind: str,
        timeframe: str | None,
        history_days: int | None = None,
        tail_only: bool = False,
    ) -> dict[str, object]:
        """Collect exactly one market-data stream with fail-closed evidence."""

        try:
            if self.follow_wall_clock:
                current = self.clock()
                if current.utcoffset() is None:
                    raise ValueError("collector clock must be timezone-aware")
                now = max(now, current.astimezone(UTC))
            if market == "coin_m_futures" and kind == "indexPriceKlines":
                pair = self.coin_m_contracts[symbol][0]
                owner = min(
                    name
                    for name, metadata in self.coin_m_contracts.items()
                    if metadata[0] == pair
                )
                if symbol != owner:
                    result: dict[str, object] = {
                        "status": "SHARED",
                        "dataset_symbol": pair,
                    }
                else:
                    result = self._candles(
                        market,
                        symbol,
                        kind,
                        transport,
                        now,
                        timeframe=timeframe or "5m",
                        history_days=history_days,
                        tail_only=tail_only,
                    )
            elif kind in {"funding", "open_interest"}:
                result = self._details(symbol, kind, now, market=market)
            else:
                if timeframe is None:
                    raise ValueError("candle timeframe is required")
                result = self._candles(
                    market,
                    symbol,
                    kind,
                    transport,
                    now,
                    timeframe=timeframe,
                    history_days=history_days,
                    tail_only=tail_only,
                )
        except (OSError, ValueError, ArithmeticError, ExchangeError) as error:
            result = {
                "status": "BLOCKED",
                "reason": self._safe_stream_failure_reason(error),
            }
        return {
            "market": market,
            "symbol": symbol,
            "kind": kind,
            **({"timeframe": timeframe} if timeframe else {}),
            **result,
        }

    @staticmethod
    def _safe_stream_failure_reason(error: Exception) -> str:
        """Map internal exceptions to bounded codes without leaking details."""

        message = str(error).casefold()
        if "progress exceeds" in message:
            return "PROGRESS_AHEAD_OF_VERIFIED_DATASET"
        if "progress" in message and "invalid" in message:
            return "COLLECTION_PROGRESS_INVALID"
        if "dataset is missing" in message:
            return "VERIFIED_DATASET_MISSING"
        if "checksum" in message or "integrity" in message:
            return "DATASET_INTEGRITY_FAILURE"
        if "conflicting candle" in message:
            return "CONFLICTING_CANDLE"
        if "gap" in message:
            return "DATASET_GAP"
        if "time boundary" in message:
            return "CANDLE_TIME_BOUNDARY_INVALID"
        if "response" in message:
            return "BINANCE_RESPONSE_INVALID"
        if isinstance(error, ExchangeError):
            return "BINANCE_PUBLIC_SOURCE_FAILURE"
        if isinstance(error, OSError):
            return "MARKET_HISTORY_IO_FAILURE"
        if isinstance(error, ArithmeticError):
            return "MARKET_HISTORY_NUMERIC_FAILURE"
        return "MARKET_HISTORY_STREAM_INVALID"

    def _network_totals(self) -> dict[str, int]:
        transports = [
            item
            for item in (self.spot, self.futures, self.coin_m)
            if isinstance(item, MeteredPublicTransport)
        ]
        return {
            "rest_request_count": sum(item.request_count for item in transports),
            "rest_decoded_json_bytes": sum(
                item.decoded_json_bytes for item in transports
            ),
            "archive_downloaded_bytes": self.archive_downloaded_bytes,
            "archive_request_count": self.archive_request_count,
        }

    def _snapshots(
        self,
        market: str,
        symbols: tuple[str, ...],
        transport: JsonTransport,
        now: datetime,
    ) -> None:
        if not symbols:
            return
        kinds: tuple[str, ...] = ("ticker/bookTicker", "ticker/24hr")
        if market != "spot":
            kinds += ("premiumIndex",)
        for kind in kinds:
            self._persist_bulk_snapshot(market, symbols, transport, kind, now)
        if market == "usd_m_futures":
            for symbol in symbols:
                self._refresh_current_open_interest(symbol, now)

    def _persist_bulk_snapshot(
        self,
        market: str,
        symbols: tuple[str, ...],
        transport: JsonTransport,
        kind: str,
        now: datetime,
    ) -> None:
        endpoint = _prefix(market) + kind
        raw = transport.get_json(endpoint)
        if not isinstance(raw, list) or any(not isinstance(item, dict) for item in raw):
            raise ValueError("public bulk snapshot must be an object array")
        selected = [item for item in raw if item.get("symbol") in symbols]
        if {item.get("symbol") for item in selected} != set(symbols):
            raise ValueError("public bulk snapshot coverage is incomplete")
        directory = self.history.archive_root / market / "metadata"
        _save(
            directory / (kind.replace("/", "-") + ".json"),
            {
                "observed_at": now.isoformat(),
                "source": endpoint,
                "rows": selected,
                **_SAFE_STATE,
            },
        )
        if kind == "ticker/24hr":
            _save(
                directory / "wallet-price-coverage.json",
                {
                    "observed_at": now.isoformat(),
                    "source": endpoint,
                    "rows": raw,
                    **_SAFE_STATE,
                },
            )

    def _refresh_current_open_interest(
        self, symbol: str, now: datetime
    ) -> dict[str, object]:
        """Refresh current OI without reading or advancing the historical cursor.

        The bounded observation has its own cadence and never closes an archive
        gap. Failed refreshes replace previous current evidence with a veto.
        """
        if now.utcoffset() is None:
            raise ValueError("current open-interest cutoff must be timezone-aware")
        previous = self._current_open_interest_results.get(symbol)
        if (
            previous is not None
            and 0
            <= (
                now - datetime.fromisoformat(str(previous["observed_at"]))
            ).total_seconds()
            < _MARKET_SNAPSHOT_REFRESH_SECONDS
        ):
            return dict(previous)
        endpoint = "/futures/data/openInterestHist"
        end = now.astimezone(UTC).replace(second=0, microsecond=0)
        start = end - timedelta(minutes=15)
        try:
            raw = self.futures.get_json(
                endpoint,
                {
                    "symbol": symbol,
                    "period": "5m",
                    "startTime": int(start.timestamp() * 1000),
                    "endTime": int(end.timestamp() * 1000),
                    "limit": 4,
                },
            )
            rows = self._validate_current_open_interest(raw, symbol, start, end)
            result: dict[str, object] = {"status": "CURRENT", "rows": rows}
        except (OSError, ValueError, ArithmeticError, ExchangeError) as error:
            result = {
                "status": "BLOCKED",
                "rows": [],
                "reason": self._safe_stream_failure_reason(error),
                "blockers": ["FUTURES_OPEN_INTEREST_UNAVAILABLE_OR_INVALID"],
            }
        payload = {
            **result,
            "symbol": symbol,
            "source": endpoint,
            "observed_at": now.isoformat(),
            **_SAFE_STATE,
        }
        _save(
            self.history.archive_root
            / "usd_m_futures"
            / symbol
            / "details"
            / "open_interest"
            / "current.json",
            payload,
        )
        summary = {key: value for key, value in payload.items() if key != "rows"}
        self._current_open_interest_results[symbol] = summary
        return dict(summary)

    def _current_open_interest_blockers(self) -> tuple[str, ...]:
        """Keep current-source failures visible separately from archive gaps."""
        return tuple(
            f"FUTURES_CURRENT_OPEN_INTEREST_UNAVAILABLE:{symbol}"
            for symbol, result in sorted(self._current_open_interest_results.items())
            if result["status"] != "CURRENT"
        )

    @staticmethod
    def _validate_current_open_interest(
        raw: object, symbol: str, start: datetime, end: datetime
    ) -> list[dict[str, object]]:
        """Validate exact source rows; never fill gaps or synthesize values."""
        if not isinstance(raw, list) or not 1 <= len(raw) <= 4:
            raise ValueError("current open-interest response count is invalid")
        rows: list[dict[str, object]] = []
        previous: int | None = None
        for item in raw:
            if not isinstance(item, dict) or item.get("symbol") != symbol:
                raise ValueError("current open-interest response identity is invalid")
            stamp = int(str(item.get("timestamp")))
            if not int(start.timestamp() * 1000) <= stamp <= int(
                end.timestamp() * 1000
            ) or (previous is not None and stamp - previous != 300_000):
                raise ValueError("current open-interest response chronology is invalid")
            for name in ("sumOpenInterest", "sumOpenInterestValue"):
                value = Decimal(str(item.get(name)))
                if not value.is_finite() or value <= 0:
                    raise ValueError("current open-interest response value is invalid")
            previous = stamp
            rows.append(dict(item))
        return rows

    def _progress(
        self,
        directory: Path,
        now: datetime,
        *,
        extend_history: bool = False,
        initial_start: datetime | None = None,
        maximum_cursor: datetime | None = None,
        cursor_tolerance: timedelta = timedelta(0),
        rolling_window: bool = False,
    ) -> tuple[Path, dict[str, object], datetime]:
        path = directory / "collection-progress.json"
        if path.exists():
            state = _load(path)
            if not {"next_at", "requested_start"} <= state.keys():
                raise ValueError("collection progress fields are missing")
            start = datetime.fromisoformat(str(state["next_at"]))
            origin = datetime.fromisoformat(str(state["requested_start"]))
            if start.utcoffset() is None or origin.utcoffset() is None:
                raise ValueError("collection progress is invalid or in the future")
            if (
                maximum_cursor is not None
                and cursor_tolerance > timedelta(0)
                and maximum_cursor < start <= maximum_cursor + cursor_tolerance
            ):
                start = maximum_cursor
                state["next_at"] = start.isoformat()
                state["closed_boundary_repaired_at"] = now.isoformat()
                _save(path, state)
            if not origin <= start <= now:
                raise ValueError("collection progress is invalid or in the future")
            required_start = initial_start or (
                now.replace(hour=0, minute=0, second=0, microsecond=0)
                - timedelta(days=self.initial_days)
            )
            if rolling_window and origin < required_start:
                state["previous_requested_start"] = origin.isoformat()
                state["requested_start"] = required_start.isoformat()
                state["next_at"] = max(start, required_start).isoformat()
                state["rolling_window_advanced_at"] = now.isoformat()
                _save(path, state)
                start = max(start, required_start)
            if extend_history and origin > required_start:
                # Older collectors used a shorter bootstrap window.  Extend it
                # backwards without dropping verified parquet data, so the
                # closed 1d quality requirement can eventually be met.
                state["requested_start"] = required_start.isoformat()
                state["next_at"] = required_start.isoformat()
                state["coverage_extended_at"] = now.isoformat()
                _save(path, state)
                start = required_start
        else:
            start = initial_start or (
                now.replace(hour=0, minute=0, second=0, microsecond=0)
                - timedelta(days=self.initial_days)
            )
            state = {
                "requested_start": start.isoformat(),
                "next_at": start.isoformat(),
                **_SAFE_STATE,
            }
            _save(path, state)
        return path, state, start

    @staticmethod
    def _vision_kline_key(
        market: str,
        symbol: str,
        kind: str,
        timeframe: str,
        start: datetime,
        closed_history_end: datetime,
    ) -> tuple[str, datetime]:
        """Return one exact-interval Vision archive and its covered end.

        Monthly archives sharply reduce bootstrap requests. Daily archives fill
        partial months, without substituting a different source interval.
        """

        market_root = {
            "spot": "spot",
            "usd_m_futures": "futures/um",
            "coin_m_futures": "futures/cm",
        }[market]
        month_start = start.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        following_month = (
            month_start.replace(year=month_start.year + 1, month=1)
            if month_start.month == 12
            else month_start.replace(month=month_start.month + 1)
        )
        # A complete published monthly archive can satisfy a partial first
        # month too; the parser selects only rows at or after ``start``. This
        # replaces up to 30 daily ZIP plus checksum pairs with one verified
        # monthly pair without widening the requested history boundary.
        if following_month <= closed_history_end:
            month = month_start.strftime("%Y-%m")
            return (
                f"data/{market_root}/monthly/{kind}/{symbol}/{timeframe}/"
                f"{symbol}-{timeframe}-{month}.zip",
                following_month,
            )
        day_end = min(start + timedelta(days=1), closed_history_end)
        return (
            f"data/{market_root}/daily/{kind}/{symbol}/{timeframe}/"
            f"{symbol}-{timeframe}-{start.date().isoformat()}.zip",
            day_end,
        )

    @staticmethod
    def _parse_vision_candles(
        key: str,
        payload: bytes,
        start: datetime,
        end: datetime,
        *,
        interval: timedelta,
    ) -> tuple[OHLCVCandle, ...]:
        """Parse the requested exact interval from a verified Vision archive."""

        rows = _csv_rows(key, payload)
        if rows and (not rows[0] or not rows[0][0].strip().isdigit()):
            rows = rows[1:]
        selected: list[object] = []
        for row in rows:
            if not row:
                continue
            try:
                epoch = int(row[0])
                divisor = 1_000_000 if epoch >= 100_000_000_000_000 else 1_000
                timestamp = datetime.fromtimestamp(epoch / divisor, tz=UTC)
            except IndexError, OSError, ValueError:
                raise ValueError("Vision kline timestamp is invalid") from None
            if start <= timestamp < end:
                selected.append(row)
        if not selected:
            raise MarketHistorySourceUnavailableError(key)
        return ContinuousMarketHistory._parse_rows(
            selected, start, end, interval=interval
        )

    def _record_archive_source(self, source: object) -> None:
        """Accumulate cache evidence safely while workers fetch distinct archives."""

        with self._metrics_lock:
            self.archive_request_count += int(
                getattr(source, "network_request_count", 0)
            )
            self.archive_downloaded_bytes += int(getattr(source, "downloaded_bytes", 0))

    def _candle_initial_start(
        self,
        now: datetime,
        interval: timedelta,
        *,
        history_days: int | None = None,
        timeframe: str | None = None,
    ) -> datetime | None:
        """Keep the configured history horizon and deterministic candle floor."""

        interval_seconds = int(interval.total_seconds())
        anchor = now.replace(second=0, microsecond=0)
        configured_anchor = anchor.replace(hour=0, minute=0)
        requested_days = self.initial_days if history_days is None else history_days
        start = configured_anchor - timedelta(days=requested_days)
        if self.minimum_candles is not None:
            # Never narrow a requested historical horizon to the minimum
            # analysis window. Conversely, daily data retains the existing
            # 200-closed-candle hard gate even when the requested horizon is
            # three months.
            start = min(start, anchor - interval * (self.minimum_candles + 1))
        if timeframe is not None and self.required_candles_by_timeframe is not None:
            required = self.required_candles_by_timeframe.get(timeframe)
            if required is not None:
                start = min(start, anchor - interval * (required + 1))
        aligned_epoch = int(start.timestamp()) // interval_seconds * interval_seconds
        return datetime.fromtimestamp(aligned_epoch, tz=UTC)

    @staticmethod
    def _flush_vision_pending(
        *,
        archive: ParquetOHLCVArchive,
        dataset_symbol: str,
        timeframe: str,
        pending_candles: list[OHLCVCandle],
        pending_source_hashes: list[str],
        generated_at: datetime,
        state: dict[str, object],
        progress_path: Path,
        next_at: datetime,
        replace_conflicts_from_sources: tuple[str, ...],
    ) -> None:
        if not pending_candles:
            return
        source_digest = (
            pending_source_hashes[0]
            if len(pending_source_hashes) == 1
            else sha256("".join(pending_source_hashes).encode()).hexdigest()
        )
        archive.update(
            dataset_symbol,
            timeframe,
            tuple(pending_candles),
            source=f"BINANCE_VISION_DIRECT_{timeframe.upper()}_SHA256:{source_digest}",
            generated_at=generated_at,
            replace_conflicts_from_sources=replace_conflicts_from_sources,
        )
        state["next_at"] = next_at.isoformat()
        _save(progress_path, state)
        pending_candles.clear()
        pending_source_hashes.clear()

    @staticmethod
    def _vision_first_available(state: Mapping[str, object]) -> datetime | None:
        raw_first_available = state.get("first_available_at")
        known_first_available = (
            datetime.fromisoformat(str(raw_first_available))
            if raw_first_available
            else None
        )
        if (
            known_first_available is not None
            and known_first_available.utcoffset() is None
        ):
            raise ValueError("collection first available boundary is invalid")
        return known_first_available

    def _handle_missing_vision_archive(
        self,
        *,
        archive: ParquetOHLCVArchive,
        dataset_symbol: str,
        timeframe: str,
        pending_candles: list[OHLCVCandle],
        pending_source_hashes: list[str],
        generated_at: datetime,
        state: dict[str, object],
        progress_path: Path,
        cursor: datetime,
        archive_end: datetime,
        replace_conflicts_from_sources: tuple[str, ...],
    ) -> tuple[datetime, dict[str, object] | None, bool]:
        known_first_available = self._vision_first_available(state)
        self._flush_vision_pending(
            archive=archive,
            dataset_symbol=dataset_symbol,
            timeframe=timeframe,
            pending_candles=pending_candles,
            pending_source_hashes=pending_source_hashes,
            generated_at=generated_at,
            state=state,
            progress_path=progress_path,
            next_at=cursor,
            replace_conflicts_from_sources=replace_conflicts_from_sources,
        )
        if known_first_available is None or archive_end <= known_first_available:
            state["next_at"] = archive_end.isoformat()
            _save(progress_path, state)
            return archive_end, None, True
        return (
            cursor,
            {
                "status": "UNAVAILABLE",
                "next_at": cursor.isoformat(),
                "reason": "BINANCE_VISION_ARCHIVE_UNAVAILABLE",
            },
            False,
        )

    def _validate_vision_chunk_start(
        self,
        *,
        archive: ParquetOHLCVArchive,
        dataset_symbol: str,
        timeframe: str,
        pending_candles: list[OHLCVCandle],
        pending_source_hashes: list[str],
        generated_at: datetime,
        state: dict[str, object],
        progress_path: Path,
        cursor: datetime,
        first_timestamp: datetime,
        replace_conflicts_from_sources: tuple[str, ...],
    ) -> tuple[datetime, dict[str, object] | None]:
        if first_timestamp <= cursor or not state.get("first_available_at"):
            return cursor, None
        known_first_available = self._vision_first_available(state)
        if first_timestamp == known_first_available:
            return first_timestamp, None
        if (
            known_first_available is not None
            and cursor < first_timestamp < known_first_available
        ):
            # A recent REST seed is only the earliest verified *local* bar.
            # An older checksum-verified native archive moves that boundary
            # backwards without asserting that pre-listing bars existed.
            state["first_available_at"] = first_timestamp.isoformat()
            _save(progress_path, state)
            return first_timestamp, None
        self._flush_vision_pending(
            archive=archive,
            dataset_symbol=dataset_symbol,
            timeframe=timeframe,
            pending_candles=pending_candles,
            pending_source_hashes=pending_source_hashes,
            generated_at=generated_at,
            state=state,
            progress_path=progress_path,
            next_at=cursor,
            replace_conflicts_from_sources=replace_conflicts_from_sources,
        )
        return cursor, {
            "status": "UNAVAILABLE",
            "next_at": cursor.isoformat(),
            "reason": "KLINE_GAP",
        }

    def _vision_history(
        self,
        *,
        market: str,
        symbol: str,
        kind: str,
        timeframe: str,
        archive: ParquetOHLCVArchive,
        dataset_symbol: str,
        state: dict[str, object],
        progress_path: Path,
        cursor: datetime,
        closed_history_end: datetime,
        interval: timedelta,
        now: datetime,
        replace_conflicts_from_sources: tuple[
            str, ...
        ] = _COMPATIBLE_DERIVED_SOURCE_PREFIXES,
    ) -> tuple[datetime, dict[str, object] | None]:
        """Materialize all published closed history without public REST calls."""

        pending_candles: list[OHLCVCandle] = []
        pending_source_hashes: list[str] = []
        attempted_archives = 0
        while (
            cursor < closed_history_end
            and attempted_archives < self.archives_per_stream
        ):
            month_start = cursor.replace(
                day=1, hour=0, minute=0, second=0, microsecond=0
            )
            following_month = (
                month_start.replace(year=month_start.year + 1, month=1)
                if month_start.month == 12
                else month_start.replace(month=month_start.month + 1)
            )
            # Dashboard intervals fit within the bounded REST page budget for
            # one partial month. Avoiding one ZIP plus checksum per day removes
            # the dominant bootstrap request overhead. Native interval archives
            # remain background work when a bounded REST tail is sufficient.
            if (
                timeframe in _DASHBOARD_REFRESH_TIMEFRAMES
                and following_month > closed_history_end
            ):
                break
            key, archive_end = self._vision_kline_key(
                market,
                symbol,
                kind,
                timeframe,
                cursor,
                closed_history_end,
            )
            try:
                attempted_archives += 1
                source, payload = self.history.source_cache.verified(key, kind=kind)
                self._record_archive_source(source)
                candles = self._parse_vision_candles(
                    key, payload, cursor, archive_end, interval=interval
                )
            except MarketHistorySourceUnavailableError:
                # An archive may legitimately predate a new symbol's listing.
                # Search forward through closed history without replacing that
                # missing period with high-volume REST backfill requests. This
                # also applies when a retained dataset already proved a later
                # first-available boundary and the requested history horizon
                # is subsequently extended backwards.
                cursor, unavailable, should_continue = (
                    self._handle_missing_vision_archive(
                        archive=archive,
                        dataset_symbol=dataset_symbol,
                        timeframe=timeframe,
                        pending_candles=pending_candles,
                        pending_source_hashes=pending_source_hashes,
                        generated_at=now,
                        state=state,
                        progress_path=progress_path,
                        cursor=cursor,
                        archive_end=archive_end,
                        replace_conflicts_from_sources=replace_conflicts_from_sources,
                    )
                )
                if should_continue:
                    continue
                return cursor, unavailable
            except ValueError as error:
                if (
                    timeframe in _DASHBOARD_REFRESH_TIMEFRAMES
                    and "kline page contains a gap" in str(error).casefold()
                ):
                    break
                raise
            cursor, gap = self._validate_vision_chunk_start(
                archive=archive,
                dataset_symbol=dataset_symbol,
                timeframe=timeframe,
                pending_candles=pending_candles,
                pending_source_hashes=pending_source_hashes,
                generated_at=now,
                state=state,
                progress_path=progress_path,
                cursor=cursor,
                first_timestamp=candles[0].timestamp,
                replace_conflicts_from_sources=replace_conflicts_from_sources,
            )
            if gap is not None:
                return cursor, gap
            state.setdefault("first_available_at", candles[0].timestamp.isoformat())
            pending_candles.extend(candles)
            pending_source_hashes.append(str(source.sha256))
            cursor = candles[-1].timestamp + interval
            if cursor < archive_end:
                self._flush_vision_pending(
                    archive=archive,
                    dataset_symbol=dataset_symbol,
                    timeframe=timeframe,
                    pending_candles=pending_candles,
                    pending_source_hashes=pending_source_hashes,
                    generated_at=now,
                    state=state,
                    progress_path=progress_path,
                    next_at=cursor,
                    replace_conflicts_from_sources=replace_conflicts_from_sources,
                )
                return cursor, {
                    "status": "UNAVAILABLE",
                    "next_at": cursor.isoformat(),
                    "reason": "KLINE_GAP",
                }
            if len(pending_source_hashes) >= _VISION_ARCHIVE_BATCH_SIZE:
                self._flush_vision_pending(
                    archive=archive,
                    dataset_symbol=dataset_symbol,
                    timeframe=timeframe,
                    pending_candles=pending_candles,
                    pending_source_hashes=pending_source_hashes,
                    generated_at=now,
                    state=state,
                    progress_path=progress_path,
                    next_at=cursor,
                    replace_conflicts_from_sources=replace_conflicts_from_sources,
                )
        self._flush_vision_pending(
            archive=archive,
            dataset_symbol=dataset_symbol,
            timeframe=timeframe,
            pending_candles=pending_candles,
            pending_source_hashes=pending_source_hashes,
            generated_at=now,
            state=state,
            progress_path=progress_path,
            next_at=cursor,
            replace_conflicts_from_sources=replace_conflicts_from_sources,
        )
        yielded: dict[str, object] = {
            "status": "BACKFILLING",
            "next_at": cursor.isoformat(),
            "reason": "ARCHIVE_BATCH_YIELDED",
        }
        return cursor, yielded if (
            cursor < closed_history_end
            and attempted_archives >= self.archives_per_stream
        ) else None

    def _candles(
        self,
        market: str,
        symbol: str,
        kind: str,
        transport: JsonTransport,
        now: datetime,
        *,
        timeframe: str = "5m",
        history_days: int | None = None,
        tail_only: bool = False,
    ) -> dict[str, object]:
        dataset_symbol = (
            self.coin_m_contracts[symbol][0]
            if market == "coin_m_futures" and kind == "indexPriceKlines"
            else symbol
        )
        key = (market, kind, dataset_symbol, timeframe)
        with self._dataset_locks_guard:
            dataset_lock = self._dataset_locks.setdefault(key, Lock())
        with dataset_lock:
            return self._candles_unlocked(
                market,
                symbol,
                kind,
                transport,
                now,
                timeframe=timeframe,
                history_days=history_days,
                tail_only=tail_only,
            )

    def _candles_unlocked(
        self,
        market: str,
        symbol: str,
        kind: str,
        transport: JsonTransport,
        now: datetime,
        *,
        timeframe: str = "5m",
        history_days: int | None = None,
        tail_only: bool = False,
    ) -> dict[str, object]:
        if timeframe not in MARKET_HISTORY_TIMEFRAMES:
            raise ValueError("candle timeframe is invalid")
        interval = timeframe_duration(timeframe)
        suffix = {
            "klines": "",
            "markPriceKlines": "_mark",
            "indexPriceKlines": "_index",
        }[kind]
        archive = ParquetOHLCVArchive(self.history.archive_root / f"{market}{suffix}")
        dataset_symbol = (
            self.coin_m_contracts[symbol][0]
            if market == "coin_m_futures" and kind == "indexPriceKlines"
            else symbol
        )
        directory = archive.root / dataset_symbol
        progress_directory = directory / timeframe
        if self.scoped_selection is not None:
            progress_directory = progress_directory / "profiles" / "top5-1000-month"
        interval_seconds = int(interval.total_seconds())
        end = datetime.fromtimestamp(
            int(now.timestamp()) // interval_seconds * interval_seconds,
            tz=UTC,
        )
        progress_path, state, cursor = self._progress(
            progress_directory,
            now,
            extend_history=True,
            initial_start=(self.scoped_window_starts or {}).get((market, timeframe))
            or self._candle_initial_start(
                now, interval, history_days=history_days, timeframe=timeframe
            ),
            maximum_cursor=end,
            cursor_tolerance=interval,
            rolling_window=self.scoped_selection is not None,
        )
        # Check the durable dataset before trusting progress; never silently reset
        # corrupt/missing storage and thereby skip an offline interval.
        parquet = directory / f"{timeframe}.parquet"
        replace_conflicts_from_sources: tuple[str, ...] = (
            _COMPATIBLE_DERIVED_SOURCE_PREFIXES
        )
        verified_ranges: list[tuple[datetime, datetime]] = []
        if (
            not parquet.exists()
            and not state.get("first_available_at")
            and self.vision_history_enabled
        ):
            # Bootstrap the latest native bars before extending backwards. A
            # multi-year bootstrap must not withhold today's market data.
            seeded = self._refresh_current_candle_tail(
                market=market,
                symbol=symbol,
                kind=kind,
                timeframe=timeframe,
                transport=transport,
                archive=archive,
                dataset_symbol=dataset_symbol,
                directory=directory,
                manifest=None,
                start=max(cursor, end - interval * 499),
                end=end,
                interval=interval,
                now=now,
                replace_conflicts_from_sources=replace_conflicts_from_sources,
            )
            if seeded is not None:
                state["first_available_at"] = seeded.first_timestamp
                _save(progress_path, state)
                if self.scoped_selection is not None:
                    return {
                        "status": "BACKFILLING",
                        "source": "BINANCE_PUBLIC_REST_NATIVE_TAIL",
                    }
        if parquet.exists():
            manifest = archive.manifest(dataset_symbol, timeframe)
            manifest_first = datetime.fromisoformat(manifest.first_timestamp)
            raw_first_available = state.get("first_available_at")
            known_first_available = (
                datetime.fromisoformat(str(raw_first_available))
                if raw_first_available
                else None
            )
            if (
                known_first_available is not None
                and known_first_available.utcoffset() is None
            ):
                raise ValueError("collection first available boundary is invalid")
            if known_first_available is None or manifest_first < known_first_available:
                state["first_available_at"] = manifest.first_timestamp
                _save(progress_path, state)
            if manifest.gaps and not tail_only and self.scoped_selection is None:
                # Collapse identical legacy rows through the canonical merge;
                # conflicting values remain an integrity failure.
                manifest = archive.update(
                    dataset_symbol,
                    timeframe,
                    archive.read(dataset_symbol, timeframe),
                    source=manifest.source,
                    generated_at=now,
                )
            manifest_last = datetime.fromisoformat(manifest.last_timestamp)
            manifest_generated = datetime.fromisoformat(manifest.generated_at)
            if manifest_generated < manifest_last + interval:
                if self.scoped_selection is not None:
                    raise ValueError("profile cannot truncate unclosed historical data")
                # Compatibility repair for collectors that persisted the last
                # still-open candle. Its generation timestamp is durable proof
                # that the provider value was sampled before the candle closed.
                # Never broaden this to an arbitrary direct-source conflict:
                # genuinely closed conflicting candles must remain fail-closed.
                archive.truncate_from(
                    dataset_symbol,
                    timeframe,
                    start_at=manifest_last,
                    source="UNCLOSED_CANDLE_COMPATIBILITY_REPAIR",
                    generated_at=now,
                )
                cursor = min(cursor, manifest_last)
                state["next_at"] = cursor.isoformat()
                state["unclosed_candle_repaired_at"] = now.isoformat()
                _save(progress_path, state)
                manifest = archive.manifest(dataset_symbol, timeframe)
            if datetime.fromisoformat(manifest.last_timestamp) >= end:
                if self.scoped_selection is not None:
                    raise ValueError(
                        "profile cannot truncate post-cutoff historical data"
                    )
                manifest = archive.truncate_from(
                    dataset_symbol,
                    timeframe,
                    start_at=end,
                    source="CLOSED_CANDLE_BOUNDARY_REPAIR",
                    generated_at=now,
                )
            tail_start = datetime.fromisoformat(manifest.last_timestamp) + interval
            if tail_start < end and (
                self.scoped_selection is None or self.scoped_tail_priority
            ):
                # Historical availability gaps must remain visible, but they must
                # not prevent the already verified active listing segment from
                # receiving its latest closed candles. Refresh the contiguous
                # tail before walking backwards into an unavailable history
                # window; collection progress continues to point at that window.
                refreshed = self._refresh_current_candle_tail(
                    market=market,
                    symbol=symbol,
                    kind=kind,
                    timeframe=timeframe,
                    transport=transport,
                    archive=archive,
                    dataset_symbol=dataset_symbol,
                    directory=directory,
                    manifest=manifest,
                    start=max(tail_start, end - 499 * interval)
                    if self.scoped_selection is not None
                    else tail_start,
                    end=end,
                    interval=interval,
                    now=now,
                    replace_conflicts_from_sources=replace_conflicts_from_sources,
                )
                if refreshed is not None:
                    manifest = refreshed
                if self.scoped_selection is not None:
                    return {"status": "BACKFILLING", "next_at": state["next_at"]}
            last = datetime.fromisoformat(manifest.last_timestamp) + interval
            if cursor > last:
                raise ValueError("collection progress exceeds the verified dataset")
            if manifest.gaps:
                gap_start = (
                    datetime.fromisoformat(manifest.gaps[0].split("->")[0]) + interval
                )
                cursor = min(cursor, gap_start)
            range_start = datetime.fromisoformat(manifest.first_timestamp)
            for gap in manifest.gaps:
                left, right = (
                    datetime.fromisoformat(value) for value in gap.split("->")
                )
                if right <= left:
                    raise ValueError("dataset sequence is invalid")
                verified_ranges.append((range_start, left + interval))
                range_start = right
            verified_ranges.append((range_start, last))
        elif state.get("first_available_at"):
            raise ValueError("collection dataset is missing")

        if tail_only:
            if not parquet.exists():
                return {"status": "UNAVAILABLE", "reason": "ACTIVE_TAIL_UNAVAILABLE"}
            active_manifest = archive.manifest(dataset_symbol, timeframe)
            active_last = datetime.fromisoformat(active_manifest.last_timestamp)
            return {
                "status": "TAIL_CURRENT"
                if active_last + interval >= end
                else "TAIL_STALE",
                "last_timestamp": active_manifest.last_timestamp,
                "next_at": state["next_at"],
            }

        def missing_window(start: datetime) -> tuple[datetime, datetime]:
            for stored_start, stored_end in verified_ranges:
                if start < stored_start:
                    return start, min(end, stored_start)
                if start < stored_end:
                    start = stored_end
            return start, end

        cursor, request_end = missing_window(cursor)
        # Use checksum-verified native Vision archives for the exact missing
        # window, including a history extension or an internal gap in an
        # existing dataset. Bounding the archive walk at ``request_end`` avoids
        # replaying already verified rows while eliminating hundreds of small
        # REST pages for 5m candidate enrichment.
        vision_end = min(
            now.replace(hour=0, minute=0, second=0, microsecond=0),
            request_end,
            end,
        )
        if self.vision_history_enabled and cursor < vision_end:
            cursor, unavailable = self._vision_history(
                market=market,
                symbol=symbol,
                kind=kind,
                timeframe=timeframe,
                archive=archive,
                dataset_symbol=dataset_symbol,
                state=state,
                progress_path=progress_path,
                cursor=cursor,
                closed_history_end=vision_end,
                interval=interval,
                now=now,
                replace_conflicts_from_sources=replace_conflicts_from_sources,
            )
            if unavailable is not None and unavailable.get("reason") not in {
                "BINANCE_VISION_ARCHIVE_UNAVAILABLE",
                "KLINE_GAP",
            }:
                return unavailable
            if self.scoped_selection is not None:
                # One bounded archive/checksum recovery chunk per stream turn.
                return {"status": "BACKFILLING", "next_at": state["next_at"]}
        source = f"BINANCE_PUBLIC_REST_{timeframe.upper()}"
        pending_candles: list[OHLCVCandle] = []

        def flush_rest_batch() -> None:
            nonlocal cursor
            if not pending_candles:
                return
            closed_batch = tuple(pending_candles)
            updated = archive.update(
                dataset_symbol,
                timeframe,
                closed_batch,
                source=source,
                generated_at=now,
                replace_conflicts_from_sources=replace_conflicts_from_sources,
            )
            last_stored = datetime.fromisoformat(updated.last_timestamp)
            state.setdefault(
                "first_available_at", pending_candles[0].timestamp.isoformat()
            )
            if not updated.gaps:
                cursor = max(cursor, last_stored + interval)
            state["next_at"] = cursor.isoformat()
            _save(progress_path, state)
            pending_candles.clear()

        for _ in range(self.pages_per_stream):
            cursor, request_end = missing_window(cursor)
            if cursor >= end:
                break
            if self.scoped_selection is not None:
                request_end = min(request_end, cursor + 499 * interval)
            rows: list[object]
            prefix = _prefix(market)
            remaining_intervals = max(
                1,
                int(
                    (
                        (request_end - cursor).total_seconds()
                        + interval.total_seconds()
                        - 1
                    )
                    // interval.total_seconds()
                ),
            )
            params: dict[str, str | int] = {
                "pair" if kind == "indexPriceKlines" else "symbol": symbol,
                "interval": timeframe,
                "startTime": int(cursor.timestamp() * 1000),
                "endTime": int(request_end.timestamp() * 1000) - 1,
                "limit": min(
                    499,
                    remaining_intervals,
                ),
            }
            if market == "coin_m_futures" and kind == "indexPriceKlines":
                params["pair"] = self.coin_m_contracts[symbol][0]
            raw = transport.get_json(prefix + kind, params)
            if not isinstance(raw, list):
                raise ValueError("kline response must be an array")
            rows = raw
            if not rows:
                flush_rest_batch()
                return {"status": "UNAVAILABLE", "next_at": cursor.isoformat()}
            if len(rows) > 499:
                raise ValueError("kline response exceeds its page limit")
            candles = self._parse_rows(rows, cursor, request_end, interval=interval)
            if candles[0].timestamp > cursor and state.get("first_available_at"):
                flush_rest_batch()
                return {
                    "status": "UNAVAILABLE",
                    "next_at": cursor.isoformat(),
                    "reason": "KLINE_GAP",
                }
            # Keep all twelve source fields, including quote/taker volume and
            # trade count, alongside the existing OHLCV compatibility projection.
            raw_payload: dict[str, object] = {
                "source": source,
                "volume_unit": "CONTRACTS"
                if market == "coin_m_futures" and kind == "klines"
                else "PROVIDER_NATIVE",
                "rows": rows,
                **_SAFE_STATE,
            }
            digest = sha256(
                json.dumps(raw_payload, sort_keys=True).encode()
            ).hexdigest()
            _save(directory / "sources" / f"{digest}.json", raw_payload)
            pending_candles.extend(candles)
            cursor = candles[-1].timestamp + interval
        flush_rest_batch()
        cursor, _ = missing_window(cursor)
        if state.get("next_at") != cursor.isoformat():
            state["next_at"] = cursor.isoformat()
            _save(progress_path, state)
        if cursor >= end and self.required_candles_by_timeframe is not None:
            # Recheck the persisted, checksum-verified dataset after fetching.
            # A completed source walk is not proof of the requested window:
            # recently listed symbols may have fewer real candles available.
            verified = archive.manifest(dataset_symbol, timeframe)
            required = self.required_candles_by_timeframe.get(timeframe)
            if verified.gap_count:
                return {
                    "status": "UNAVAILABLE",
                    "reason": "DATASET_GAP",
                    "next_at": cursor.isoformat(),
                }
            if required is not None and verified.row_count < required:
                return {
                    "status": "UNAVAILABLE",
                    "reason": "INSUFFICIENT_CANDLES",
                    "next_at": cursor.isoformat(),
                    "available_candles": verified.row_count,
                    "required_candles": required,
                }
            if datetime.fromisoformat(verified.last_timestamp) + interval < end:
                return {
                    "status": "UNAVAILABLE",
                    "reason": "STALE_CANDLES",
                    "next_at": cursor.isoformat(),
                }
        return {
            "status": "CURRENT" if cursor >= end else "BACKFILLING",
            "next_at": cursor.isoformat(),
            "requested_start": state["requested_start"],
            "first_available_at": state.get("first_available_at"),
        }

    def _refresh_current_candle_tail(
        self,
        *,
        market: str,
        symbol: str,
        kind: str,
        timeframe: str,
        transport: JsonTransport,
        archive: ParquetOHLCVArchive,
        dataset_symbol: str,
        directory: Path,
        manifest: DatasetManifest | None,
        start: datetime,
        end: datetime,
        interval: timedelta,
        now: datetime,
        replace_conflicts_from_sources: tuple[str, ...],
    ) -> DatasetManifest | None:
        """Refresh a verified active segment without hiding older gaps."""

        cursor = start
        pending: list[OHLCVCandle] = []
        source = f"BINANCE_PUBLIC_REST_{timeframe.upper()}"
        prefix = _prefix(market)
        for _ in range(self.pages_per_stream):
            if cursor >= end:
                break
            remaining_intervals = max(
                1,
                int(
                    ((end - cursor).total_seconds() + interval.total_seconds() - 1)
                    // interval.total_seconds()
                ),
            )
            params: dict[str, str | int] = {
                "pair" if kind == "indexPriceKlines" else "symbol": symbol,
                "interval": timeframe,
                "startTime": int(cursor.timestamp() * 1000),
                "endTime": int(end.timestamp() * 1000) - 1,
                "limit": min(499, remaining_intervals),
            }
            if market == "coin_m_futures" and kind == "indexPriceKlines":
                params["pair"] = self.coin_m_contracts[symbol][0]
            raw = transport.get_json(prefix + kind, params)
            if not isinstance(raw, list):
                raise ValueError("kline response must be an array")
            if not raw:
                break
            if len(raw) > 499:
                raise ValueError("kline response exceeds its page limit")
            candles = self._parse_rows(raw, cursor, end, interval=interval)
            if candles[0].timestamp > cursor and manifest is not None:
                break
            raw_payload: dict[str, object] = {
                "source": source,
                "volume_unit": "CONTRACTS"
                if market == "coin_m_futures" and kind == "klines"
                else "PROVIDER_NATIVE",
                "rows": raw,
                **_SAFE_STATE,
            }
            digest = sha256(
                json.dumps(raw_payload, sort_keys=True).encode()
            ).hexdigest()
            _save(directory / "sources" / f"{digest}.json", raw_payload)
            pending.extend(candles)
            cursor = candles[-1].timestamp + interval
        if not pending:
            return manifest
        return archive.append_verified_tail(
            dataset_symbol,
            timeframe,
            tuple(pending),
            source=source,
            generated_at=now,
            replace_conflicts_from_sources=replace_conflicts_from_sources,
        )

    @staticmethod
    def _parse_rows(
        rows: list[object],
        start: datetime,
        end: datetime,
        *,
        interval: timedelta = _DEFAULT_KLINE_INTERVAL,
    ) -> tuple[OHLCVCandle, ...]:
        candles: list[OHLCVCandle] = []
        for raw in rows:
            if not isinstance(raw, (list, tuple)) or len(raw) != 12:
                raise ValueError("kline must have twelve fields")
            values = [str(value) for value in raw]
            epoch = int(values[0])
            divisor = 1_000_000 if epoch >= 100_000_000_000_000 else 1000
            timestamp = datetime.fromtimestamp(epoch / divisor, tz=UTC)
            close_at = datetime.fromtimestamp(int(values[6]) / divisor, tz=UTC)
            if (
                not start <= timestamp < end
                or timestamp.second
                or timestamp.microsecond
                or not timestamp <= close_at < timestamp + interval
            ):
                raise ValueError("kline time boundary is invalid")
            if candles and timestamp != candles[-1].timestamp + interval:
                raise ValueError(
                    "kline page contains a gap, duplicate, or reversed cursor"
                )
            for index in (5, 7, 9, 10):
                number = Decimal(values[index])
                if not number.is_finite() or number < 0:
                    raise ValueError("kline volume is invalid")
            if int(values[8]) < 0:
                raise ValueError("kline trade count is invalid")
            candles.append(
                OHLCVCandle(
                    timestamp=timestamp,
                    open=Decimal(values[1]),
                    high=Decimal(values[2]),
                    low=Decimal(values[3]),
                    close=Decimal(values[4]),
                    volume=Decimal(values[5]),
                )
            )
        return tuple(candles)

    def _details(
        self, symbol: str, kind: str, now: datetime, *, market: str = "usd_m_futures"
    ) -> dict[str, object]:
        directory = self.history.archive_root / market / symbol / "details" / kind
        progress_directory = directory
        if self.scoped_selection is not None:
            progress_directory = directory / "profiles" / "top5-1000-month"
            path, state, cursor = self._progress(
                progress_directory,
                now,
                initial_start=self.scoped_details_start,
                rolling_window=True,
            )
        else:
            path, state, cursor = self._progress(directory, now)
        funding = kind == "funding"
        coin = market == "coin_m_futures"
        if coin and funding and self.coin_m_contracts[symbol][1] != "PERPETUAL":
            return {
                "status": "NOT_APPLICABLE",
                "reason": "DELIVERY_CONTRACT_HAS_NO_FUNDING",
            }
        end = now.replace(second=0, microsecond=0)
        if cursor >= end:
            return {"status": "CURRENT", "next_at": cursor.isoformat()}
        # Recover older OI from immutable daily metrics before requesting the
        # bounded REST tail. Missing archives retain their cursor for retry.
        if not funding and cursor < now - timedelta(days=29):
            return self._historical_metrics(
                symbol, directory, path, state, cursor, market=market
            )
        endpoint = (
            _prefix(market) + "fundingRate"
            if funding
            else "/futures/data/openInterestHist"
        )
        params: dict[str, str | int] = {
            "symbol": symbol,
            "startTime": int(cursor.timestamp() * 1000),
            "endTime": int(end.timestamp() * 1000) - 1,
            "limit": 500,
        }
        if not funding:
            params["period"] = "5m"
            if coin:
                params.pop("symbol")
                params["pair"], params["contractType"] = self.coin_m_contracts[symbol]
        transport = self.coin_m if coin else self.futures
        if transport is None:
            raise ValueError("COIN-M transport is unavailable")
        raw = transport.get_json(endpoint, params)
        if not isinstance(raw, list):
            raise ValueError("futures detail response must be an array")
        if len(raw) > 500:
            raise ValueError("futures detail response exceeds its page limit")
        timestamps: list[int] = []
        for item in raw:
            identity = (
                self.coin_m_contracts[symbol][0] if coin and not funding else symbol
            )
            if (
                not isinstance(item, dict)
                or item.get("pair" if coin and not funding else "symbol") != identity
            ):
                raise ValueError("futures detail symbol is invalid")
            if (
                coin
                and not funding
                and item.get("contractType") != self.coin_m_contracts[symbol][1]
            ):
                raise ValueError("COIN-M open-interest contract type is invalid")
            stamp = int(str(item.get("fundingTime" if funding else "timestamp")))
            if not int(cursor.timestamp() * 1000) <= stamp < int(
                end.timestamp() * 1000
            ) or (timestamps and stamp <= timestamps[-1]):
                raise ValueError("futures detail pagination is invalid")
            for field_name in (
                ("fundingRate",)
                if funding
                else ("sumOpenInterest", "sumOpenInterestValue")
            ):
                value = Decimal(str(item.get(field_name)))
                if not value.is_finite() or (not funding and value < 0):
                    raise ValueError("futures detail value is invalid")
            timestamps.append(stamp)
        if not raw and not funding:
            return {"status": "UNAVAILABLE", "next_at": cursor.isoformat()}
        next_at = (
            datetime.fromtimestamp((timestamps[-1] + 1) / 1000, tz=UTC)
            if len(raw) == 500
            else end
        )
        if not funding:
            next_at = min(
                end, datetime.fromtimestamp((timestamps[-1] + 300000) / 1000, tz=UTC)
            )
        _save(
            directory / f"{int(cursor.timestamp() * 1000)}.json",
            {
                "source": endpoint,
                "start_at": cursor.isoformat(),
                "end_at": next_at.isoformat(),
                "rows": raw,
                **_SAFE_STATE,
            },
        )
        state["next_at"] = next_at.isoformat()
        if self.scoped_selection is not None:
            state["verified_source_next_at"] = next_at.isoformat()
        _save(path, state)
        return {
            "status": "CURRENT" if next_at >= end else "BACKFILLING",
            "next_at": next_at.isoformat(),
        }

    def _historical_metrics(
        self,
        symbol: str,
        directory: Path,
        progress_path: Path,
        state: dict[str, object],
        cursor: datetime,
        *,
        market: str = "usd_m_futures",
    ) -> dict[str, object]:
        target = cursor.date().isoformat()
        segment = "cm" if market == "coin_m_futures" else "um"
        key = (
            f"data/futures/{segment}/daily/metrics/{symbol}/"
            f"{symbol}-metrics-{target}.zip"
        )
        try:
            evidence, zipped = self.history.source_cache.verified(
                key, kind="open_interest_and_positioning"
            )
        except MarketHistorySourceUnavailableError:
            return {
                "status": "UNAVAILABLE",
                "next_at": cursor.isoformat(),
                "reason": "METRICS_ARCHIVE_NOT_PUBLISHED",
            }
        rows = _csv_rows(key, zipped)
        with self._metrics_lock:
            self.archive_downloaded_bytes += evidence.downloaded_bytes
            self.archive_request_count += evidence.network_request_count
        if not rows or len(rows) > 289:
            raise ValueError("metrics archive has invalid row count")
        header, *values = rows
        required = {
            "create_time",
            "symbol",
            "sum_open_interest",
            "sum_open_interest_value",
        }
        if not required <= set(header):
            raise ValueError("metrics archive schema is incomplete")
        records: list[dict[str, str]] = []
        previous: datetime | None = None
        for values_row in values:
            if len(values_row) != len(header):
                raise ValueError("metrics archive row is incomplete")
            item = dict(zip(header, values_row, strict=True))
            timestamp = datetime.fromisoformat(item["create_time"]).replace(tzinfo=UTC)
            if item["symbol"] != symbol or timestamp.date() != cursor.date():
                raise ValueError("metrics archive identity is invalid")
            if previous is not None and timestamp - previous != timedelta(minutes=5):
                raise ValueError("metrics archive contains a gap")
            previous = timestamp
            for name in ("sum_open_interest", "sum_open_interest_value"):
                number = Decimal(item[name])
                if not number.is_finite() or number < 0:
                    raise ValueError("metrics archive value is invalid")
            if timestamp >= cursor:
                records.append(item)
        if not records:
            return {"status": "UNAVAILABLE", "next_at": cursor.isoformat()}
        last = datetime.fromisoformat(records[-1]["create_time"]).replace(tzinfo=UTC)
        next_at = last + timedelta(minutes=5)
        _save(
            directory / f"{target}.json",
            {
                "source_key": key,
                "source_sha256": evidence.sha256,
                "rows": records,
                **_SAFE_STATE,
            },
        )
        state["next_at"] = next_at.isoformat()
        if self.scoped_selection is not None:
            state["verified_source_next_at"] = next_at.isoformat()
        _save(progress_path, state)
        return {"status": "BACKFILLING", "next_at": next_at.isoformat()}


def _prefix(market: str) -> str:
    return {
        "spot": "/api/v3/",
        "usd_m_futures": "/fapi/v1/",
        "coin_m_futures": "/dapi/v1/",
    }[market]
