"""Run one claimed league refresh and exit. Started by the generation worker.

    python -m app.run_refresh --job ID --generation N --cache-dir DIR

The worker in the API still decides WHAT runs and WHEN: it claims the job and
waits here. See ``services/generation/refresh_process.py`` for why this is a
separate process.

Reads the source pauses as one JSON line on stdin and prints them back, updated,
on stdout. Logs go to stderr. Exit status: 0 the outcome is recorded (including
a failed refresh), 1 it is not, 143 stopped by SIGTERM.
"""
import argparse
import asyncio
import json
import logging
import signal
import sys
from pathlib import Path

from app.config import get_settings
from app.db.engine import dispose_engine, get_sessionmaker, init_engine
from app.services.generation.refresh_process import apply_pauses, pauses

log = logging.getLogger("app.run_refresh")


async def _run(job_id: str, generation: int, cache_dir: Path, settings) -> None:
    # Stopping must arrive as a cancellation: the worker's handler for it is
    # what records that the job was interrupted.
    task = asyncio.current_task()
    try:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    except NotImplementedError:  # platforms without loop signal handlers
        pass
    # The API installs these at startup; a refresh must see the same rules.
    from app.services.recap_video.elevenlabs import install_api
    from app.services.recap_video.qualification import install_api as install_qualification
    install_api()
    install_qualification()
    init_engine()
    try:
        from app.services.generation.commands import require_owner
        from app.services.generation.store import OwnershipLost
        from app.services.generation.worker import Worker
        maker = get_sessionmaker()
        try:
            async with maker() as db:
                job = await require_owner(db, job_id, generation)
        except OwnershipLost:
            log.info("refresh no longer owned operation=%s", job_id)
            return
        if job.kind != "refresh":
            raise ValueError("only a league refresh runs in this process")
        await Worker(maker, cache_dir, epoch=settings.generation_execution_epoch).execute(job)
    finally:
        await dispose_engine()


def main(argv=None, *, _run=_run) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--job", required=True)
    parser.add_argument("--generation", type=int, required=True)
    parser.add_argument("--cache-dir", type=Path, required=True)
    args = parser.parse_args(argv)

    settings = get_settings()
    logging.basicConfig(level=settings.log_level, format="%(levelname)s %(name)s: %(message)s")
    # Same reasons as in app/main.py: volume, and private paths in log lines.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    from app.services.recap_video.public_logging import install as redact_share_logs
    redact_share_logs()
    from app.error_monitoring import init_error_monitoring
    init_error_monitoring(settings)
    try:
        apply_pauses(json.loads(sys.stdin.readline()))
        asyncio.run(_run(args.job, args.generation, args.cache_dir, settings))
    except asyncio.CancelledError:
        log.warning("refresh: stopped before completion")
        return 143
    except Exception:
        log.exception("refresh: outcome not recorded operation=%s", args.job)
        return 1
    print(json.dumps(pauses()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
