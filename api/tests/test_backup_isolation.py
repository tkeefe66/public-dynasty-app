"""The backup runs in a child process and never holds the dump in memory.

Both properties exist for one reason: the API is long-lived, and a run that
built the database dump in RAM left the API holding those pages afterwards.
"""
import asyncio
import gzip
import io
import json
import sys
from datetime import datetime, timezone

import pytest

from app import run_backup as cli
from app.config import Settings
from app.db.models import User
from app.services import backup_service as backup
from tests.helpers import maker_scope

FIXED_NOW = datetime(2026, 8, 12, 9, 0, 0, tzinfo=timezone.utc)


def _settings():
    return Settings(
        backup_enabled=True, r2_account_id="a", r2_bucket="b",
        r2_access_key_id="k", r2_secret_access_key="s",
    )


def _dump(rows):
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
        for table, row in rows:
            gz.write((json.dumps({"table": table, "row": row}) + "\n").encode())
    return buf.getvalue()


@pytest.mark.asyncio
async def test_file_dump_matches_the_in_memory_dump_and_sizes_every_table(tmp_path, maker):
    async with maker() as db:
        db.add(User(google_sub="g-1", email="a@example.com", name="A"))
        await db.commit()
    async with maker() as db:
        blob, counts = await backup.dump_database(db)
    path = tmp_path / "postgres.jsonl.gz"
    async with maker() as db:
        with open(path, "wb") as f:
            file_counts, sizes = await backup.dump_database_to(db, f)

    # Same bytes either way, so database_sha256 does not depend on the target.
    assert path.read_bytes() == blob
    assert file_counts == counts
    assert set(sizes) == set(counts)
    assert sum(sizes.values()) == len(gzip.decompress(blob))
    assert sizes["users"] > 0


def test_inventory_reads_a_path_and_bytes_identically(tmp_path):
    blob = _dump([
        ("recap_assets", {"storage_key": "k1", "digest": "d1", "size": 5}),
        ("generation_control", {"epoch": "e1"}),
        ("users", {"id": "u1"}),
    ])
    path = tmp_path / "postgres.jsonl.gz"
    path.write_bytes(blob)

    from_path = backup.snapshot_inventory(path)
    assert from_path == backup.snapshot_inventory(blob)
    assert from_path[0] == {"k1": {"sha256": "d1", "size": 5}}
    assert from_path[1]["execution_epochs"] == ["e1"]


@pytest.mark.asyncio
async def test_run_never_decompresses_the_whole_dump(tmp_path, maker, monkeypatch):
    monkeypatch.setattr("app.services.backup_service.session_scope", maker_scope(maker))

    def refuse(*a, **kw):
        raise AssertionError("the dump must be streamed, not decompressed whole")

    monkeypatch.setattr(backup.gzip, "decompress", refuse)
    cache = tmp_path / "cache"
    cache.mkdir()
    objects = {}

    async def put_bytes(account_id, bucket, key_id, secret, key, body, **kw):
        objects[key] = body

    async def put_file(account_id, bucket, key_id, secret, key, path, **kw):
        objects[key] = path.read_bytes()

    manifest = await backup.run_backup(
        cache_dir=cache, settings=_settings(),
        _put_bytes=put_bytes, _put_file=put_file, _now=lambda: FIXED_NOW,
    )

    import hashlib
    dump = objects["backups/2026-08-12T09-00-00Z/postgres.jsonl.gz"]
    assert manifest["database_sha256"] == hashlib.sha256(dump).hexdigest()
    assert set(manifest["table_bytes"]) == set(manifest["tables"])


@pytest.mark.asyncio
async def test_isolated_run_returns_the_childs_run_id(tmp_path):
    child = [sys.executable, "-c", "print('noise'); print('{\"run_id\": \"R1\"}')"]
    assert await backup.run_backup_isolated(cache_dir=tmp_path, _command=child) == {"run_id": "R1"}


@pytest.mark.asyncio
async def test_isolated_run_raises_when_the_child_fails(tmp_path):
    child = [sys.executable, "-c", "import sys; sys.exit(3)"]
    with pytest.raises(RuntimeError, match="status 3"):
        await backup.run_backup_isolated(cache_dir=tmp_path, _command=child)


@pytest.mark.asyncio
async def test_isolated_run_raises_when_the_child_reports_nothing(tmp_path):
    child = [sys.executable, "-c", "pass"]
    with pytest.raises(RuntimeError, match="no run id"):
        await backup.run_backup_isolated(cache_dir=tmp_path, _command=child)


@pytest.mark.asyncio
async def test_cancelling_the_scheduler_stops_the_child_with_sigterm(tmp_path):
    """SIGTERM, not SIGKILL: the child needs the chance to mark its recovery
    point failed. The stand-in child proves which signal arrived."""
    proof = tmp_path / "got-sigterm"
    script = (
        "import signal, sys, time, pathlib\n"
        f"def stop(*a): pathlib.Path({str(proof)!r}).write_text('1'); sys.exit(143)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    task = asyncio.create_task(backup.run_backup_isolated(
        cache_dir=tmp_path, _command=[sys.executable, "-c", script]))
    await asyncio.sleep(1.0)  # let the child install its handler
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert proof.exists()


def test_scheduler_runs_the_isolated_backup_by_default():
    import inspect
    default = inspect.signature(backup.backup_loop).parameters["_run"].default
    assert default is backup.run_backup_isolated


def test_cli_prints_the_run_id_and_exits_zero(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "get_settings", _settings)
    seen = {}

    async def fake_run(cache_dir, settings):
        seen["cache_dir"] = cache_dir
        return {"run_id": "R9"}

    assert cli.main(["--cache-dir", str(tmp_path)], _run=fake_run) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {"run_id": "R9"}
    assert seen["cache_dir"] == tmp_path


def test_cli_exits_nonzero_on_failure_and_when_unconfigured(tmp_path, monkeypatch, capsys):
    async def boom(cache_dir, settings):
        raise ValueError("r2 down")

    monkeypatch.setattr(cli, "get_settings", _settings)
    assert cli.main(["--cache-dir", str(tmp_path)], _run=boom) == 1

    monkeypatch.setattr(cli, "get_settings", lambda: Settings(backup_enabled=False))
    assert cli.main(["--cache-dir", str(tmp_path)], _run=boom) == 1
    assert capsys.readouterr().out == ""


def test_cli_reports_a_sigterm_stop_as_143(tmp_path, monkeypatch):
    async def cancelled(cache_dir, settings):
        raise asyncio.CancelledError

    monkeypatch.setattr(cli, "get_settings", _settings)
    assert cli.main(["--cache-dir", str(tmp_path)], _run=cancelled) == 143
