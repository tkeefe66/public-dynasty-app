"""Memory a finished refresh no longer needs is handed back, and never at the job's expense."""
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app.services import memory
from app.services.generation.worker import Worker


def test_release_reports_before_and_after_and_logs_the_difference(monkeypatch, caplog):
    readings = iter([900.0, 640.0])
    monkeypatch.setattr(memory, "resident_mb", lambda: next(readings))
    monkeypatch.setattr(memory, "_trim", lambda: True)
    with caplog.at_level(logging.INFO, logger="app.services.memory"):
        result = memory.release_freed_memory("refresh L1")
    assert (result["before_mb"], result["after_mb"], result["trimmed"]) == (900.0, 640.0, True)
    assert "after refresh L1 resident 900 MB -> 640 MB (released 260 MB" in caplog.text


def test_release_is_a_quiet_no_op_where_memory_cannot_be_read(monkeypatch, caplog):
    # macOS development: no /proc and no glibc.
    monkeypatch.setattr(memory, "resident_mb", lambda: None)
    monkeypatch.setattr(memory, "_trim", lambda: False)
    with caplog.at_level(logging.INFO, logger="app.services.memory"):
        result = memory.release_freed_memory("refresh L1")
    assert result["trimmed"] is False and caplog.text == ""


def test_release_never_raises(monkeypatch):
    def boom():
        raise RuntimeError("synthetic")

    monkeypatch.setattr(memory.gc, "collect", boom)
    assert memory.release_freed_memory("refresh L1")["trimmed"] is False


def test_resident_memory_is_a_plausible_number_on_linux():
    value = memory.resident_mb()
    assert value is None or 1 < value < 100_000


def test_trim_tolerates_a_platform_without_glibc(monkeypatch):
    def missing(name):
        raise OSError("no such library")

    monkeypatch.setattr(memory.ctypes, "CDLL", missing)
    assert memory._trim() is False


class _Client:
    closed = False

    async def close(self):
        self.closed = True


def _worker(monkeypatch, refresh):
    """A Worker.refresh call with every collaborator replaced; only the ordering is real."""
    client = _Client()
    released = []

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(get=_none)

    async def _none(*a, **kw):
        return None

    async def connected(*a, **kw):
        return client

    async def allow(*a, **kw):
        return None

    monkeypatch.setattr("app.services.generation.worker.require_actor", allow)
    monkeypatch.setattr("app.services.platform_client.connected_client", connected)
    monkeypatch.setattr("app.services.refresh_service.refresh_league", refresh)
    monkeypatch.setattr("app.services.generation.commands.finish", allow)
    monkeypatch.setattr("app.services.memory.release_freed_memory",
                        lambda label: released.append((label, client.closed)))
    fake = SimpleNamespace(maker=session, cache_dir=None, fence=lambda job: session())
    job = SimpleNamespace(id="job", kind="refresh", league_id="L1", actor_id="u", generation=1,
                          actor_kind="scheduler")
    return fake, job, released


@pytest.mark.asyncio
async def test_a_finished_refresh_releases_memory_after_closing_its_client(monkeypatch):
    async def refresh(*a, **kw):
        return None

    fake, job, released = _worker(monkeypatch, refresh)
    await Worker.refresh(fake, job)
    assert released == [("refresh L1", True)]


# Mutation: releasing only on success leaves a failed refresh's memory held until the next deploy.
@pytest.mark.asyncio
async def test_a_failed_refresh_still_releases_memory_and_still_raises(monkeypatch):
    async def refresh(*a, **kw):
        raise ValueError("synthetic refresh failure")

    fake, job, released = _worker(monkeypatch, refresh)
    with pytest.raises(ValueError, match="synthetic refresh failure"):
        await Worker.refresh(fake, job)
    assert released == [("refresh L1", True)]
