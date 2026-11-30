"""Closed-candle research replay of the MSPACIS v14 forecasts."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import ClassVar

from ai4binance.data.timeframes import timeframe_duration
from ai4binance.domain.market_data import OHLCVCandle

MSPACIS_V14_SOURCE_SHA256 = (
    "e95799dafbc71c8f647b89abad5f192c85315571e072bc68e3c6073b7dd32b39"
)
MSPACIS_RESEARCH_LANES = (
    ("SPOT", "HOTUSDT", "15m"),
    ("SPOT", "HOTUSDT", "1h"),
    ("SPOT", "HOTUSDT", "4h"),
    ("SPOT", "HOTUSDT", "1d"),
    ("USD_M_FUTURES", "BTCUSDT", "15m"),
    ("USD_M_FUTURES", "BTCUSDT", "1h"),
    ("USD_M_FUTURES", "BTCUSDT", "4h"),
)
_SUPPORTED_TIMEFRAMES = frozenset(
    timeframe for _, _, timeframe in MSPACIS_RESEARCH_LANES
)
_UTC_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_PIVOT_SIDE = 3
_MAX_PIVOT_AGE = 18
_ATR_PERIOD = 14
_COST_RATE = Decimal("0.0007")
_EPSILON = Decimal("0.00000001")


@dataclass(frozen=True, slots=True)
class MspacisForecast:
    """Prices fixed at A close for research comparison with TradingView."""

    closed_at: datetime
    direction: int
    setup: str
    entry: Decimal
    initial_stop: Decimal
    tp1: Decimal
    tp2: Decimal
    tp3: Decimal | None
    source_sha256: ClassVar[str] = MSPACIS_V14_SOURCE_SHA256
    promotion_status: ClassVar[str] = "RESEARCH_ONLY"
    live_eligibility_status: ClassVar[str] = "LIVE_ORDER_BLOCKED"
    execution_allowed: ClassVar[bool] = False


@dataclass(slots=True)
class _Swing:
    kind: int = 0
    prices: list[Decimal] = field(default_factory=list)
    confirmed_index: int = -1
    running_high: Decimal = Decimal(0)
    running_low: Decimal = Decimal(0)
    prior_high_close: Decimal = Decimal(0)
    prior_low_close: Decimal = Decimal(0)

    def update(
        self,
        index: int,
        bar: OHLCVCandle,
        recent: Sequence[OHLCVCandle],
        high_pivot: Decimal | None,
        low_pivot: Decimal | None,
    ) -> None:
        pivot = high_pivot if high_pivot is not None else low_pivot
        if pivot is not None and (high_pivot is None or low_pivot is None):
            kind = 1 if high_pivot is not None else -1
            if kind != self.kind or kind * (pivot - self.prices[0]) > 0:
                if kind != self.kind:
                    self.prices.insert(0, pivot)
                    del self.prices[4:]
                else:
                    self.prices[0] = pivot
                self.kind = kind
                self.confirmed_index = index
                self.running_high = max(item.high for item in recent)
                self.running_low = min(item.low for item in recent)
                self.prior_high_close = max(item.close for item in recent[:-1])
                self.prior_low_close = min(item.close for item in recent[:-1])
        if self.prices:
            self.running_high = max(self.running_high, bar.high)
            self.running_low = min(self.running_low, bar.low)


@dataclass(slots=True)
class _Band:
    price: int
    radius: int
    last_pivot: int
    last_event: int
    touches: int = 1
    departed: bool = False
    confirmed_index: int | None = None

    @property
    def lower(self) -> int:
        return self.price - self.radius

    @property
    def upper(self) -> int:
        return self.price + self.radius


@dataclass(slots=True)
class _Corridor:
    direction: int
    bands: list[_Band] = field(default_factory=list)
    selected: _Band | None = None
    visit: int | None = None
    armed: bool = False
    used_visit: int | None = None

    def update(
        self,
        index: int,
        serial: int,
        pivot_ticks: int | None,
        radius: int | None,
        close_ticks: int,
        between_close: int,
    ) -> None:
        pivot_index = index - _PIVOT_SIDE
        survivors: list[_Band] = []
        nearest: _Band | None = None
        for band in self.bands:
            broken = (
                close_ticks < band.lower
                if self.direction == 1
                else close_ticks > band.upper
            )
            if broken or serial - band.last_event > 40:
                continue
            survivors.append(band)
            if pivot_index - 1 > band.last_pivot:
                favorable_edge = band.upper if self.direction == 1 else band.lower
                band.departed |= self.direction * (between_close - favorable_edge) > 0
            if (
                pivot_ticks is not None
                and band.lower <= pivot_ticks <= band.upper
                and (
                    nearest is None
                    or abs(pivot_ticks - band.price) < abs(pivot_ticks - nearest.price)
                )
            ):
                nearest = band
        if pivot_ticks is not None and radius is not None:
            if nearest is None:
                survivors.append(_Band(pivot_ticks, radius, pivot_index, serial))
            elif nearest.departed and pivot_index - nearest.last_pivot >= 5:
                nearest.touches += 1
                if nearest.touches == 2:
                    nearest.confirmed_index = index
                nearest.last_pivot = pivot_index
                nearest.last_event = serial
                nearest.departed = False
        selected = max(
            (band for band in survivors if band.touches >= 2),
            key=lambda band: self.direction * band.price,
            default=None,
        )
        if selected is not self.selected:
            self.visit = None
            self.armed = False
        self.bands = survivors
        self.selected = selected

    def retest(
        self, index: int, low_ticks: int, high_ticks: int, close_ticks: int
    ) -> bool:
        band = self.selected
        if band is None or band.confirmed_index is None:
            return False
        intersects = low_ticks <= band.upper and high_ticks >= band.lower
        after_confirmation = index > band.confirmed_index
        if after_confirmation and self.armed and intersects:
            self.visit = index
        edge = band.upper if self.direction == 1 else band.lower
        clear_side = self.direction * (close_ticks - edge) > 0
        self.armed = clear_side and (not intersects or not after_confirmation)
        return (
            self.visit is not None
            and self.visit != self.used_visit
            and index - self.visit <= 3
        )


@dataclass(slots=True)
class _DoubleReversal:
    direction: int
    index: int = -1
    invalidation: Decimal = Decimal(0)
    neck: Decimal = Decimal(0)
    height: Decimal = Decimal(0)
    extreme: Decimal = Decimal(0)

    def crossing(self, index: int, bar: OHLCVCandle) -> bool:
        if self.index < 0:
            return False
        direction = self.direction
        self.extreme = (
            max(self.extreme, bar.high)
            if direction == 1
            else min(self.extreme, bar.low)
        )
        wick = bar.low if direction == 1 else bar.high
        if (
            index - self.index > _MAX_PIVOT_AGE
            or direction * (wick - self.invalidation) < 0
        ):
            self.index = -1
            return False
        crossed = direction * (bar.close - self.neck) > 0
        if crossed or direction * (self.extreme - self.neck) >= self.height / 2:
            self.index = -1
        return crossed


def _confirmed_pivots(
    window: Sequence[OHLCVCandle],
) -> tuple[Decimal | None, Decimal | None]:
    if len(window) != 2 * _PIVOT_SIDE + 1:
        return None, None
    left = window[:_PIVOT_SIDE]
    pivot = window[_PIVOT_SIDE]
    right = window[_PIVOT_SIDE + 1 :]
    high = pivot.high >= max(bar.high for bar in left) and pivot.high > max(
        bar.high for bar in right
    )
    low = pivot.low <= min(bar.low for bar in left) and pivot.low < min(
        bar.low for bar in right
    )
    return pivot.high if high else None, pivot.low if low else None


def _candle_direction(bar: OHLCVCandle, previous: OHLCVCandle) -> int:
    if bar.close == bar.open:
        return 0
    direction = 1 if bar.close > bar.open else -1
    if (
        direction * (bar.close - (previous.high if direction == 1 else previous.low))
        <= 0
    ):
        return 0
    engulfing = (
        direction * (previous.close - previous.open) < 0
        and direction * (bar.open - previous.close) <= 0
        and direction * (bar.close - previous.open) >= 0
    )
    span = bar.high - bar.low
    adverse_wick = bar.high - bar.close if direction == 1 else bar.close - bar.low
    strong_close = (
        span > 0 and abs(bar.close - bar.open) * 2 >= span and adverse_wick * 4 <= span
    )
    return direction if engulfing or strong_close else 0


def _round_ticks(price: Decimal, tick: Decimal) -> int:
    return int((price / tick).to_integral_value(rounding=ROUND_HALF_UP))


def _quote(
    bar: OHLCVCandle,
    tick: Decimal,
    interval: timedelta,
    atr: Decimal,
    direction: int,
    setup: str,
    target: Decimal,
    third_objective: Decimal | None = None,
) -> MspacisForecast | None:
    entry = bar.close
    risk = max(
        1, int((Decimal("1.5") * atr / tick).to_integral_value(rounding=ROUND_CEILING))
    )
    reward = min(
        2 * risk,
        int(
            (direction * (target - entry) / tick + _EPSILON).to_integral_value(
                rounding=ROUND_FLOOR
            )
        ),
    )
    fee_break_even = entry * (1 + direction * _COST_RATE) / (1 - direction * _COST_RATE)
    be = max(
        1,
        int(
            (direction * (fee_break_even - entry) / tick - _EPSILON).to_integral_value(
                rounding=ROUND_CEILING
            )
        ),
    )
    stop = entry - direction * risk * tick
    tp2 = entry + direction * reward * tick
    if 2 * reward < 3 * risk or be >= reward or min(stop, tp2) <= 0:
        return None
    if third_objective is None:
        third_objective = entry + direction * Decimal("2.618") * risk * tick
    third_ticks = (
        direction * (third_objective - entry) / tick + _EPSILON
    ).to_integral_value(rounding=ROUND_FLOOR)
    third = entry + direction * third_ticks * tick
    return MspacisForecast(
        closed_at=bar.timestamp.astimezone(UTC) + interval,
        direction=direction,
        setup=setup,
        entry=entry,
        initial_stop=stop,
        tp1=entry + direction * be * tick,
        tp2=tp2,
        tp3=third if third > 0 and direction * (third - tp2) > 0 else None,
    )


@dataclass(slots=True)
class _Replay:
    tick: Decimal
    interval: timedelta
    swing: _Swing = field(default_factory=_Swing)
    support: _Corridor = field(default_factory=lambda: _Corridor(1))
    resistance: _Corridor = field(default_factory=lambda: _Corridor(-1))
    double_bottom: _DoubleReversal = field(default_factory=lambda: _DoubleReversal(1))
    double_top: _DoubleReversal = field(default_factory=lambda: _DoubleReversal(-1))
    pivot_serial: int = 0
    used_wave_index: int = -1

    def step(
        self,
        candles: Sequence[OHLCVCandle],
        ranges: Sequence[Decimal | None],
        index: int,
    ) -> MspacisForecast | None:
        bar = candles[index]
        lower_window = max(0, index - 2 * _PIVOT_SIDE)
        high, low = _confirmed_pivots(candles[lower_window : index + 1])
        self.swing.update(
            index, bar, candles[max(0, index - _PIVOT_SIDE) : index + 1], high, low
        )
        close_ticks = _round_ticks(bar.close, self.tick)
        self._update_corridors(candles, ranges, index, close_ticks, high, low)
        low_ticks = _round_ticks(bar.low, self.tick)
        high_ticks = _round_ticks(bar.high, self.tick)
        long_watch = self.support.retest(index, low_ticks, high_ticks, close_ticks)
        short_watch = self.resistance.retest(index, low_ticks, high_ticks, close_ticks)
        atr = ranges[index]
        if atr is None or atr <= 0:
            return None
        direction = _candle_direction(bar, candles[index - 1])
        wave = self._wave_and_double_seed(index, bar, atr, direction)
        broke_bottom = self.double_bottom.crossing(index, bar)
        broke_top = self.double_top.crossing(index, bar)
        double = self.double_bottom if direction == 1 else self.double_top
        forecast = wave
        if forecast is not None:
            self.used_wave_index = self.swing.confirmed_index
        elif (direction == 1 and broke_bottom) or (direction == -1 and broke_top):
            forecast = self._quote_double(bar, atr, double)
        if forecast is None and (
            (direction == 1 and long_watch) or (direction == -1 and short_watch)
        ):
            forecast = self._quote_retest(bar, atr, direction, close_ticks)
        if forecast is not None:
            if direction == 1 and long_watch:
                self.support.used_visit = self.support.visit
            if direction == -1 and short_watch:
                self.resistance.used_visit = self.resistance.visit
        return forecast

    def _update_corridors(
        self,
        candles: Sequence[OHLCVCandle],
        ranges: Sequence[Decimal | None],
        index: int,
        close_ticks: int,
        high: Decimal | None,
        low: Decimal | None,
    ) -> None:
        if high is not None or low is not None:
            self.pivot_serial += 1
        if index <= _PIVOT_SIDE:
            return
        pivot_atr = ranges[index - _PIVOT_SIDE]
        radius = (
            max(1, _round_ticks(pivot_atr / 4, self.tick))
            if pivot_atr is not None
            else None
        )
        between_close = _round_ticks(candles[index - _PIVOT_SIDE - 1].close, self.tick)
        for corridor, pivot in ((self.support, low), (self.resistance, high)):
            corridor.update(
                index,
                self.pivot_serial,
                _round_ticks(pivot, self.tick) if pivot is not None else None,
                radius,
                close_ticks,
                between_close,
            )

    def _wave_and_double_seed(
        self, index: int, bar: OHLCVCandle, atr: Decimal, direction: int
    ) -> MspacisForecast | None:
        swing = self.swing
        if len(swing.prices) < 4:
            return None
        p0, p1, p2, p3 = swing.prices
        side = -swing.kind
        leg, depth = side * (p1 - p2), side * (p1 - p0)
        height = min(leg, depth)
        extreme = swing.running_high if side == 1 else swing.running_low
        adverse = swing.running_low if side == 1 else swing.running_high
        if side * (adverse - p0) < 0:
            return None
        prior_close = swing.prior_high_close if side == 1 else swing.prior_low_close
        if (
            index == swing.confirmed_index
            and side * (p1 - p3) < 0
            and abs(p0 - p2) <= Decimal("0.35") * atr
            and side * (p1 - prior_close) >= 0
        ):
            double = self.double_bottom if side == 1 else self.double_top
            double.index, double.invalidation = index, p0
            double.neck, double.height, double.extreme = p1, height, extreme
        if (
            direction != side
            or self.used_wave_index == swing.confirmed_index
            or index - swing.confirmed_index > _MAX_PIVOT_AGE
            or height < atr
            or side * (p1 - p3) <= 0
            or side * (p1 - extreme) <= 0
            or not leg * Decimal("0.382") <= depth <= leg * Decimal("0.786")
        ):
            return None
        forecast = _quote(
            bar,
            self.tick,
            self.interval,
            atr,
            side,
            "wave_pullback",
            p0 + side * Decimal("1.618") * leg,
            p0 + side * Decimal("2.618") * leg,
        )
        return (
            forecast
            if forecast is not None and side * (forecast.tp2 - extreme) > 0
            else None
        )

    def _quote_double(
        self, bar: OHLCVCandle, atr: Decimal, double: _DoubleReversal
    ) -> MspacisForecast | None:
        side = double.direction
        if (
            double.height < atr
            or side * (double.extreme - double.neck) >= double.height / 2
        ):
            return None
        forecast = _quote(
            bar,
            self.tick,
            self.interval,
            atr,
            side,
            "double_reversal",
            double.neck + side * double.height,
            double.neck + side * Decimal("1.618") * double.height,
        )
        return (
            forecast
            if forecast is not None and side * (forecast.tp2 - double.extreme) > 0
            else None
        )

    def _quote_retest(
        self, bar: OHLCVCandle, atr: Decimal, side: int, close_ticks: int
    ) -> MspacisForecast | None:
        origin, opposite = (
            (self.support.selected, self.resistance.selected)
            if side == 1
            else (self.resistance.selected, self.support.selected)
        )
        if origin is None or opposite is None:
            return None
        if side * (close_ticks - (origin.upper if side == 1 else origin.lower)) <= 0:
            return None
        forecast = _quote(
            bar,
            self.tick,
            self.interval,
            atr,
            side,
            "corridor_retest",
            (opposite.lower if side == 1 else opposite.upper) * self.tick,
        )
        adverse_edge = (origin.lower if side == 1 else origin.upper) * self.tick
        return (
            forecast
            if forecast is not None
            and side * (adverse_edge - forecast.initial_stop) > 0
            else None
        )


def _validate_closed_bar(
    bar: OHLCVCandle,
    previous: OHLCVCandle | None,
    tick: Decimal,
    interval: timedelta,
) -> None:
    timestamp = bar.timestamp.astimezone(UTC)
    if previous is not None and timestamp - previous.timestamp != interval:
        raise ValueError("MSPACIS replay requires contiguous chronological candles")
    if (timestamp - _UTC_EPOCH) % interval != timedelta(0):
        raise ValueError("MSPACIS replay requires UTC-aligned candle opens")
    if any(
        price <= 0 or price % tick != 0
        for price in (bar.open, bar.high, bar.low, bar.close)
    ):
        raise ValueError("MSPACIS candle prices must be positive and tick-aligned")


def _replay_interval(timeframe: str, price_tick: Decimal, as_of: datetime) -> timedelta:
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("MSPACIS replay requires a timezone-aware cutoff")
    if not price_tick.is_finite() or price_tick <= 0:
        raise ValueError("MSPACIS replay requires a positive price tick")
    if timeframe not in _SUPPORTED_TIMEFRAMES:
        raise ValueError("MSPACIS replay timeframe is outside its research scope")
    return timeframe_duration(timeframe)


def replay_mspacis_v14(
    candles: Sequence[OHLCVCandle],
    *,
    timeframe: str,
    price_tick: Decimal,
    as_of: datetime,
) -> tuple[MspacisForecast, ...]:
    """Replay the default v14 signal rules on contiguous native interval candles.

    The first candle is the warmup origin. TradingView comparisons must use the
    same input bars and tick size. Chart drawings, the optional trend filter,
    the Futures mark-price monitor, and execution are outside this replay.
    """
    interval = _replay_interval(timeframe, price_tick, as_of)
    replay = _Replay(price_tick, interval)
    ranges: list[Decimal | None] = []
    forecasts: list[MspacisForecast] = []
    warmup: list[Decimal] = []
    atr: Decimal | None = None
    previous: OHLCVCandle | None = None
    for index, bar in enumerate(candles):
        if bar.timestamp.astimezone(UTC) + interval > as_of:
            break
        _validate_closed_bar(bar, previous, price_tick, interval)
        true_range = bar.high - bar.low
        if previous is not None:
            true_range = max(
                true_range,
                abs(bar.high - previous.close),
                abs(bar.low - previous.close),
            )
        if atr is None:
            warmup.append(true_range)
            if len(warmup) == _ATR_PERIOD:
                atr = sum(warmup, Decimal(0)) / _ATR_PERIOD
        else:
            atr = (atr * (_ATR_PERIOD - 1) + true_range) / _ATR_PERIOD
        ranges.append(atr)
        forecast = replay.step(candles, ranges, index)
        if forecast is not None:
            forecasts.append(forecast)
        if replay.swing.prices:
            replay.swing.prior_high_close = max(
                replay.swing.prior_high_close, bar.close
            )
            replay.swing.prior_low_close = min(replay.swing.prior_low_close, bar.close)
        previous = bar
    return tuple(forecasts)
