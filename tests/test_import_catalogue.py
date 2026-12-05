from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile, ZipInfo

import pytest
from conftest import ASIN, AT

from audible_mcp.auth import OperationError
from audible_mcp.catalogue import Catalogue, CatalogueFilters
from audible_mcp.importer import import_history
from audible_mcp.models import SeriesRef
from audible_mcp.queries import Queries

LISTENING = (
    "Start Date,End Date,Event Duration Milliseconds,Start Position Milliseconds,"
    "End Position Milliseconds,Product Name,ASIN,Audio Type"
)
ROW = f"2024-01-02,2024-01-02,600000,0,600000,Test Title Part 1,{ASIN},FullTitle"
LEGACY_PATH = "Audible.Listening/Account Holder/Listening.csv"


def test_import_formats_provenance_privacy_dry_run_and_repeat(store, tmp_path):
    path = tmp_path / "history.zip"
    with ZipFile(path, "w") as file:
        file.writestr(LEGACY_PATH, f"{LISTENING}\n{ROW}\n{ROW.replace('Part 1', 'Part 2')}\n")
        file.writestr("Audible.Listening/Kids Profile 1/Listening.csv", f"{LISTENING}\n{ROW}\n")
        file.writestr(
            "Audible.PurchaseHistory/History.csv",
            f"Order Place Date,Order ID,ASIN,Status\n2023-12-09,private-order,{ASIN},Delivered\n",
        )
        file.writestr(
            "Your Audible Library & Listening/Library.csv",
            f"ASIN,Last Updated,Is Finished,Marketplace\n{ASIN},2024-02-01,Yes,www.audible.co.uk\n"
            f"{ASIN},2024-02-02,No,www.audible.com\n",
        )
        file.writestr(
            "Audible.PlaybackMetrics/Playback.csv",
            f"Time,ASIN,Playback State,Operating System\n2024-03-01T08:00:00Z,{ASIN},PLAY,private-device\n",
        )
        file.writestr("Amazon/Orders.csv", "unrelated personal information")
    dry = import_history(path, store, dry_run=True)
    assert dry["rows"] == 6 and dry["duplicates"] == 1 and not store.history()["items"]
    actual = import_history(path, store)
    assert actual["inserted"] == 4 and actual["skipped"] == 1
    assert import_history(path, store)["duplicates"] == 5
    history = store.history(source="audible_export")
    assert {e["kind"] for e in history["items"]} == {
        "export_playback_metric",
        "export_library_status",
        "export_listening",
        "export_order",
    }
    assert all(e["confidence"] == "reported" for e in history["items"])
    assert "private" not in repr(history)
    assert len(store.import_coverage()) == 4


@pytest.mark.parametrize("name", ["../evil", "/absolute", "C:/file", "x\\y"])
def test_import_rejects_archive_traversal(store, tmp_path, name):
    path = tmp_path / "unsafe.zip"
    with ZipFile(path, "w") as file:
        file.writestr(name, "unexpected")
    with pytest.raises(OperationError, match="unsafe_archive_member"):
        import_history(path, store)


def test_import_symlink_and_malformed_csv_roll_back(store, tmp_path, monkeypatch):
    path = tmp_path / "malformed.zip"
    with ZipFile(path, "w") as file:
        file.writestr(LEGACY_PATH, f"{LISTENING}\n{ROW}\nmalformed\n")
    with pytest.raises(OperationError, match="malformed_csv_row"):
        import_history(path, store)
    assert not store.history()["items"]
    with ZipFile(path, "w") as file:
        link = ZipInfo("symlink")
        link.create_system = 3
        link.external_attr = 0o120777 << 16
        file.writestr(link, "/outside")
    with pytest.raises(OperationError, match="unsafe_archive_member"):
        import_history(path, store)
    monkeypatch.setattr("audible_mcp.importer.MAX_ARCHIVE", 3)
    with pytest.raises(OperationError, match="archive_too_large"):
        import_history(path, store)
    assert not Path(tmp_path / "outside").exists()


