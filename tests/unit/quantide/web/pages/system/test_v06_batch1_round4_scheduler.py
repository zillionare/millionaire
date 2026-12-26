"""Round-4 scheduler acceptance regressions (V06-ACCEPTANCE-BATCH1-ROUND4-REVIEW).

Finding 1 (P1): on a non-Shanghai host the predefined maintenance job was
registered with a ``CronTrigger`` carrying the host timezone, so the effective
fire time was shifted by the host/market offset.

Finding 2 (P2): completing the wizard once while runtime service startup had a
transient failure landed in a state where a second completion returned early
from "runtime already attached": the failure stayed invisible and the failed
service step was never retried.

These tests never touch the network (run with ``--disable-socket``) and use
temp profiles only.
"""

from __future__ import annotations

import datetime
import os
import time
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

SHANGHAI = ZoneInfo("Asia/Shanghai")
# 2026-12-08 is a Tuesday in the Shanghai market calendar.
REFERENCE_NOW = datetime.datetime(2026, 12, 8, 9, 0, tzinfo=SHANGHAI)


class _RecordedJob:
    def __init__(self, trigger: object, job_id: str, name: str) -> None:
        self.id = job_id
        self.name = name
        self.trigger = trigger
        self.next_run_time = trigger.get_next_fire_time(None, REFERENCE_NOW)  # type: ignore[attr-defined]


class _RecordingSchedulerManager:
    """Minimal scheduler manager that records the real CronTrigger objects."""

    def __init__(self) -> None:
        self._is_running = True
        self.jobs: dict[str, _RecordedJob] = {}
        self.scheduler = SimpleNamespace(
            timezone=SHANGHAI,
            get_job=lambda job_id: self.jobs.get(job_id),
            resume_job=lambda job_id: None,
            pause_job=lambda job_id: None,
        )

    def add_job(self, func, trigger=None, args=None, kwargs=None, id=None, name=None, **kw):
        assert id is not None
        if not hasattr(trigger, "get_next_fire_time"):
            # ``data_maintenance_startup`` is a plain-date job; the timezone
            # findings only concern crontab triggers.
            job = SimpleNamespace(
                id=id, name=name or "", trigger=trigger, next_run_time=None, func=func, args=args
            )
            self.jobs[id] = job  # type: ignore[assignment]
            return job
        job = _RecordedJob(trigger, id, name or "")
        self.jobs[id] = job
        return job


def _install_scheduler(monkeypatch):
    import quantide.web.pages.system.jobs as jobs_mod

    manager = _RecordingSchedulerManager()
    monkeypatch.setattr(jobs_mod, "scheduler", manager)
    return manager


def test_predefined_cron_uses_market_timezone_on_utc_host(monkeypatch):
    """[AC-BATCH1-R4-01] next_run_time lands on the Shanghai wall clock, not UTC."""
    previous_tz = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    if hasattr(time, "tzset"):
        time.tzset()
    try:
        import quantide.web.pages.system.jobs as jobs_mod

        manager = _install_scheduler(monkeypatch)
        jobs_mod._register_predefined_job("daily_bars_sync")

        job = manager.jobs["daily_bars_sync"]
        assert job.trigger.timezone is SHANGHAI
        next_run = job.next_run_time
        assert next_run.tzinfo is not None
        # The maintenance job runs at 17:35 Shanghai today. A trigger that
        # silently used the UTC host would compute 09:35Z == 17:35 +08:00 but
        # for the *next* cron match; the reported failure was 2026-12-09 01:35
        # Shanghai (17:35Z), so pin the Shanghai date and wall clock.
        shanghai_run = next_run.astimezone(SHANGHAI)
        assert shanghai_run.date() == datetime.date(2026, 12, 8)
        assert (shanghai_run.hour, shanghai_run.minute) == (17, 35)
        assert next_run.astimezone(datetime.UTC) == datetime.datetime(
            2026, 12, 8, 9, 35, tzinfo=datetime.UTC
        )
    finally:
        if previous_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous_tz
        if hasattr(time, "tzset"):
            time.tzset()


