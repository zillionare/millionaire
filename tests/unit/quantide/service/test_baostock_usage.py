"""AC-6007: BaoStock usage notice is a labelled local observation, remote quota unknown."""

from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest

from quantide.config.paths import set_app_config_dir_override

NOW = datetime.datetime(2026, 1, 5, 12, 0)


def _write_budget(path: Path, payload: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_missing_file_is_reported_without_inventing_a_number(tmp_path: Path) -> None:
    from quantide.service.baostock_usage import read_local_usage, usage_lines

    usage = read_local_usage(path=tmp_path / "absent.json", now=NOW)

    assert usage.state == "no_record"
    assert usage.used_today == 0
    lines = usage_lines(usage)
    headline, detail = lines
    assert "本地观测" in headline
    assert "无法展示" in detail
    assert "BaoStock 未提供公开额度接口" in detail


def test_today_record_is_a_local_observation_with_the_number(tmp_path: Path) -> None:
    from quantide.service.baostock_usage import read_local_usage, usage_lines

    path = _write_budget(
        tmp_path / "baostock-budget.json",
        {"day": NOW.date().isoformat(), "used": 321, "year": NOW.year, "freezes": 0},
    )

    usage = read_local_usage(path=path, now=NOW)

    assert usage.state == "ok"
    assert usage.used_today == 321
    assert usage.day == NOW.date().isoformat()
    headline, detail = usage_lines(usage)
    assert "本地观测" in headline
    assert "321" in headline
    assert "无法展示" in detail
    # The number may appear only as a labelled code default, never as the
    # effective limit of this run.
    assert "代码默认 45000 次" in detail
    assert "不一定是本次生效值" in detail
    assert "本地日预算上限 45000 次" not in detail


def test_yesterday_record_is_not_presented_as_todays_usage(tmp_path: Path) -> None:
    from quantide.service.baostock_usage import read_local_usage, usage_lines

    yesterday = (NOW.date() - datetime.timedelta(days=1)).isoformat()
    path = _write_budget(
        tmp_path / "baostock-budget.json",
        {"day": yesterday, "used": 999, "year": NOW.year, "freezes": 0},
    )

    usage = read_local_usage(path=path, now=NOW)

    assert usage.state == "ok"
    assert usage.used_today == 0
    assert usage.day == yesterday
    headline, detail = usage_lines(usage)
    assert "本地观测" in headline
    assert yesterday in headline
    assert "999" not in headline
    assert "无法展示" in detail


def test_future_freeze_is_reported_as_a_local_record(tmp_path: Path) -> None:
    from quantide.service.baostock_usage import read_local_usage, usage_lines

    path = _write_budget(
        tmp_path / "baostock-budget.json",
        {
            "day": NOW.date().isoformat(),
            "used": 5,
            "blocked_until": "2026-01-05T18:05:00",
        },
    )

    usage = read_local_usage(path=path, now=NOW)

    assert usage.blocked_until == "2026-01-05T18:05:00"
    _, detail = usage_lines(usage)
    assert "冻结" in detail
    assert "2026-01-05T18:05:00" in detail


def test_past_freeze_is_not_advertised_as_active(tmp_path: Path) -> None:
    from quantide.service.baostock_usage import read_local_usage, usage_lines

    path = _write_budget(
        tmp_path / "baostock-budget.json",
        {
            "day": NOW.date().isoformat(),
            "used": 5,
            "blocked_until": "2026-01-01T00:00:00",
        },
    )

    usage = read_local_usage(path=path, now=NOW)

    assert usage.blocked_until == ""
    _, detail = usage_lines(usage)
    assert "冻结" not in detail


@pytest.mark.parametrize(
    "raw",
    [
        '{"day": "2026-01-05", "used": ',
        "[]",
        "null",
        '"text"',
        '{"day": "2026-01-05", "used": "many"}',
        '{"day": "2026-01-05", "used": -1}',
        '{"day": "2026-01-05", "used": true}',
        '{"day": "not-a-date", "used": 3}',
        '{"used": 3}',
    ],
)
def test_corrupt_or_invalid_records_are_unreadable_never_fatal(tmp_path: Path, raw: str) -> None:
    from quantide.service.baostock_usage import read_local_usage, usage_lines

    path = tmp_path / "baostock-budget.json"
    path.write_text(raw, encoding="utf-8")

    usage = read_local_usage(path=path, now=NOW)

    assert usage.state == "unreadable"
    assert usage.used_today is None
    headline, detail = usage_lines(usage)
    assert "本地观测" in headline
    assert "无法读取" in headline
    assert "无法展示" in detail
    assert raw not in headline + detail
    assert str(path) not in headline + detail


def test_oversized_record_is_unreadable_without_reading_it(tmp_path: Path) -> None:
    from quantide.service.baostock_usage import read_local_usage

    path = tmp_path / "baostock-budget.json"
    path.write_text("{" + " " * (2 * 1024 * 1024) + "}", encoding="utf-8")

    usage = read_local_usage(path=path, now=NOW)

    assert usage.state == "unreadable"


def test_unreadable_file_permissions_are_not_fatal(tmp_path: Path, monkeypatch) -> None:
    from quantide.service import baostock_usage

    target = tmp_path / "baostock-budget.json"
    target.write_text("{}", encoding="utf-8")

    def _deny(_path: Path) -> str:
        raise PermissionError("denied")

    monkeypatch.setattr(baostock_usage, "_read_text", _deny)

    usage = baostock_usage.read_local_usage(path=target, now=NOW)

    assert usage.state == "unreadable"


def test_default_path_is_the_app_config_budget_file(tmp_path: Path) -> None:
    from quantide.service.baostock_usage import budget_path, read_local_usage

    previous = set_app_config_dir_override(tmp_path)
    try:
        expected = tmp_path / "baostock-budget.json"
        assert budget_path() == expected
        _write_budget(expected, {"day": NOW.date().isoformat(), "used": 7})
        assert read_local_usage(now=NOW).used_today == 7
    finally:
        set_app_config_dir_override(previous)


def test_invalid_utf8_bytes_are_unreadable_not_fatal(tmp_path: Path) -> None:
    from quantide.service.baostock_usage import read_local_usage, usage_lines

    path = tmp_path / "baostock-budget.json"
    path.write_bytes(b'{"day": "2026-01-05", "used": 5, "x": "\xff\xfe"}')

    usage = read_local_usage(path=path, now=NOW)

    assert usage.state == "unreadable"
    headline, detail = usage_lines(usage)
    assert "无法读取" in headline
    assert "无法展示" in detail


def test_non_regular_file_is_unreadable_without_blocking(tmp_path: Path) -> None:
    import os

    if not hasattr(os, "mkfifo"):
        pytest.skip("FIFO requires POSIX")

    from quantide.service.baostock_usage import read_local_usage

    fifo = tmp_path / "baostock-budget.json"
    os.mkfifo(fifo)
    try:
        usage = read_local_usage(path=fifo, now=NOW)
    finally:
        fifo.unlink()

    assert usage.state == "unreadable"


def test_a_directory_path_is_unreadable(tmp_path: Path) -> None:
    from quantide.service.baostock_usage import read_local_usage

    directory = tmp_path / "baostock-budget.json"
    directory.mkdir()

    assert read_local_usage(path=directory, now=NOW).state == "unreadable"


def test_real_lower_limit_is_not_presented_as_the_effective_limit(tmp_path: Path) -> None:
    """A task built with a lower budget still reserves against the same file."""
    from quantide.core.market_time import market_now
    from quantide.data.fetchers.baostock_budget import BaostockBudget
    from quantide.service.baostock_usage import read_local_usage, usage_lines

    path = tmp_path / "baostock-budget.json"
    BaostockBudget(path, 1).consume()

    usage = read_local_usage(path=path, now=market_now())
    headline, detail = usage_lines(usage)

    assert usage.used_today == 1
    assert "今日已用 1 次" in headline
    # The code default must never be presented as this run's effective limit.
    assert "本地日预算上限 45000 次" not in detail
    assert "不一定是本次生效值" in detail
    assert "远端剩余预算无法展示" in detail


def test_lines_never_contain_a_filesystem_path() -> None:
    from quantide.service.baostock_usage import BaostockUsage, usage_lines

    for usage in (
        BaostockUsage(state="no_record"),
        BaostockUsage(state="unreadable"),
        BaostockUsage(
            state="ok",
            used_today=1,
            day="2026-01-05",
            blocked_until="2026-01-05T18:05:00",
        ),
    ):
        headline, detail = usage_lines(usage)
        assert "/" not in headline + detail
        assert "\\" not in headline + detail


def test_throttle_diagnostic_text_only_emits_when_freeze_is_active() -> None:
    from quantide.service.baostock_usage import BaostockUsage, throttle_diagnostic_text

    assert throttle_diagnostic_text(BaostockUsage(state="no_record")) == ""
    assert throttle_diagnostic_text(BaostockUsage(state="unreadable", used_today=None)) == ""
    assert throttle_diagnostic_text(BaostockUsage(state="ok", used_today=99, day="2026-01-05")) == ""
    msg = throttle_diagnostic_text(
        BaostockUsage(
            state="ok",
            used_today=99,
            day="2026-01-05",
            blocked_until="2026-01-05T18:05:00",
        )
    )
    assert "限流保护" in msg
    assert "99" in msg
    assert "2026-01-05T18:05:00" in msg
    assert "/" not in msg
    assert "\\" not in msg