async def test_catalogue_local_filters_exclusion_and_stale_fallback(settings, store, book):
    owned = book(audible_plus=True, language="english")
    novel = book(
        "B000TEST02", audible_plus=True, language="english", rating=4.5, duration_minutes=342
    )
    unknown = book(
        "B000TEST03", audible_plus=None, language="english", rating=4.5, duration_minutes=232
    )
    store.apply_sync([owned], True, None, None, {}, AT)
    api = SimpleNamespace(
        search=AsyncMock(side_effect=[[owned, novel, unknown], OperationError("upstream_network")])
    )
    cat = Catalogue(settings, store, api, Queries(settings, store))
    filters = CatalogueFilters(
        author="Mock", audible_plus=True, language="ENGLISH", min_rating=4, exclude_library=True
    )
    fresh = await cat.search(filters, 1, 10, 0, False)
    assert [item["asin"] for item in fresh["items"]] == [novel.asin]
    assert "audible_plus" in fresh["filters_with_unknown_values_excluded"]
    assert api.search.await_args.kwargs == {"page": 1, "author": "Mock"}
    assert (await cat.search(filters, 1, 10, 0, False))["source"] == "audible_catalogue_cache"
    with store.connect() as db:
        db.execute("UPDATE catalogue_cache SET at=?", (AT,))
    stale = await cat.search(filters, 1, 10, 0, False)
    assert (
        stale["stale"] and stale["error"] == "upstream_network" and stale["items"] == fresh["items"]
    )


async def test_series_uses_parent_sequence_and_cached_status(settings, store, book):
    series = "B000SERIES"
    owned = book(is_finished=True, series=[SeriesRef(asin=series, title="Saga", sequence="2")])
    missing = book("B000TEST02")
    parent = book(
        series,
        title="Saga",
        series_children=[
            SeriesRef(asin=missing.asin, sequence="10"),
            SeriesRef(asin=owned.asin, sequence="2"),
        ],
    )
    store.apply_sync([owned], True, None, None, {}, AT)
    api = SimpleNamespace(
        product=AsyncMock(return_value=[parent]),
        products=AsyncMock(return_value=[missing, owned.model_copy()]),
    )
    cat = Catalogue(settings, store, api, Queries(settings, store))
    result = await cat.series(None, series, None, 10, 0, False)
    assert [item["sequence"] for item in result["items"]] == ["2", "10"]
    assert result["items"][0]["cached_is_finished"] is True
    assert result["items"][1]["in_cached_library"] is False
    assert result["items"][1]["listening_status"] == "unknown"


def test_catalogue_bounds_and_release_dates(book):
    filters = CatalogueFilters(
        released_from=date(2026, 1, 30), min_duration_minutes=60, max_duration_minutes=120
    )
    assert filters.upstream()["products_sort_by"] == "-ReleaseDate"
    result = filters.local_checks(book(release_date=date(2026, 2, 1), duration_minutes=80))
    assert all(result.values())
    assert filters.local_checks(book())["released_from"] is None


async def test_discover_deduplicates_and_explains_candidates(settings, store, book):
    owned = book(position_ms=1000, personal_rating=4)
    seed = book("B000TEST02")
    recommended = book("B000TEST03", audible_plus=True)
    unverified = book("B000TEST04")
    store.apply_sync([owned], True, None, None, {}, AT)
    api = SimpleNamespace(
        search=AsyncMock(return_value=[owned, recommended, seed]),
        similar=AsyncMock(return_value=[seed, recommended, unverified]),
    )
    cat = Catalogue(settings, store, api, Queries(settings, store))
    result = await cat.discover(
        keyword="Test keyword",
        seed_asins=[seed.asin, seed.asin],
        use_library_evidence=True,
        exclude_library=True,
        audible_plus=True,
        limit=5,
        detailed=False,
    )
    assert [item["book"]["asin"] for item in result["items"]] == [recommended.asin]
    assert {entry["type"] for entry in result["items"][0]["evidence"]} == {
        "requested_keyword",
        "audible_related_to_seed",
        "search_for_observed_author",
    }
    assert api.similar.await_count == 1


def test_day_only_history_filters_keep_export_date_in_negative_timezone(settings, store, tmp_path):
    path = tmp_path / "history.zip"
    with ZipFile(path, "w") as file:
        file.writestr(LEGACY_PATH, f"{LISTENING}\n{ROW}\n")
    import_history(path, store)
    local = Queries(settings.model_copy(update={"default_timezone": "America/Los_Angeles"}), store)
    timeline = local.history(start_date=date(2024, 1, 2), before_date=date(2024, 1, 3))
    assert timeline["items"][0]["reported_date"] == "2024-01-02"
    assert "at" not in timeline["items"][0] and "at_local" not in timeline["items"][0]
    assert not local.history(before_date=date(2024, 1, 2))["items"]
