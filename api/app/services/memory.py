"""Hand memory a finished job no longer needs back to the operating system.

The API is one long-lived process, billed for the memory it holds. A league
refresh builds large structures, finishes, and frees them, but freed is not
returned: the allocator keeps the pages for reuse. Measured in production on
2026-12-01, the API idled at 0.4 GB for three hours after a deploy, went to
0.84 GB during its first full refresh, and never came back below 0.67 GB.

``release_freed_memory`` collects garbage and asks glibc to trim. It is a
partial remedy and is logged as one: a local probe shaped like a refresh got
back about a third of what was left behind, because Python's own small-object
arenas stay pinned by whatever survives inside them and trimming cannot move
those. The log line reports resident memory before and after, so the size of
the remainder, and whether running refreshes in their own process would be
worth its complexity, can be read from production instead of guessed.
"""

from __future__ import annotations

import ctypes
import gc
import logging
import os
import time

log = logging.getLogger(__name__)

_PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096


def resident_mb() -> float | None:
    """Resident set size in MB, or None where /proc is unavailable (macOS dev)."""
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * _PAGE / 1_000_000
    except (OSError, ValueError, IndexError):
        return None


def _trim() -> bool:
    """Ask glibc to return free heap pages. False where there is no glibc."""
    try:
        return bool(ctypes.CDLL("libc.so.6").malloc_trim(0))
    except (OSError, AttributeError):
        return False


def release_freed_memory(label: str) -> dict:
    """Collect garbage, trim the heap, and log what came back.

    Never raises: this runs after a job that has already succeeded or already
    been recorded as failed, and must not turn either into something else.
    """
    try:
        started = time.monotonic()
        before = resident_mb()
        gc.collect()
        trimmed = _trim()
        after = resident_mb()
        result = {
            "label": label,
            "before_mb": before,
            "after_mb": after,
            "trimmed": trimmed,
            "ms": round((time.monotonic() - started) * 1000),
        }
        if before is not None and after is not None:
            log.info(
                "memory: after %s resident %.0f MB -> %.0f MB (released %.0f MB in %d ms)",
                label, before, after, before - after, result["ms"],
            )
        return result
    except Exception:
        log.exception("memory: release after %s failed; continuing", label)
        return {"label": label, "before_mb": None, "after_mb": None, "trimmed": False, "ms": 0}