def test_registration_matches_scheduler_configured_timezone(monkeypatch):
    """[AC-BATCH1-R4-01] The job timezone is the scheduler's, not the host's."""
    import quantide.web.pages.system.jobs as jobs_mod

    manager = _install_scheduler(monkeypatch)
    jobs_mod._register_predefined_job("calendar_sync")
    assert manager.jobs["calendar_sync"].trigger.timezone is manager.scheduler.timezone


@pytest.mark.parametrize(
    ("job_id", "times", "days"),
    [
        ("daily_bars_sync", [(17, 35), (18, 35)], range(5)),
        ("daily_snapshot", [(15, 5)], range(5)),
        ("calendar_sync", [(9, 0)], range(1)),
        ("market_snapshot", [(h, m) for h in range(9, 16) for m in range(0, 60, 5)], range(5)),
        ("stock_list_sync", [(16, 0)], range(7)),
    ],
)
def test_maintenance_trigger_fires_on_exact_market_weekdays(monkeypatch, job_id, times, days):
    """Exercise actual triggers from Saturday through the next weekend, including Monday."""
    from quantide.web.pages.system import jobs

    manager = _install_scheduler(monkeypatch)
    jobs._register_predefined_job(job_id)
    trigger = manager.jobs[job_id].trigger
    saturday = datetime.datetime(2026, 12, 26, tzinfo=SHANGHAI)
    week = [saturday + datetime.timedelta(days=i) for i in range(9)]
    expected = [
        day.replace(hour=h, minute=m) for day in week if day.weekday() in days for h, m in times
    ]
    actual = trigger.get_next_fire_time(None, saturday)
    for instant in expected:
        assert actual == instant
        actual = trigger.get_next_fire_time(actual, actual)
    assert actual >= saturday + datetime.timedelta(days=9)


@pytest.mark.parametrize("day", [datetime.date(2026, 12, 26), datetime.date(2027, 1, 1)])
def test_scheduled_close_skips_non_trading_days_before_touching_brokers(monkeypatch, day):
    from quantide.web.pages.system import jobs

    now = datetime.datetime.combine(day, datetime.time(15, 5), SHANGHAI)
    monkeypatch.setattr(jobs.maintenance, "market_now", lambda: now)
    monkeypatch.setattr(jobs.trade_calendar, "is_trade_day", lambda date: date != day)
    registry, save = MagicMock(), MagicMock()
    monkeypatch.setattr("quantide.service.registry.BrokerRegistry", registry)
    monkeypatch.setattr(jobs, "_save_job_history", save)

    jobs._run_scheduled("daily_snapshot")

    registry.assert_not_called()
    save.assert_not_called()


def test_unavailable_calendar_does_not_guess_a_settlement_day(monkeypatch):
    from quantide.web.pages.system import jobs

    now = datetime.datetime(2026, 12, 28, 15, 5, tzinfo=SHANGHAI)
    monkeypatch.setattr(jobs.maintenance, "market_now", lambda: now)
    lookup = MagicMock(side_effect=ValueError("交易日历未初始化"))
    monkeypatch.setattr(jobs.trade_calendar, "is_trade_day", lookup)
    settle, save = MagicMock(), MagicMock()
    monkeypatch.setattr(jobs.maintenance, "snapshot_accounts", settle)
    monkeypatch.setattr(jobs, "_save_job_history", save)

    with pytest.raises(ValueError, match="交易日历未初始化"):
        jobs._run_job_now("daily_snapshot")

    lookup.assert_called_once_with(now.date())
    settle.assert_not_called()
    assert save.call_args.args[2:4] == ("error", "交易日历未初始化")


def test_scheduler_timezone_falls_back_to_effective_settings(monkeypatch):
    """[AC-BATCH1-R4-01] An uninitialized scheduler still yields the market zone."""
    import quantide.web.pages.system.jobs as jobs_mod

    monkeypatch.setattr(
        jobs_mod,
        "scheduler",
        SimpleNamespace(scheduler=SimpleNamespace(timezone=None)),
    )
    assert jobs_mod._scheduler_timezone() is SHANGHAI


