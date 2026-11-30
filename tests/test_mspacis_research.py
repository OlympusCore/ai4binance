"""Deterministic, wallet-free tests for the MSPACIS research replay."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from ai4binance.data.timeframes import timeframe_duration
from ai4binance.domain.market_data import OHLCVCandle
from ai4binance.research.mspacis import MSPACIS_RESEARCH_LANES, replay_mspacis_v14

_START = datetime(2026, 1, 1, tzinfo=UTC)
_BAR = timedelta(minutes=15)
_WAVE = (
    102,
    104,
    106,
    108,
    110,
    107,
    104,
    101,
    97,
    95,
    100,
    105,
    110,
    116,
    120,
    116,
    112,
    108,
    104,
    103,
    104,
    105,
    106,
    110,
    114,
    115,
)
_DOUBLE = (
    110,
    120,
    130,
    140,
    145,
    140,
    130,
    120,
    110,
    100,
    102,
    105,
    110,
    115,
    120,
    117,
    114,
    110,
    105,
    101,
    100,
    101,
    103,
    108,
    112,
    116,
    120,
    124,
    126,
)
_CORRIDOR = (
    105,
    110,
    115,
    120,
    116,
    113,
    105,
    100,
    104,
    108,
    113,
    120,
    118,
    115,
    112,
    108,
    100,
    101,
    105,
    109,
    111,
    108,
    105,
    103,
    102,
    104,
    108,
    112,
)


def _candles(
    moves: tuple[int, ...], interval: timedelta = _BAR
) -> tuple[OHLCVCandle, ...]:
    result: list[OHLCVCandle] = []
    previous = 100
    for index, close in enumerate((100,) * 20 + moves):
        result.append(
            OHLCVCandle(
                _START + index * interval,
                Decimal(previous),
                Decimal(max(previous, close) + 1),
                Decimal(min(previous, close) - 1),
                Decimal(close),
                Decimal(1),
            )
        )
        previous = close
    return tuple(result)


@pytest.mark.parametrize(
    ("moves", "setup", "hour", "minute", "levels"),
    [
        (_WAVE, "wave_pullback", 11, 0, (110, 103, 111, 124, 172)),
        (_DOUBLE, "double_reversal", 12, 0, (124, 115, 125, 142, 156)),
        (_CORRIDOR, "corridor_retest", 9, 45, (105, 97, 106, 120, 125)),
    ],
)
def test_mspacis_fixes_all_levels_at_the_confirmed_entry(
    moves: tuple[int, ...],
    setup: str,
    hour: int,
    minute: int,
    levels: tuple[int, ...],
) -> None:
    candles = _candles(moves)
    a_close = _START.replace(hour=hour, minute=minute)
    past = replay_mspacis_v14(
        candles,
        timeframe="15m",
        price_tick=Decimal(1),
        as_of=a_close - timedelta(seconds=1),
    )
    at_a = replay_mspacis_v14(
        candles, timeframe="15m", price_tick=Decimal(1), as_of=a_close
    )
    complete = replay_mspacis_v14(
        candles,
        timeframe="15m",
        price_tick=Decimal(1),
        as_of=candles[-1].timestamp + _BAR,
    )
    assert past == ()
    assert len(at_a) == 1
    assert complete == at_a
    (forecast,) = complete
    assert (forecast.closed_at, forecast.setup, forecast.direction) == (
        a_close,
        setup,
        1,
    )
    assert (
        forecast.entry,
        forecast.initial_stop,
        forecast.tp1,
        forecast.tp2,
        forecast.tp3,
    ) == tuple(Decimal(level) for level in levels)
    assert forecast.promotion_status == "RESEARCH_ONLY"
    assert forecast.live_eligibility_status == "LIVE_ORDER_BLOCKED"
    assert not forecast.execution_allowed


def test_short_research_forecast_is_not_a_spot_execution_request() -> None:
    candles = tuple(
        replace(
            bar,
            open=200 - bar.open,
            high=200 - bar.low,
            low=200 - bar.high,
            close=200 - bar.close,
        )
        for bar in _candles(_WAVE)
    )
    (forecast,) = replay_mspacis_v14(
        candles,
        timeframe="15m",
        price_tick=Decimal(1),
        as_of=candles[-1].timestamp + _BAR,
    )
    assert forecast.direction == -1
    assert (
        forecast.entry,
        forecast.initial_stop,
        forecast.tp1,
        forecast.tp2,
        forecast.tp3,
    ) == tuple(map(Decimal, (90, 97, 89, 76, 28)))
    assert not forecast.execution_allowed


def test_mspacis_replay_rejects_bad_candle_sequences_and_ticks() -> None:
    candles = _candles(_WAVE)
    as_of = candles[-1].timestamp + _BAR
    with pytest.raises(ValueError, match="contiguous"):
        replay_mspacis_v14(
            candles[:10] + candles[11:],
            timeframe="15m",
            price_tick=Decimal(1),
            as_of=as_of,
        )
    with pytest.raises(ValueError, match="contiguous"):
        replay_mspacis_v14(
            candles[:10] + candles[9:],
            timeframe="15m",
            price_tick=Decimal(1),
            as_of=as_of,
        )
    with pytest.raises(ValueError, match="tick-aligned"):
        replay_mspacis_v14(candles, timeframe="15m", price_tick=Decimal(3), as_of=as_of)
    with pytest.raises(ValueError, match="timezone-aware"):
        replay_mspacis_v14(
            candles,
            timeframe="15m",
            price_tick=Decimal(1),
            as_of=as_of.replace(tzinfo=None),
        )
    with pytest.raises(ValueError, match="UTC-aligned"):
        replay_mspacis_v14(
            candles[1:], timeframe="4h", price_tick=Decimal(1), as_of=as_of
        )
    with pytest.raises(ValueError, match="outside its research scope"):
        replay_mspacis_v14(candles, timeframe="5m", price_tick=Decimal(1), as_of=as_of)


@pytest.mark.parametrize("timeframe", ["15m", "1h", "4h", "1d"])
def test_mspacis_uses_each_native_close(timeframe: str) -> None:
    interval = timeframe_duration(timeframe)
    candles = _candles(_WAVE, interval)
    a_close = _START + interval * 44
    assert (
        replay_mspacis_v14(
            candles,
            timeframe=timeframe,
            price_tick=Decimal(1),
            as_of=a_close - timedelta(seconds=1),
        )
        == ()
    )
    (forecast,) = replay_mspacis_v14(
        candles, timeframe=timeframe, price_tick=Decimal(1), as_of=a_close
    )
    assert forecast.closed_at == a_close
    assert forecast.tp2 == Decimal(124)


def test_mspacis_research_lanes_are_bounded_to_requested_pairs() -> None:
    assert MSPACIS_RESEARCH_LANES == (
        ("SPOT", "HOTUSDT", "15m"),
        ("SPOT", "HOTUSDT", "1h"),
        ("SPOT", "HOTUSDT", "4h"),
        ("SPOT", "HOTUSDT", "1d"),
        ("USD_M_FUTURES", "BTCUSDT", "15m"),
        ("USD_M_FUTURES", "BTCUSDT", "1h"),
        ("USD_M_FUTURES", "BTCUSDT", "4h"),
    )
