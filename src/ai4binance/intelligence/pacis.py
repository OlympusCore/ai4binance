"""Point-in-time failed-breakout observations for the BTCUSDT Futures pilot."""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from itertools import pairwise

from ai4binance.agents import build_default_registry
from ai4binance.agents.technical import SupportResistanceAgent
from ai4binance.data.timeframes import timeframe_duration
from ai4binance.domain.market_data import MarketDataProvenance
from ai4binance.intelligence.contracts import (
    ConfirmedSwing,
    StructuralLevelEvidence,
    SwingKind,
)
from ai4binance.intelligence.levels import StructuralLevelMapEngine, structural_level_id
from ai4binance.intelligence.patterns import (
    ElliottImpulseEvidence,
    ElliottWaveHypothesisEngine,
)
from ai4binance.intelligence.plan import TradePlanEngine
from ai4binance.intelligence.structure import MarketStructureEngine
from ai4binance.opportunity_intelligence import CandlestickPattern, analyze_candlestick
from ai4binance.schemas import DataQuality, MarketSnapshot, OHLCVCandle

SYMBOL = "BTCUSDT"
MARKET = "USD_M_FUTURES"
TIMEFRAMES = ("15m", "1h", "4h")
INTERVAL = timeframe_duration("15m")
HORIZON_BARS = 16
WINDOW_BARS = 50
ELLIOTT_WINDOW_BARS = 128
RULE_VERSION = "pacis-failed-breakout-v1"


@dataclass(frozen=True, slots=True)
class ForecastTarget:
    zone: StructuralLevelEvidence
    price: Decimal


@dataclass(frozen=True, slots=True)
class FailedBreakoutForecast:
    """Research geometry frozen before any post-A candle is read."""

    event_id: str
    snapshot_id: str
    decision_at: datetime
    direction: str
    entry: Decimal
    trigger_zone: StructuralLevelEvidence
    trigger_pivot_at: datetime
    trigger_confirmed_at: datetime
    targets: tuple[ForecastTarget, ...]
    invalidation: Decimal
    last_closed_at: tuple[tuple[str, datetime], ...]
    candle_patterns: tuple[str, ...]
    shared_candle_evidence_ref: str
    aligned_candle_confirmation: bool
    provenance: MarketDataProvenance
    elliott_impulse: ElliottImpulseEvidence | None = None
    symbol: str = SYMBOL
    market: str = MARKET
    timeframe: str = "15m"
    setup: str = "failed_breakout_reversal"
    horizon_bars: int = HORIZON_BARS
    rule_version: str = RULE_VERSION
    probability_status: str = "NOT_VERIFIED"

    @property
    def expiry(self) -> datetime:
        return self.decision_at + INTERVAL * self.horizon_bars


