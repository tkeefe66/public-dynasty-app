"""Run one R2 backup and exit. Started by the API's backup scheduler.

    python -m app.run_backup --cache-dir /data/sleeper-dynasty/cache

The scheduler (``backup_service.backup_loop``) still decides WHEN: it owns the
day marker and the status shown on /admin. This process only does the work, so
that the memory a run needs is handed back to the OS when it exits rather than
staying with the long-lived API process.

Prints one JSON line, ``{"run_id": ...}``, on success. Logs go to stderr.
Exit status: 0 complete, 1 failed, 143 stopped by SIGTERM.
"""
import argparse
import asyncio
import json
import logging
import signal
import sys
from pathlib import Path

from app.config import get_settings
from app.db.engine import dispose_engine, init_engine
from app.services.backup_service import run_backup

log = logging.getLogger("app.run_backup")


async def _run(cache_dir: Path, settings) -> dict:
    # Stopping must travel through run_backup as a cancellation, not kill the
    # interpreter outright: its handler is what marks the recovery point
    # failed, and a point left in 'uploading' needs an operator to clear.
    task = asyncio.current_task()
    try:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    except NotImplementedError:  # platforms without loop signal handlers
        pass
    init_engine()
    try:
        return await run_backup(cache_dir=cache_dir, settings=settings)
    finally:
        await dispose_engine()


def main(argv=None, *, _run=_run) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cache-dir", type=Path, help="defaults to TRADE_GRADER_CACHE_DIR")
    args = parser.parse_args(argv)

    settings = get_settings()
    logging.basicConfig(level=settings.log_level)
    # One line per outgoing request passed the host's 500 lines a second during
    # a refresh, and it dropped the messages that mattered along with them.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    from app.services.recap_video.public_logging import install as redact_share_logs
    redact_share_logs()
    if not settings.backup_configured:
        log.error("backup: not configured; nothing was uploaded")
        return 1
    try:
        manifest = asyncio.run(_run(args.cache_dir or settings.cache_dir, settings))
    except asyncio.CancelledError:
        log.warning("backup: stopped before completion")
        return 143
    except Exception:
        log.exception("backup: run failed")
        return 1
    print(json.dumps({"run_id": manifest["run_id"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
