import sqlite3
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from conftest import ASIN, AT

from audible_mcp.auth import OperationError, lease
from audible_mcp.models import timestamp
from audible_mcp.queries import LibraryFilters, Queries
from audible_mcp.store import MIGRATIONS, Store, progress_events
from audible_mcp.sync import synchronize


def test_migration_is_repeatable_and_refuses_newer_database(settings):
    with sqlite3.connect(settings.database_path) as db:
        for statement in MIGRATIONS[0]:
            db.execute(statement)
        db.execute("PRAGMA user_version=1")
    store = Store(settings.database_path, "uk")
    store.initialize()
    store.initialize()
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        db.execute("PRAGMA user_version=999")
    with pytest.raises(OperationError, match="database_schema_too_new"):
        store.initialize()


def test_settings_require_same_database_marketplace(store):
    with pytest.raises(OperationError, match="database_marketplace_mismatch"):
        Store(store.path, "de").initialize()


def apply(store, books, *, confirmed=True, wishlist=None, at=AT):
    store.apply_sync(books, confirmed, wishlist, None, {}, at)


def test_progress_snapshots_completion_and_relistening(store, book):
    def current(**kwargs):
        return book(finished_source="audible_mark_as_finished", **kwargs)

    apply(store, [current(position_ms=0)])
    assert [e["kind"] for e in store.history()["items"]] == ["progress_snapshot"]
    apply(store, [current(position_ms=3000, percent_complete=5)])
    assert "listening_started" in [e["kind"] for e in store.history()["items"]]
    apply(store, [current(position_ms=960000, percent_complete=100, is_finished=True)])
    size = len(store.history()["items"])
    apply(store, [current(position_ms=None, percent_complete=None, is_finished=None)])
    apply(store, [current(position_ms=960000, percent_complete=100, is_finished=True)])
    assert len(store.history()["items"]) == size
    apply(store, [current(position_ms=0, percent_complete=0, is_finished=False)])
    events = store.history()["items"]
    assert events[0]["kind"] == "potential_relistening"
    assert events[0]["confidence"] == "tentative" and events[0]["source"] == "derived_signal"
    assert {e["kind"] for e in events} >= {
        "playback_position_reset",
        "finished_status_removed",
        "marked_finished",
    }
    assert store.books()[0].listening_status == "unknown"


def test_position_timestamps_reject_stale_device_update(book):
    old_at = timestamp("2025-04-11T03:00:00+02:00")
    older_at = timestamp("2025-04-11T00:00:00Z")
    assert timestamp("2025-01-01") is None
    assert timestamp("2025-01-01T10:00:00") is None
    assert old_at == "2025-04-11T01:00:00.000000+00:00"
    original = book(position_ms=750, upstream_playback_at=old_at)
    prior, _ = progress_events(original, {}, AT)
    older = book(position_ms=1000, upstream_playback_at=older_at)
    baseline, events = progress_events(older, prior, AT)
    assert baseline["position_ms"] == 750 and older.position_ms is None and not events


async def test_partial_sync_preserves_inventory_and_stats(settings, store, book):
    stats = {
        "daily_duration_ms": {"2026-01-10": 0},
        "monthly_duration_ms": {},
        "lifetime_duration_ms": 450,
    }
    api = SimpleNamespace(
        library=AsyncMock(
            side_effect=[
                ([book()], True),
                OperationError("incomplete_inventory"),
                ([], False),
                ([], True),
                ([], False),
                ([], True),
                ([], True),
            ]
        ),
        wishlist=AsyncMock(side_effect=[[], *[OperationError("upstream_http_404")] * 7]),
        stats=AsyncMock(side_effect=[stats, *[OperationError("statistics_unavailable")] * 7]),
        positions=AsyncMock(return_value={ASIN: (1200, None)}),
        finished=AsyncMock(return_value={ASIN: True}),
    )
    await synchronize(api, store)
    initial = store.state("library_at")
    cached = store.books()[0]
    assert cached.is_finished is True and cached.position_ms == 1200
    result = await synchronize(api, store)
    assert result["errors"] == {"library": "incomplete_inventory"}
    assert store.state("library_at") == initial
    for _ in range(4):
        await synchronize(api, store)
        assert len(store.books()) == 1
    await synchronize(api, store)
    assert not store.books()
    assert store.book(ASIN)[1] is False
    assert store.state("stats")["lifetime_duration_ms"] == 450
    assert [e["kind"] for e in store.history()["items"]].count("library_removed") == 1


async def test_sync_lock_excludes_another_runner(store):
    from pathlib import Path

    with lease(Path(f"{store.path}.sync.lockfile")):
        with pytest.raises(OperationError, match="operation_in_progress"):
            await synchronize(None, store)


def test_wishlist_dedup_and_library_filters(settings, store, book):
    item = book(date_added=timestamp("2025-07-01T23:30:00Z"), language="english")
    wish = book("B000TEST02")
    apply(store, [item], wishlist=[])
    apply(store, [item], wishlist=[wish])
    apply(store, [item], wishlist=[wish])
    apply(store, [item], wishlist=[])
    events = store.history(kinds=("wishlist_added", "wishlist_removed"))
    assert [e["kind"] for e in events["items"]] == ["wishlist_removed", "wishlist_added"]
    query = Queries(settings, store)
    filters = LibraryFilters(
        author="test",
        added_from=date(2025, 7, 2),
        language="ENGLISH",
        status="unstarted",
        ownership="purchased",
    )
    assert query.library_page(10, 0, False, filters=filters)["total_matches"] == 1
    assert query.library_page(10, 0, False)["stale"] is True
