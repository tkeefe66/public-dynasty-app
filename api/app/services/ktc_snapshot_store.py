"""Dated KTC snapshots for at-trade valuation.

One JSON file per calendar day (snapshots/ktc_YYYY-MM-DD.json) holding the raw
name-keyed KTC table (includes pick entries). Captured opportunistically on
refresh. Snapshots are immutable history — no TTL.
"""

from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path

from sleeper_dynasty.models.player import KTCValue
from sleeper_dynasty.util.atomic import write_json_atomic
from sleeper_dynasty.util.name_match import normalize_player_name

log = logging.getLogger(__name__)

_SUBDIR = "snapshots"

# Valuation sources are namespaced by directory. Dynasty keeps the original
# `snapshots/` path so existing installs need no migration; redraft accrues in
# its own. They must never share: a dynasty price applied to a redraft trade is
# the exact silent-mispricing bug this separation exists to prevent, and the two
# tables are keyed the same way, so nothing but the directory keeps them apart.
# `fantasycalc` holds FantasyCalc's dynasty list. It is on another scale from
# KeepTradeCut's, so it is recorded but no grade reads it yet.
_DEFAULT_SOURCE = "dynasty"


# A snapshot far smaller than the store's largest was written from a failed
# price fetch (December 2026: two prices a day, for weeks). Pricing a trade from
# one values every other player at nothing, so it is treated as absent and may
# be overwritten. Size is compared, not content: a dated board barely changes
# size from day to day, and this is asked for every trade date.
_MIN_RELATIVE_SIZE = 0.25


class KtcSnapshotStore:
    def __init__(self, cache_dir: Path, source: str = _DEFAULT_SOURCE):
        sub = _SUBDIR if source == _DEFAULT_SOURCE else f"{_SUBDIR}-{source}"
        self.source = source
        self.dir = Path(cache_dir) / sub
        self.dir.mkdir(parents=True, exist_ok=True)

    def sibling(self, source: str) -> KtcSnapshotStore:
        """Another source's history in the same cache directory."""
        return KtcSnapshotStore(self.dir.parent, source=source)

    def _path(self, d: date) -> Path:
        return self.dir / f"ktc_{d.isoformat()}.json"

    def capture(self, ktc_values: dict[str, KTCValue], today: date) -> bool:
        """Write today's snapshot if absent (or a stub) and non-empty.

        Returns True if written.
        """
        if not ktc_values:
            return False
        path = self._path(today)
        if path.exists() and today in self.list_dates():
            return False
        write_json_atomic(path, [v.to_dict() for v in ktc_values.values()])
        return True

    def _load(self, path: Path) -> dict[str, KTCValue] | None:
        if not path.exists():
            return None
        try:
            rows = json.loads(path.read_text())
            # Redraft files before 2026-12-30 hold display names in this field.
            return {normalize_player_name(v.normalized_name): v
                    for v in (KTCValue.from_dict(r) for r in rows)}
        except (OSError, ValueError, KeyError) as e:
            log.warning("KTC snapshot unreadable (%s); ignoring", e)
            return None

    def list_dates(self) -> list[date]:
        """Dates with a usable snapshot; stubs from failed fetches are skipped."""
        sizes: dict[date, int] = {}
        for p in self.dir.glob("ktc_*.json"):
            try:
                sizes[date.fromisoformat(p.stem[len("ktc_"):])] = p.stat().st_size
            except (ValueError, OSError):
                continue
        floor = max(sizes.values(), default=0) * _MIN_RELATIVE_SIZE
        return sorted(d for d, size in sizes.items() if size >= floor)

    def latest(
        self, today: date, max_age_days: int
    ) -> tuple[dict[str, KTCValue], date] | None:
        """The newest usable snapshot no older than ``max_age_days``."""
        for d in reversed(self.list_dates()):
            if (today - d).days > max_age_days:
                return None
            snap = self._load(self._path(d)) if d <= today else None
            if snap:
                return snap, d
        return None

    def value_extremes(self) -> dict[str, tuple[float, float]]:
        """Min/max superflex value per normalized name across ALL snapshots.

        Window-bounded: snapshots only exist from when capture began
        (~May 2026), so these are not true career extremes for older assets.
        Returns {normalized_name: (lowest, highest)}.
        """
        out: dict[str, tuple[float, float]] = {}
        for d in self.list_dates():
            snap = self._load(self._path(d))
            if not snap:
                continue
            for name, v in snap.items():
                if v.superflex_value is None:
                    continue
                val = float(v.superflex_value)
                lo, hi = out.get(name, (val, val))
                out[name] = (min(lo, val), max(hi, val))
        return out

    def match(
        self, trade_date: date, cutoff: date
    ) -> tuple[dict[str, KTCValue] | None, date | None, bool]:
        """Snapshot to value a trade made on trade_date.

        1. latest snapshot with date <= trade_date  -> (snap, date, approx=False)
        2. else if trade_date >= cutoff             -> earliest snapshot, approx=True
        3. else                                     -> (None, None, False)
        A snapshot that fails to load is treated as absent.
        """
        dates = self.list_dates()
        if not dates:
            return (None, None, False)
        before = [d for d in dates if d <= trade_date]
        if before:
            d = max(before)
            snap = self._load(self._path(d))
            return (snap, d, False) if snap is not None else (None, None, False)
        if trade_date >= cutoff:
            d = min(dates)
            snap = self._load(self._path(d))
            return (snap, d, True) if snap is not None else (None, None, False)
        return (None, None, False)
