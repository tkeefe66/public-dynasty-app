"""FantasyCalc prices are saved daily and can be read back by player and pick."""
from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app.services.grader_io as mod
from app.services.grader_io import pull_supporting_data, resolve_ktc_to_player_id
from app.services.ktc_snapshot_store import KtcSnapshotStore
from sleeper_dynasty.api.ktc import build_pick_value_table
from sleeper_dynasty.models.player import KTCValue

PLAYERS = {"p1": {"full_name": "A.J. Example Jr.", "position": "WR"}}
PRICES = {"p1": {"superflex": 7000, "one_qb": 6000}}
PICK = {"pick:2028 1st": {"superflex": 4100, "one_qb": 4000}}
KTC = {"aj example": KTCValue(name="A.J. Example Jr.", normalized_name="aj example",
                             position="WR", superflex_value=9000, one_qb_value=8900)}


async def _refresh(monkeypatch, store, *, prices, ktc=None, chain=()):
    monkeypatch.setattr(mod, "fetch_ktc_values", AsyncMock(return_value=ktc or {}))
    monkeypatch.setattr(mod, "fetch_fantasycalc_values", AsyncMock(return_value=prices))
    monkeypatch.setattr(mod, "is_redraft_chain", lambda _chain: chain == "redraft")
    return await pull_supporting_data(
        SimpleNamespace(get_nfl_state=AsyncMock(return_value={})), [],
        players=PLAYERS, snapshot_store=store)


@pytest.mark.asyncio
@pytest.mark.parametrize("ktc", [None, KTC])
async def test_dynasty_prices_are_saved_apart_and_read_back(tmp_path, monkeypatch, ktc):
    store = KtcSnapshotStore(tmp_path)
    await _refresh(monkeypatch, store, prices=PRICES | PICK, ktc=ktc)

    saved = KtcSnapshotStore(tmp_path, source="fantasycalc")
    snap, day, approx = saved.match(date.today(), date.today())
    assert day == date.today() and not approx
    assert resolve_ktc_to_player_id(snap, PLAYERS)["p1"].superflex_value == 7000
    assert build_pick_value_table(snap)[(2028, 1)].superflex_value == 4100
    # The history that grades trades holds KeepTradeCut's scale only.
    assert len(store.list_dates()) == (1 if ktc else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("chain,source", [("", "fantasycalc"), ("redraft", "redraft")])
async def test_half_a_price_list_does_not_take_the_day(tmp_path, monkeypatch, chain, source):
    """The two formats are separate requests; one failing leaves the other's prices."""
    store = KtcSnapshotStore(tmp_path, source="redraft" if chain else "dynasty")
    saved = KtcSnapshotStore(tmp_path, source=source)
    await _refresh(monkeypatch, store, prices={"p1": {"one_qb": 6000}}, chain=chain)
    assert saved.list_dates() == []
    await _refresh(monkeypatch, store, prices=PRICES, chain=chain)  # the next refresh
    assert saved.list_dates() == [date.today()]


@pytest.mark.asyncio
async def test_a_failed_save_does_not_fail_the_refresh(tmp_path, monkeypatch):
    def _full(self, *_):
        raise OSError("no space left on device")
    monkeypatch.setattr(KtcSnapshotStore, "capture", _full)
    out = await _refresh(monkeypatch, KtcSnapshotStore(tmp_path), prices=PRICES)
    assert out["ktc_by_player_id"]["p1"].superflex_value == 7000


@pytest.mark.asyncio
async def test_redraft_prices_read_back_by_name(tmp_path, monkeypatch):
    store = KtcSnapshotStore(tmp_path, source="redraft")
    out = await _refresh(monkeypatch, store, prices=PRICES, chain="redraft")
    snap, _, _ = store.match(date.today(), date.today())
    assert resolve_ktc_to_player_id(snap, PLAYERS)["p1"].superflex_value == 7000
    # Draft pages look up a player's saved high and low by this name.
    assert store.value_extremes()[out["ktc_by_player_id"]["p1"].normalized_name] == (7000, 7000)
    assert not (tmp_path / "snapshots-fantasycalc").exists()


@pytest.mark.asyncio
async def test_dynasty_fill_does_not_match_the_other_sources_highs_and_lows(tmp_path, monkeypatch):
    store = KtcSnapshotStore(tmp_path)
    store.capture(KTC, date(2026, 6, 1))
    out = await _refresh(monkeypatch, store, prices=PRICES)
    assert out["ktc_by_player_id"]["p1"].normalized_name not in store.value_extremes()


def test_redraft_files_saved_before_the_name_fix_still_match(tmp_path):
    store = KtcSnapshotStore(tmp_path, source="redraft")
    old = KTCValue(name="A.J. Example Jr.", normalized_name="A.J. Example Jr.",
                   position="WR", superflex_value=5000)
    (store.dir / "ktc_2026-12-01.json").write_text(json.dumps([old.to_dict()]))
    snap, _, _ = store.match(date(2026, 12, 2), date(2026, 5, 1))
    assert resolve_ktc_to_player_id(snap, PLAYERS)["p1"].superflex_value == 5000
