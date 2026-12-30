"""A full refresh runs in a child process that records its own outcome, and idle media passes are spaced."""
import asyncio
import json
import sys
from unittest.mock import AsyncMock

import pytest
from app import run_refresh as cli
from app.config import Settings
from app.db.base import Base
from app.services.generation import refresh_process
from app.services.generation.models import GenerationOperation
from app.services.generation.worker import Worker
from sleeper_dynasty.api import ktc, nfl_schedule
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.test_generation_gateway import seed_job


async def _queue(maker, kind="refresh"):
    await seed_job(maker)
    async with maker.begin() as db:
        job = await db.get(GenerationOperation, "job")
        job.kind, job.state, job.actor_kind = kind, "queued", "member"


async def _job(maker):
    async with maker() as db:
        return await db.get(GenerationOperation, "job")


def test_isolation_is_on_by_default_and_can_be_switched_off(monkeypatch):
    assert Settings().isolate_refresh is True
    monkeypatch.setenv("TRADE_GRADER_ISOLATE_REFRESH", "false")
    assert Settings().isolate_refresh is False


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,isolated", [("refresh", True), ("analyst_refresh", False)])
async def test_only_full_refreshes_leave_the_api_process(maker, tmp_path, monkeypatch, kind, isolated):
    await _queue(maker, kind)
    child, local = AsyncMock(), AsyncMock()
    monkeypatch.setattr(refresh_process, "refresh_in_child", child)
    monkeypatch.setattr(Worker, "refresh", local)
    assert await Worker(maker, tmp_path, isolate_refresh=True).tick()
    assert (child.await_count, local.await_count) == ((1, 0) if isolated else (0, 1))


# Mutation: ignoring the exit status leaves the job "running" until its lease expires.
@pytest.mark.asyncio
async def test_a_child_that_dies_is_recorded_as_a_failure(maker, tmp_path, monkeypatch):
    await _queue(maker)

    async def died(job_id, generation, *, cache_dir):
        await real(job_id, generation, cache_dir=cache_dir,
                   _command=[sys.executable, "-c", "import os; os._exit(9)"])

    real = refresh_process.refresh_in_child
    monkeypatch.setattr(refresh_process, "refresh_in_child", died)
    assert await Worker(maker, tmp_path, isolate_refresh=True).tick()
    job = await _job(maker)
    assert job.state != "running" and job.reason


# Mutation: dropping either direction asks a source that is refusing us on every refresh.
@pytest.mark.asyncio
async def test_source_pauses_travel_to_the_child_and_back(monkeypatch, tmp_path):
    monkeypatch.setattr(ktc, "_retry_at", 11.0)
    monkeypatch.setitem(nfl_schedule._espn, "retry_at", 22.0)
    code = ("import json,sys; p=json.loads(sys.stdin.readline()); "
            "print(json.dumps({'ktc': p['ktc'] + 1, 'espn': p['espn'] + 1}))")
    await refresh_process.refresh_in_child("job", 1, cache_dir=tmp_path, _command=[sys.executable, "-c", code])
    assert refresh_process.pauses() == {"ktc": 12.0, "espn": 23.0}


@pytest.mark.asyncio
async def test_cancelling_the_worker_stops_the_child(tmp_path):
    started, stopped = tmp_path / "started", tmp_path / "stopped"
    code = ("import pathlib,signal,sys,time\n"
            f"signal.signal(signal.SIGTERM, lambda *a: (pathlib.Path({str(stopped)!r}).touch(), sys.exit(143)))\n"
            f"pathlib.Path({str(started)!r}).touch()\ntime.sleep(60)")
    task = asyncio.create_task(refresh_process.refresh_in_child(
        "job", 1, cache_dir=tmp_path, _command=[sys.executable, "-c", code]))
    for _ in range(200):
        if started.exists():
            break
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.exists()


@pytest.mark.asyncio
async def test_a_real_child_runs_the_claimed_job_and_records_the_outcome(tmp_path, monkeypatch):
    """The actual module, interpreter and database; only the league source is replaced."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'jobs.db'}"
    engine = create_async_engine(url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    await _queue(maker)
    ran = tmp_path / "ran"
    program = (
        "import pathlib, sys\n"
        "import app.run_refresh as cli\n"
        "from app.services.generation import commands, worker\n"
        "async def refresh(self, job):\n"
        f"    pathlib.Path({str(ran)!r}).write_text(job.league_id)\n"
        "    async with self.maker.begin() as db:\n"
        "        await commands.finish(db, job.id, job.generation)\n"
        "worker.Worker.refresh = refresh\n"
        "sys.exit(cli.main(sys.argv[1:]))\n")
    real = refresh_process.refresh_in_child

    async def child(job_id, generation, *, cache_dir):
        await real(job_id, generation, cache_dir=cache_dir, _command=[sys.executable, "-c", program,
            "--job", job_id, "--generation", str(generation), "--cache-dir", str(cache_dir)])

    monkeypatch.setattr(refresh_process, "refresh_in_child", child)
    monkeypatch.setenv("TRADE_GRADER_DATABASE_URL", url)
    try:
        assert await Worker(maker, tmp_path, isolate_refresh=True).tick()
        assert ran.read_text() == "synthetic"
        assert (await _job(maker)).state == "succeeded"
    finally:
        await engine.dispose()


def test_child_exit_status_says_whether_the_outcome_is_recorded(monkeypatch, tmp_path, capsys):
    import io
    args = ["--job", "j", "--generation", "1", "--cache-dir", str(tmp_path)]

    async def fine(*a):
        return None

    async def broken(*a):
        raise RuntimeError("synthetic")

    for run, status in ((fine, 0), (broken, 1)):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(refresh_process.pauses()) + "\n"))
        assert cli.main(args, _run=run) == status
    assert set(json.loads(capsys.readouterr().out)) == {"ktc", "espn"}


# Mutation: a pass on every 5-second cycle holds the global lock most of the day.
@pytest.mark.asyncio
async def test_idle_media_passes_are_spaced_and_a_finished_script_brings_one_forward(maker, tmp_path, monkeypatch):
    advance = AsyncMock()
    monkeypatch.setattr("app.services.recap_video.workflow.advance_media", advance)
    await _queue(maker, "generation")
    async with maker.begin() as db:
        (await db.get(GenerationOperation, "job")).state = "held"
    worker = Worker(maker, tmp_path, media_idle_seconds=3600)
    await worker.tick()
    await worker.tick()
    assert advance.await_count == 1

    async with maker.begin() as db:
        (await db.get(GenerationOperation, "job")).state = "queued"
    monkeypatch.setattr(Worker, "execute", AsyncMock(return_value=True))
    assert await worker.tick()
    assert advance.await_count == 1
    monkeypatch.setattr("app.services.generation.worker.claim_operation", AsyncMock(return_value=None))
    await worker.tick()
    assert advance.await_count == 2
