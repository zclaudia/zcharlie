"""``ia worker start``: a job past the time limit ends the process for a clean restart."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from investment_agent.cli.commands import worker as worker_cli
from investment_agent.research.worker import WorkerRestartError


def _start(monkeypatch, run_worker):
    """Run the ``start`` command against a replaced worker loop; returns its result."""

    settings = SimpleNamespace(database_url="sqlite+aiosqlite://", log_level="INFO")
    monkeypatch.setattr(worker_cli, "bootstrap_settings", lambda: settings)
    monkeypatch.setattr(worker_cli, "configure_logging", lambda level: None)
    monkeypatch.setattr(worker_cli, "run_with_engine", lambda url, main: asyncio.run(main()))
    monkeypatch.setattr(worker_cli, "run_worker", run_worker)
    return worker_cli.start(
        once=False,
        poll_interval=1.0,
        stale_after=300.0,
        max_job_seconds=7.0,
        worker_id=None,
        kinds=None,
    )


def test_a_job_past_the_time_limit_ends_the_process_with_a_failure_code(monkeypatch):
    """Compose's `restart: unless-stopped` starts a clean process only once this one exits."""

    seen: dict[str, object] = {}

    async def restart(settings, **kwargs) -> None:
        seen.update(kwargs)
        raise WorkerRestartError(42)

    with pytest.raises(SystemExit) as caught:
        _start(monkeypatch, restart)
    assert caught.value.code == 1
    # The limit given on the command line is the one the worker enforces.
    assert seen["max_job_seconds"] == 7.0


def test_a_worker_that_stops_by_itself_exits_cleanly(monkeypatch):
    async def stop(settings, **kwargs) -> None:
        return None

    assert _start(monkeypatch, stop) is None
