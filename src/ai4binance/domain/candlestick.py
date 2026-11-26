"""Immutable candlestick feature values shared by analysis and persistence."""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

ZERO = Decimal("0")
ONE = Decimal("1")
CANDLESTICK_GEOMETRY_VERSION = "candlestick-geometry:v1"


class CandleDirection(StrEnum):
    BULLISH = "BULLISH"
    BEARISH = "BEARISH"
    NEUTRAL = "NEUTRAL"


class CandlestickPattern(StrEnum):
    REJECTION = "REJECTION"
    STRONG_CONTINUATION = "STRONG_CONTINUATION"
    INSIDE_BAR = "INSIDE_BAR"
    OUTSIDE_BAR = "OUTSIDE_BAR"
    BULLISH_ENGULFING = "BULLISH_ENGULFING"
    BEARISH_ENGULFING = "BEARISH_ENGULFING"
    INDECISION = "INDECISION"
    RANGE_EXPANSION = "RANGE_EXPANSION"
    RANGE_CONTRACTION = "RANGE_CONTRACTION"
    EXTENDED = "EXTENDED"


@dataclass(frozen=True, slots=True)
class CandleGeometry:
    body_size: Decimal
    candle_range: Decimal
    body_to_range_ratio: Decimal
    upper_wick: Decimal
    lower_wick: Decimal
    upper_wick_ratio: Decimal
    lower_wick_ratio: Decimal
    close_location: Decimal
    range_vs_atr: Decimal | None
    range_vs_recent_range: Decimal | None
    relative_volume: Decimal | None
    direction: CandleDirection

    def __post_init__(self) -> None:
        magnitudes = (
            self.body_size,
            self.candle_range,
            self.upper_wick,
            self.lower_wick,
        )
        ratios = (
            self.body_to_range_ratio,
            self.upper_wick_ratio,
            self.lower_wick_ratio,
            self.close_location,
        )
        if any(value < ZERO for value in magnitudes):
            raise ValueError("candle geometry cannot be negative")
        if any(not ZERO <= value <= ONE for value in ratios):
            raise ValueError("candle geometry ratios must be bounded")
        for value in (
            self.range_vs_atr,
            self.range_vs_recent_range,
            self.relative_volume,
        ):
            if value is not None and (not value.is_finite() or value < ZERO):
                raise ValueError("candle relative geometry must be finite")

    def to_payload(self) -> dict[str, object]:
        return {
            "body_size": str(self.body_size),
            "candle_range": str(self.candle_range),
            "body_to_range_ratio": str(self.body_to_range_ratio),
            "upper_wick": str(self.upper_wick),
            "lower_wick": str(self.lower_wick),
            "upper_wick_ratio": str(self.upper_wick_ratio),
            "lower_wick_ratio": str(self.lower_wick_ratio),
            "close_location": str(self.close_location),
            "range_vs_atr": _optional_decimal(self.range_vs_atr),
            "range_vs_recent_range": _optional_decimal(self.range_vs_recent_range),
            "relative_volume": _optional_decimal(self.relative_volume),
            "direction": self.direction.value,
        }


@dataclass(frozen=True, slots=True)
class CandlestickEvidence:
    geometry: CandleGeometry
    patterns: tuple[CandlestickPattern, ...]
    reason_codes: tuple[str, ...]
    rule_version: str = CANDLESTICK_GEOMETRY_VERSION

    def __post_init__(self) -> None:
        if len(set(self.patterns)) != len(self.patterns):
            raise ValueError("candlestick patterns must be unique")
        if len(set(self.reason_codes)) != len(self.reason_codes) or any(
            not reason.strip() for reason in self.reason_codes
        ):
            raise ValueError("candlestick reason codes must be unique and nonblank")


def _optional_decimal(value: Decimal | None) -> str | None:
    return None if value is None else str(value)