def test_init_scheduler_jobs_registers_all_predefined_jobs_in_market_timezone(monkeypatch, db):
    """[AC-BATCH1-R4-01] Fresh-install registration and re-enable use the zone too."""
    import quantide.web.pages.system.jobs as jobs_mod

    manager = _install_scheduler(monkeypatch)
    monkeypatch.setattr(jobs_mod, "_init_job_history_table", lambda: None)
    monkeypatch.setattr(jobs_mod, "_load_persisted_job_enabled_state", lambda: {})
    previous_state = dict(jobs_mod._job_enabled_state)
    try:
        jobs_mod._job_enabled_state.clear()
        jobs_mod._init_scheduler_jobs()
        for job_id in jobs_mod.PREDEFINED_JOBS:
            assert manager.jobs[job_id].trigger.timezone is SHANGHAI

        # A disabled job is paused, then re-registering on enable keeps the
        # market timezone; the toggle path never builds a host-zone trigger.
        jobs_mod._toggle_job("calendar_sync", False)
        jobs_mod._toggle_job("calendar_sync", True)
        assert manager.jobs["calendar_sync"].trigger.timezone is SHANGHAI
    finally:
        jobs_mod._job_enabled_state.clear()
        jobs_mod._job_enabled_state.update(previous_state)


def _wizard_app(runtime_attached: bool) -> SimpleNamespace:
    app = SimpleNamespace()
    app.state = SimpleNamespace(
        runtime=SimpleNamespace() if runtime_attached else None,
        startup_error=None,
        enforce_single_instance=False,
        runtime_services_started=False,
        root_app=None,
    )
    app.state.root_app = app
    return app


def _patch_wizard_bootstrap(monkeypatch, calls: list[str]):
    import quantide.app_factory as app_factory_mod
    import quantide.core.runtime as runtime_mod
    import quantide.service.data_readiness as readiness_mod
    import quantide.service.factor_tracking as factor_mod

    readiness = {"scheduled": False}

    def _start_readiness() -> None:
        # Mirrors DataReadinessMonitor.start(), which is idempotent per self.
        if not readiness["scheduled"]:
            readiness["scheduled"] = True
            calls.append("readiness_start")

    def _start_factor(recover: bool = False) -> None:
        calls.append("factor_start")

    monkeypatch.setattr(
        readiness_mod,
        "data_readiness_monitor",
        SimpleNamespace(start=_start_readiness, stop=lambda: calls.append("readiness_stop")),
    )
    monkeypatch.setattr(
        factor_mod,
        "factor_tracking_service",
        SimpleNamespace(start=_start_factor, stop=lambda: calls.append("factor_stop")),
    )
    monkeypatch.setattr("quantide.data.init_data", lambda *a, **kw: calls.append("init_data"))
    monkeypatch.setattr(
        runtime_mod,
        "RuntimeBootstrap",
        lambda: SimpleNamespace(bootstrap=lambda: calls.append("bootstrap") or SimpleNamespace()),
    )
    monkeypatch.setattr(
        "quantide.service.strategy_runtime.strategy_runtime_manager",
        SimpleNamespace(bootstrap_from_runtime=lambda rt: calls.append("strategy_bootstrap")),
    )
    monkeypatch.setattr(
        app_factory_mod,
        "_attach_runtime_to_app_states",
        lambda rt: calls.append("attach_runtime"),
    )


def _flaky(monkeypatch, module, name: str, calls: list[str], attempts: dict[str, int]):
    """Replace ``module.name`` with a callable that fails on its first call."""

    def _call(*args, **kwargs):
        attempts["count"] += 1
        calls.append(name)
        if attempts["count"] == 1:
            raise RuntimeError(attempts["message"])

    monkeypatch.setattr(module, name, _call)


