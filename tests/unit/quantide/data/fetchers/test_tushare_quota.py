"""Pacing and rate-limit recovery shared by Tushare's per-date endpoints."""

from __future__ import annotations

import pytest

from quantide.data.fetchers.tushare_quota import (
    COOLDOWN_SECONDS,
    DEFAULT_REQUESTS_PER_MINUTE,
    MIN_REQUESTS_PER_MINUTE,
    RequestPacer,
    call_with_rate_limit_retry,
    is_rate_limited,
)


class _FakeClock:
    """Deterministic monotonic clock that advances on sleep."""

    def __init__(self) -> None:
        self.now = 1_000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _pacer(**kwargs: float) -> tuple[RequestPacer, _FakeClock]:
    clock = _FakeClock()
    return RequestPacer(clock=clock, sleep=clock.sleep, **kwargs), clock


def test_pacer_keeps_requests_below_the_per_minute_ceiling() -> None:
    pacer, clock = _pacer()

    pacer.wait()
    assert clock.sleeps == []

    pacer.wait()
    assert clock.sleeps == [pytest.approx(60.0 / DEFAULT_REQUESTS_PER_MINUTE)]

    pacer.wait()
    assert len(clock.sleeps) == 2
    assert sum(clock.sleeps) == pytest.approx(2 * 60.0 / DEFAULT_REQUESTS_PER_MINUTE)


def test_pacer_halves_rate_and_blocks_one_minute_after_rejection() -> None:
    pacer, clock = _pacer()
    pacer.wait()

    rate = pacer.slow_down()

    assert rate == pytest.approx(DEFAULT_REQUESTS_PER_MINUTE / 2)
    assert pacer.penalties == 1
    pacer.wait()
    assert clock.sleeps[-1] == pytest.approx(COOLDOWN_SECONDS)


def test_pacer_never_drops_below_the_floor() -> None:
    pacer, _clock = _pacer()

    for _ in range(10):
        pacer.slow_down()

    assert pacer.requests_per_minute == pytest.approx(MIN_REQUESTS_PER_MINUTE)
    assert pacer.penalties == 10


def test_slow_down_never_raises_a_below_floor_custom_rate() -> None:
    pacer, _clock = _pacer(requests_per_minute=10.0)

    pacer.slow_down()

    assert pacer.requests_per_minute == pytest.approx(10.0)


def test_wait_rechecks_a_cooldown_extended_while_sleeping() -> None:
    pacer, clock = _pacer()
    pacer.wait()
    pacer.sleep = _extend_cooldown_once(pacer, clock)

    pacer.wait()

    assert len(clock.sleeps) == 2
    assert clock.sleeps[-1] == pytest.approx(COOLDOWN_SECONDS)


def _extend_cooldown_once(pacer: RequestPacer, clock: _FakeClock):
    triggered: list[int] = []

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if not triggered:
            triggered.append(1)
            pacer.slow_down()

    return sleep


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("抱歉，您访问接口(daily_basic)频率超限(200次/分钟)", True),
        ("每分钟访问频次受限", True),
        ("429 Too Many Requests", True),
        ("抱歉，您没有访问该接口的权限", False),
        ("抱歉，您的积分不足", False),
        ("Connection timed out", False),
    ],
)
def test_is_rate_limited_only_matches_rate_errors(message: str, expected: bool) -> None:
    assert is_rate_limited(message) is expected


def test_retry_waits_out_the_window_and_returns_the_result() -> None:
    pacer, clock = _pacer()
    calls: list[int] = []

    def flaky() -> str:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("抱歉，您访问接口(daily_basic)频率超限(200次/分钟)")
        return "ok"

    assert call_with_rate_limit_retry(flaky, pacer=pacer, label="daily_basic") == "ok"
    assert len(calls) == 2
    assert pacer.penalties == 1
    assert clock.sleeps[-1] == pytest.approx(COOLDOWN_SECONDS)


def test_retry_exhaustion_surfaces_the_last_rejection() -> None:
    pacer, _clock = _pacer()
    calls: list[int] = []

    def always_limited() -> str:
        calls.append(1)
        raise RuntimeError("抱歉，您访问接口(daily_basic)频率超限(200次/分钟)")

    with pytest.raises(RuntimeError, match="频率超限"):
        call_with_rate_limit_retry(always_limited, pacer=pacer, label="daily_basic")

    assert len(calls) == 2
    # Both rejections update the shared quota state, including the last one.
    assert pacer.penalties == 2
    assert pacer.requests_per_minute == pytest.approx(DEFAULT_REQUESTS_PER_MINUTE / 4)


def test_non_rate_limit_errors_propagate_without_waiting() -> None:
    pacer, clock = _pacer()
    calls: list[int] = []

    def denied() -> str:
        calls.append(1)
        raise RuntimeError("抱歉，您没有访问该接口的权限")

    with pytest.raises(RuntimeError, match="权限"):
        call_with_rate_limit_retry(denied, pacer=pacer, label="daily_basic")

    assert len(calls) == 1
    assert pacer.penalties == 0
    assert clock.sleeps == []