@dataclass(slots=True)
class FailedBreakoutReplay:
    """Replay closed bars and emit the first reclaim in each contact episode."""

    candles: Mapping[str, tuple[OHLCVCandle, ...]]
    provenance: MarketDataProvenance
    counts: Counter[str] = field(default_factory=Counter, init=False)

    def _prefixes(
        self,
    ) -> Iterator[tuple[int, datetime, dict[str, tuple[OHLCVCandle, ...]]]]:
        close_times = {
            tf: tuple(c.timestamp + timeframe_duration(tf) for c in self.candles[tf])
            for tf in TIMEFRAMES
        }
        for tf, stamps in close_times.items():
            if any(b <= a for a, b in pairwise(stamps)):
                raise ValueError(f"PACIS candle timestamps are out of order for {tf}")
        for decision_end, decision_at in enumerate(close_times["15m"], start=1):
            ends = {
                tf: bisect_right(stamps, decision_at)
                for tf, stamps in close_times.items()
            }
            windows = {
                tf: self.candles[tf][max(0, end - WINDOW_BARS) : end]
                for tf, end in ends.items()
            }
            if all(_valid_window(tf, windows[tf], decision_at) for tf in TIMEFRAMES):
                yield decision_end, decision_at, windows
            else:
                self.counts["INSUFFICIENT_OR_GAPPED_HISTORY"] += 1

    def forecasts(self) -> tuple[FailedBreakoutForecast, ...]:
        self.counts.clear()
        support = SupportResistanceAgent(
            build_default_registry().get("support_resistance")
        )
        active: dict[str, StructuralLevelEvidence] = {}
        forecasts: list[FailedBreakoutForecast] = []
        for decision_end, decision_at, windows in self._prefixes():
            rows = windows["15m"]
            previous, trigger = rows[-2:]
            active = {
                key: zone
                for key, zone in active.items()
                if not _separated(trigger, zone)
            }
            if trigger.open <= 0 or trigger.timestamp != previous.timestamp + INTERVAL:
                self.counts["INVALID_TRIGGER_CANDLE"] += 1
                continue
            prior = _snapshot({"15m": rows[:-1]}, trigger.timestamp, self.provenance)
            zones, anchors = _structure(prior, support)
            triggered = [
                zone
                for zone in zones
                if zone.source_timeframe == "15m"
                and zone.level_id in anchors
                and zone.level_id not in active
                and zone.freshness in {"FRESH", "AGING"}
                and not zone.role_flip
                and _failed_breakout(trigger, zone)
            ]
            active.update((zone.level_id, zone) for zone in triggered)
            if not triggered:
                continue
            if len({zone.level_type for zone in triggered}) != 1:
                self.counts["CONFLICTING_DIRECTIONS"] += 1
                continue
            chosen = min(
                triggered,
                key=lambda zone: (
                    abs(trigger.close - _inner_edge(zone)),
                    zone.level_id,
                ),
            )
            snapshot = _snapshot(windows, decision_at, self.provenance)
            forecast = self._forecast(
                snapshot, support, chosen, anchors[chosen.level_id], rows, decision_end
            )
            if forecast is not None:
                forecasts.append(forecast)
        return tuple(forecasts)

    def _forecast(
        self,
        snapshot: MarketSnapshot,
        support: SupportResistanceAgent,
        chosen: StructuralLevelEvidence,
        anchor: ConfirmedSwing,
        rows: tuple[OHLCVCandle, ...],
        decision_end: int,
    ) -> FailedBreakoutForecast | None:
        trigger = rows[-1]
        long = chosen.level_type == "SUPPORT"
        direction = "LONG" if long else "SHORT"
        self.counts[f"{direction}_EVENTS"] += 1
        zones, _ = _structure(snapshot, support)
        by_id = {zone.level_id: zone for zone in zones}
        targets = tuple(
            ForecastTarget(by_id[row.source], row.price)
            for row in TradePlanEngine.target_candidates(zones, trigger.close, long)
            if row.selected
        )
        if not targets:
            self.counts["NO_STRUCTURAL_TARGET"] += 1
            return None
        patterns = analyze_candlestick(rows).patterns
        aligned = (
            CandlestickPattern.BULLISH_ENGULFING
            if long
            else CandlestickPattern.BEARISH_ENGULFING
        )
        event_identity = (
            f"{RULE_VERSION}|{chosen.level_id}|{snapshot.created_at.isoformat()}"
        )
        impulse_rows = self.candles["15m"][
            max(0, decision_end - ELLIOTT_WINDOW_BARS) : decision_end
        ]
        impulse = ElliottWaveHypothesisEngine().observe_impulse(
            "15m", impulse_rows, as_of=snapshot.created_at
        )
        return FailedBreakoutForecast(
            event_id="forecast:" + sha256(event_identity.encode()).hexdigest()[:24],
            snapshot_id=snapshot.snapshot_id,
            decision_at=snapshot.created_at,
            direction=direction,
            entry=trigger.close,
            trigger_zone=chosen,
            trigger_pivot_at=anchor.occurred_at,
            trigger_confirmed_at=anchor.available_at,
            targets=targets,
            invalidation=trigger.low if long else trigger.high,
            last_closed_at=tuple(
                (
                    tf,
                    snapshot.ohlcv_by_timeframe[tf][-1].timestamp
                    + timeframe_duration(tf),
                )
                for tf in TIMEFRAMES
            ),
            candle_patterns=tuple(pattern.value for pattern in patterns),
            shared_candle_evidence_ref=f"ohlcv:{SYMBOL}:15m:{trigger.timestamp.isoformat()}",
            aligned_candle_confirmation=aligned in patterns,
            provenance=self.provenance,
            elliott_impulse=impulse,
        )


def _valid_window(tf: str, rows: tuple[OHLCVCandle, ...], as_of: datetime) -> bool:
    duration = timeframe_duration(tf)
    return (
        len(rows) == WINDOW_BARS
        and timedelta(0) <= as_of - (rows[-1].timestamp + duration) < duration
        and all(b.timestamp - a.timestamp == duration for a, b in pairwise(rows))
    )


def _snapshot(
    windows: dict[str, tuple[OHLCVCandle, ...]],
    as_of: datetime,
    provenance: MarketDataProvenance,
) -> MarketSnapshot:
    digest = sha256(repr((as_of, windows)).encode()).hexdigest()[:24]
    return MarketSnapshot(
        snapshot_id=f"{RULE_VERSION}:{digest}",
        created_at=as_of,
        exchange="BINANCE",
        market_type=MARKET,
        symbol=SYMBOL,
        timeframes=tuple(windows),
        ohlcv_by_timeframe=windows,
        latest_price=windows["15m"][-1].close,
        bid=None,
        ask=None,
        spread=None,
        data_quality=DataQuality.DATA_VALID,
        provenance_class=provenance,
    )


def _structure(
    snapshot: MarketSnapshot,
    support: SupportResistanceAgent,
) -> tuple[tuple[StructuralLevelEvidence, ...], dict[str, ConfirmedSwing]]:
    structure = MarketStructureEngine()
    evidence = tuple(
        structure.analyze(
            tf, tuple(snapshot.ohlcv_by_timeframe[tf]), as_of=snapshot.created_at
        )
        for tf in snapshot.timeframes
    )
    zones = StructuralLevelMapEngine().build(
        snapshot, evidence, support.analyze(snapshot, {})
    )
    anchors = {
        structural_level_id(
            snapshot,
            result.timeframe,
            "support" if swing.kind is SwingKind.LOW else "resistance",
            swing.occurred_at.isoformat(),
            swing.price,
        ): swing
        for result in evidence
        for swing in result.swings
    }
    return zones, anchors


def _inner_edge(zone: StructuralLevelEvidence) -> Decimal:
    return zone.price_high if zone.level_type == "SUPPORT" else zone.price_low


def _separated(candle: OHLCVCandle, zone: StructuralLevelEvidence) -> bool:
    return (
        candle.low > zone.price_high
        if zone.level_type == "SUPPORT"
        else candle.high < zone.price_low
    )


def _failed_breakout(candle: OHLCVCandle, zone: StructuralLevelEvidence) -> bool:
    if zone.level_type == "SUPPORT":
        return candle.low < zone.price_low and candle.close > zone.price_high
    return candle.high > zone.price_high and candle.close < zone.price_low