def _flaky_init_jobs(monkeypatch, calls: list[str], message: str) -> dict[str, int]:
    import quantide.web.pages.system.jobs as jobs_mod

    attempts = {"count": 0, "message": message}
    _flaky(monkeypatch, jobs_mod, "_init_scheduler_jobs", calls, attempts)
    return attempts


def test_failed_runtime_service_start_is_visible_and_retried_once(monkeypatch):
    """[AC-BATCH1-R4-02] The failure surfaces and the second handoff retries it."""
    from quantide.web.pages.wizard_runtime import bootstrap_runtime_for_initialized_app

    calls: list[str] = []
    _patch_wizard_bootstrap(monkeypatch, calls)
    attempts = _flaky_init_jobs(monkeypatch, calls, "transient scheduler registration failure")

    app = _wizard_app(runtime_attached=False)
    bootstrap_runtime_for_initialized_app(app)

    assert calls.count("bootstrap") == 1
    assert app.state.runtime is not None
    assert attempts["count"] == 1
    assert app.state.runtime_services_started is False
    assert "transient scheduler registration failure" in app.state.runtime_services_error

    # Second completion in the same process: the runtime is already attached,
    # but the failed service start is retried instead of silently skipped.
    bootstrap_runtime_for_initialized_app(app)
    assert calls.count("bootstrap") == 1  # runtime not re-created
    assert calls.count("init_data") == 1  # data home not re-initialized
    assert attempts["count"] == 2
    assert app.state.runtime_services_started is True
    assert app.state.runtime_services_error is None


def test_retry_after_factor_failure_skips_completed_scheduler_step(monkeypatch):
    """[AC-BATCH1-R4-02] A failure after job registration does not duplicate it on retry."""
    from quantide.service.lifecycle import start_runtime_services
    from quantide.web.pages.wizard_runtime import bootstrap_runtime_for_initialized_app

    calls: list[str] = []
    _patch_wizard_bootstrap(monkeypatch, calls)
    import quantide.web.pages.system.jobs as jobs_mod

    monkeypatch.setattr(jobs_mod, "_init_scheduler_jobs", lambda: calls.append("init_jobs"))

    import quantide.service.factor_tracking as factor_mod

    factor_attempts = {"count": 0}

    def _flaky_factor_start(recover: bool = False) -> None:
        factor_attempts["count"] += 1
        calls.append("factor_start")
        if factor_attempts["count"] == 1:
            raise RuntimeError("transient factor worker failure")

    monkeypatch.setattr(
        factor_mod,
        "factor_tracking_service",
        SimpleNamespace(start=_flaky_factor_start, stop=lambda: calls.append("factor_stop")),
    )

    app = _wizard_app(runtime_attached=False)
    bootstrap_runtime_for_initialized_app(app)
    assert app.state.runtime_services_started is False
    assert "transient factor worker failure" in app.state.runtime_services_error
    assert calls.count("init_jobs") == 1

    # The retry repeats only the failed factor step; the scheduler jobs are
    # already registered against the live scheduler.
    assert start_runtime_services(app) is True
    assert factor_attempts["count"] == 2
    assert calls.count("init_jobs") == 1
    assert app.state.runtime_services_started is True
    assert app.state.runtime_services_error is None


def test_bootstrap_retries_services_when_runtime_already_attached(monkeypatch):
    """[AC-BATCH1-R4-02] Reopening the wizard does not return early before the retry."""
    from quantide.service.lifecycle import start_runtime_services
    from quantide.web.pages.wizard_runtime import bootstrap_runtime_for_initialized_app

    calls: list[str] = []
    _patch_wizard_bootstrap(monkeypatch, calls)
    manager = _install_scheduler(monkeypatch)
    import quantide.web.pages.system.jobs as jobs_mod

    monkeypatch.setattr(jobs_mod, "_init_scheduler_jobs", lambda: calls.append("init_jobs"))

    app = _wizard_app(runtime_attached=True)
    existing_runtime = app.state.runtime
    app.state.runtime_services_started = False

    bootstrap_runtime_for_initialized_app(app)
    bootstrap_runtime_for_initialized_app(app)  # idempotent once services started

    assert app.state.runtime is existing_runtime
    assert "bootstrap" not in calls
    assert "init_data" not in calls
    assert calls.count("init_jobs") == 1
    assert calls.count("factor_start") == 1
    assert app.state.runtime_services_started is True
    assert start_runtime_services(app) is True
    assert calls.count("init_jobs") == 1
    assert manager.jobs == {}


