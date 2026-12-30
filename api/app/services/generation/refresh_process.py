"""Run one claimed league refresh in its own process.

A full refresh roughly doubles the API's resident memory, and most of that never
comes back: Python's small-object arenas stay pinned by whatever survives in
them. Measured on 2026-12-30, the API returned to about 220 MB after every
analyst check until the first full refresh, then never went below 410 MB again.
A child process hands all of it back when it exits, as backups already do.

The child records the job's outcome itself, through the same ``Worker.execute``
and the same database fences, so a deploy, a lost lease or a failed refresh
behave as they do in-process.
"""
import asyncio
import json
import logging
import signal
import sys

log = logging.getLogger(__name__)

CHILD_MODULE = "app.run_refresh"
# How long a cancelled refresh gets to record that it stopped before it is
# killed. Shorter than uvicorn's 30-second graceful shutdown.
CHILD_STOP_SECONDS = 20


def pauses() -> dict:
    """Sources that refused this server, and until when.

    The clock is monotonic and shared by every process on the host, so the
    values mean the same thing in the child. Without them each child would ask
    a source that is refusing us again, instead of once an hour.
    """
    from sleeper_dynasty.api import ktc, nfl_schedule
    return {"ktc": ktc._retry_at, "espn": nfl_schedule._espn["retry_at"]}


def apply_pauses(values: dict) -> None:
    from sleeper_dynasty.api import ktc, nfl_schedule
    ktc._retry_at = float(values["ktc"])
    nfl_schedule._espn["retry_at"] = float(values["espn"])


async def refresh_in_child(job_id: str, generation: int, *, cache_dir, _command=None) -> None:
    """Returns once the child has recorded an outcome; raises if it could not."""
    command = _command or [sys.executable, "-m", CHILD_MODULE, "--cache-dir", str(cache_dir),
                           "--job", job_id, "--generation", str(generation)]
    proc = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    try:
        out, _ = await proc.communicate(json.dumps(pauses()).encode())
    except asyncio.CancelledError:
        if proc.returncode is None:
            proc.send_signal(signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), timeout=CHILD_STOP_SECONDS)
            except (TimeoutError, asyncio.CancelledError):
                proc.kill()
        raise
    if proc.returncode != 0:
        raise RuntimeError(f"refresh process exited with status {proc.returncode}; see the API logs")
    try:
        apply_pauses(json.loads(out.decode().strip().splitlines()[-1]))
    except (IndexError, KeyError, TypeError, ValueError):
        # The refresh itself is recorded; only the courtesy pauses are lost.
        log.warning("refresh process reported no source pauses")