def test_start_runtime_services_without_runtime_reports_not_started(monkeypatch):
    """[AC-BATCH1-R4-02] The pre-initialization branch reports False rather than success."""
    import quantide.core.scheduler as scheduler_mod
    import quantide.service.factor_tracking as factor_mod
    from quantide.service.lifecycle import start_runtime_services

    monkeypatch.setattr(scheduler_mod.scheduler, "stop", lambda wait=True: None)
    monkeypatch.setattr(factor_mod.factor_tracking_service, "stop", lambda: None)

    app = SimpleNamespace(state=SimpleNamespace(runtime=None, startup_error=None))
    assert start_runtime_services(app) is False
    assert app.state.runtime_services_started is False


def test_shutdown_resets_scheduler_registration_marker():
    """[AC-BATCH1-R4-02] The next lifespan must register jobs again after shutdown."""
    import quantide.service.lifecycle as lifecycle_mod

    app = MagicMock()
    app.state.runtime = None
    app.state.runtime_services_started = True
    app.state.scheduler_jobs_started = True
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(lifecycle_mod, "_component_shutdown_callbacks", lambda modes, app: [])
        mp.setattr("quantide.core.message.msg_hub.stop", lambda: None)
        mp.setattr("quantide.data.sqlite.db.close", lambda: None)
        lifecycle_mod.shutdown_components(app)
    assert app.state.runtime_services_started is False
    assert app.state.scheduler_jobs_started is False


def test_wizard_completion_retries_after_transient_service_failure(tmp_path, monkeypatch):
    """[AC-BATCH1-R4-02] Two completions on the real handoff path retry services."""
    from quantide.config.paths import set_app_config_dir_override
    from quantide.web.pages import wizard_runtime

    previous = set_app_config_dir_override(tmp_path)
    calls: list[str] = []
    try:
        _patch_wizard_bootstrap(monkeypatch, calls)
        attempts = _flaky_init_jobs(monkeypatch, calls, "registration temporarily unavailable")

        app = _wizard_app(runtime_attached=False)
        wizard_runtime.bootstrap_runtime_for_initialized_app(app)
        assert app.state.runtime_services_started is False
        assert app.state.runtime_services_error

        wizard_runtime.bootstrap_runtime_for_initialized_app(app)
        assert app.state.runtime_services_started is True
        assert app.state.runtime_services_error is None
        assert attempts["count"] == 2
    finally:
        set_app_config_dir_override(previous)


# ---------------------------------------------------------------------------
# User-visible completion path: a failed service start must not look complete
# ---------------------------------------------------------------------------


def _completion_request(app: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(app=app)


def _patch_completion_page(monkeypatch, calls: list[str]):
    """Wire the real handoff functions behind a completed wizard state."""
    import quantide.web.pages.init_wizard as init_wizard_page

    state = SimpleNamespace(
        init_completed=True,
        to_dict=lambda: {"init_completed": True, "init_step": 7},
    )
    monkeypatch.setattr(
        init_wizard_page,
        "init_wizard",
        SimpleNamespace(
            get_state=lambda force_refresh=False: state,
            complete_initialization=lambda: calls.append("complete_initialization"),
            get_completion_redirect=lambda: "/",
        ),
    )
    monkeypatch.setattr(init_wizard_page, "_set_reconfigure_mode", lambda value: None)
    _patch_wizard_bootstrap(monkeypatch, calls)


def _assert_retryable_failure_page(response, *, leaked: str = "") -> str:
    from fasthtml.common import to_xml

    html = to_xml(response)
    assert "后台服务尚未全部启动" in html
    assert "请重试" in html
    # No automatic navigation to the app, and no raw startup error on the page.
    assert "window.location.href" not in html
    assert "runtime_services_error" not in html
    if leaked:
        assert leaked not in html
    return html


def _run_without_event_loop(coro):
    """Drive an await-free coroutine without creating an event loop.

    ``asyncio.run`` builds a loop whose self-pipe is a socketpair, which the
    acceptance run's ``--disable-socket`` isolation refuses even though no
    network is involved. ``handle_complete`` has no await points, so stepping
    the coroutine directly keeps the isolation intact.
    """
    try:
        coro.send(None)
    except StopIteration as stop:
        return stop.value
    finally:
        coro.close()
    raise AssertionError("completion handler unexpectedly suspended")


def test_handle_complete_shows_retryable_failure_instead_of_redirecting(monkeypatch):
    """[AC-BATCH1-R4-03] A failed service start keeps the user on a retryable page."""
    import quantide.web.pages.init_wizard as init_wizard_page

    calls: list[str] = []
    _patch_completion_page(monkeypatch, calls)
    secret = "tushare-token-super-secret"
    attempts = _flaky_init_jobs(monkeypatch, calls, f"provider rejected request: token={secret}")

    app = _wizard_app(runtime_attached=False)
    response = _run_without_event_loop(init_wizard_page.handle_complete(_completion_request(app)))

    _assert_retryable_failure_page(response, leaked=secret)
    assert calls.count("complete_initialization") == 1
    assert attempts["count"] == 1
    assert app.state.runtime_services_started is False
    # The operator keeps the detail even though the page does not.
    assert secret in app.state.runtime_services_error


def test_handle_complete_retry_succeeds_without_restarting_started_components(monkeypatch):
    """[AC-BATCH1-R4-03] The next click starts only the failed step and then redirects."""
    from fasthtml.common import to_xml

    import quantide.web.pages.init_wizard as init_wizard_page

    calls: list[str] = []
    _patch_completion_page(monkeypatch, calls)
    attempts = _flaky_init_jobs(monkeypatch, calls, "registration temporarily unavailable")

    app = _wizard_app(runtime_attached=False)
    request = _completion_request(app)
    first = _run_without_event_loop(init_wizard_page.handle_complete(request))
    _assert_retryable_failure_page(first)
    assert calls.count("bootstrap") == 1
    assert calls.count("init_data") == 1
    assert calls.count("readiness_start") == 1
    assert app.state.runtime_services_started is False

    second = _run_without_event_loop(init_wizard_page.handle_complete(request))
    html = to_xml(second)
    assert "window.location.href = '/'" in html
    assert attempts["count"] == 2
    assert app.state.runtime_services_started is True
    assert app.state.runtime_services_error is None
    # Runtime creation and the completed readiness probe are not repeated on
    # retry; only the failed scheduler registration is attempted again.
    assert calls.count("bootstrap") == 1
    assert calls.count("init_data") == 1
    assert calls.count("readiness_start") == 1
    assert calls.count("factor_start") == 1
    assert calls.count("complete_initialization") == 2


def test_startup_catch_up_uses_daily_maintenance_once_and_respects_opt_out(monkeypatch):
    import quantide.web.pages.system.jobs as jobs_mod

    manager = _install_scheduler(monkeypatch)
    monkeypatch.setattr(jobs_mod, "_init_job_history_table", lambda: None)
    monkeypatch.setattr(jobs_mod, "_load_persisted_job_enabled_state", lambda: {})
    monkeypatch.setattr(jobs_mod, "_job_enabled_state", {})
    slot = "data_maintenance_startup"
    jobs_mod._init_scheduler_jobs(catch_up=False)
    assert slot not in manager.jobs
    jobs_mod._init_scheduler_jobs()
    startup = manager.jobs.pop(slot)
    assert startup.trigger == "date"
    assert startup.func == jobs_mod._run_scheduled
    assert startup.args == ["daily_bars_sync"]
    jobs_mod._job_enabled_state["daily_bars_sync"] = False
    jobs_mod._init_scheduler_jobs()
    assert slot not in manager.jobs
