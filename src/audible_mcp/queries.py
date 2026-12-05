from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from statistics import median
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict

from .config import Settings
from .models import Book, Ownership, Status, Text
from .store import Store

ACTIVITY_KINDS = (
    "listening_started",
    "playback_position_advanced",
    "playback_position_reset",
    "marked_finished",
    "finished_first_observed",
    "finished_status_removed",
    "library_added",
    "library_removed",
    "wishlist_added",
    "wishlist_removed",
    "potential_relistening",
    "export_listening",
    "export_order",
)


def freshness(at: str | None, maximum_age: int) -> dict:
    return {
        "as_of_utc": at,
        "stale": (datetime.now(UTC) - datetime.fromisoformat(at)).total_seconds() > maximum_age
        if at
        else None,
    }


def matches(needle: str | None, values) -> bool:
    return needle is None or any(needle.casefold() in value.casefold() for value in values if value)


class LibraryFilters(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    author: Text | None = None
    narrator: Text | None = None
    series: Text | None = None
    genre: Text | None = None
    status: Status | None = None
    ownership: Ownership | None = None
    language: Text | None = None
    added_from: date | None = None
    added_through: date | None = None

    def includes(self, book: Book, zone: ZoneInfo) -> bool:
        if self.added_from or self.added_through:
            if not book.date_added:
                return False
            added = datetime.fromisoformat(book.date_added).astimezone(zone).date()
            if (self.added_from and added < self.added_from) or (
                self.added_through and added > self.added_through
            ):
                return False
        return (
            matches(self.author, book.authors or [])
            and matches(self.narrator, book.narrators or [])
            and matches(self.series, (series.title for series in book.series or []))
            and matches(self.genre, book.genres or [])
            and (self.status is None or self.status == book.listening_status)
            and (self.ownership is None or self.ownership == book.ownership)
            and (
                self.language is None
                or self.language.casefold() == (book.language or "").casefold()
            )
        )


class Queries:
    def __init__(self, settings: Settings, store: Store):
        self.settings = settings
        self.store = store
        self.zone = ZoneInfo(settings.default_timezone)

    def inventory_state(self, key: str = "library_at") -> dict:
        state = freshness(self.store.state(key), self.settings.audible_sync_interval_seconds * 2)
        return state | {"available": state["as_of_utc"] is not None, "source": "audible_cache"}

    def sync_status(self) -> dict:
        with self.store.connect() as db:
            count = db.execute("SELECT count(*) FROM library WHERE active").fetchone()[0]
        library = self.inventory_state()
        return {
            "marketplace": self.settings.audible_marketplace,
            "timezone": self.settings.default_timezone,
            "library": library
            | {
                "size": count if library["available"] else None,
                "count_confirmed": self.store.state("library_count_confirmed"),
                "last_scan_field_coverage": self.store.state("last_library_coverage"),
            },
            "wishlist": self.inventory_state("wishlist_at"),
            "last_attempt": self.store.state("last_sync"),
            "import_coverage": self.store.import_coverage(),
        }

    def library_page(
        self,
        limit: int,
        offset: int,
        detailed: bool,
        *,
        filters: LibraryFilters | None = None,
        search: str | None = None,
        sort: str = "title",
        wishlist: bool = False,
        completed: bool = False,
        only_explicit_unfinished: bool = False,
    ) -> dict:
        imported = (
            self.store.imported_listening_asins()
            if filters and filters.status == "unstarted"
            else set()
        )
        books = [
            book
            for book in self.store.books(wishlist=wishlist)
            if (filters is None or filters.includes(book, self.zone))
            and book.asin not in imported
            and (not only_explicit_unfinished or book.is_finished is False)
            and matches(
                search,
                [
                    book.asin,
                    book.title,
                    *(book.authors or []),
                    *(book.narrators or []),
                    *(s.title for s in book.series or []),
                ],
            )
        ]
        books.sort(key=lambda book: ((book.title or "").casefold(), book.asin))
        if sort == "recently_added":
            books.sort(key=lambda book: book.date_added or "", reverse=True)
        elif sort == "recent_activity":
            books.sort(key=lambda book: book.last_observed_activity_at or "", reverse=True)
        elif sort == "duration":
            books.sort(key=lambda book: (book.duration_minutes is None, book.duration_minutes or 0))
        if completed:
            observed = self.store.observed_completion_dates()
            books.sort(key=lambda book: observed.get(book.asin, ""), reverse=True)
        result = []
        for book in books[offset : offset + limit]:
            data = book.render(detailed)
            if completed:
                data["last_finished_transition_observed_at"] = observed.get(book.asin)
                events = self.store.history(
                    asin=book.asin,
                    kinds=("marked_finished", "finished_first_observed", "finished_status_removed"),
                    limit=3,
                )
                data["completion_observations"] = events["items"]
            result.append(data)
        return self.inventory_state("wishlist_at" if wishlist else "library_at") | {
            "items": result,
            "total_matches": len(books),
            "next_offset": offset + limit if offset + limit < len(books) else None,
            **(
                {"sort_basis": "observed_finish_transitions; unknown dates last"}
                if completed
                else {}
            ),
        }

    def _day_start(self, day: date | None) -> str | None:
        if day is None:
            return None
        return (
            datetime.combine(day, time.min, self.zone)
            .astimezone(UTC)
            .isoformat(timespec="microseconds")
        )

    def history(self, *, start_date=None, before_date=None, **params) -> dict:
        response = self.store.history(
            start=self._day_start(start_date),
            end=self._day_start(before_date),
            start_day=start_date,
            end_day=before_date,
            **params,
        )
        for event in response["items"]:
            if event["evidence"].get("time_precision") == "day":
                event["reported_date"] = event.pop("at")[:10]
            else:
                event["at_local"] = (
                    datetime.fromisoformat(event["at"]).astimezone(self.zone).isoformat()
                )
        return response | {
            "timezone": self.settings.default_timezone,
            "limitation": "Observed changes are not listening sessions or listening durations.",
        }

    def stats(self) -> dict:
        upstream = self.store.state("stats", {})
        today = datetime.now(self.zone).date()
        daily = upstream.get("daily_duration_ms", {})
        weekly = []
        for week_offset in range(4):
            monday = today - timedelta(days=today.weekday() + week_offset * 7)
            dates = [
                (monday + timedelta(days=i)).isoformat()
                for i in range(7)
                if monday + timedelta(days=i) <= today
            ]
            covered = [daily[day] for day in dates if day in daily]
            weekly.append(
                {
                    "week_start": monday.isoformat(),
                    "reported_days": len(covered),
                    "requested_days_through_today": len(dates),
                    "covered_day_duration_ms": sum(covered) if covered else None,
                    "all_days_through_today_present": len(covered) == len(dates),
                }
            )
        with self.store.connect() as db:
            rows = db.execute(
                """SELECT substr(at,1,7) month,count(*) events,
                   sum(json_extract(evidence,'$.duration_ms')) duration_ms FROM history
                   WHERE kind='export_listening' AND json_extract(evidence,'$.audio_type')='FullTitle'
                   GROUP BY month ORDER BY month DESC LIMIT 12"""
            )
            imported = [dict(row) for row in rows]
        age = self.settings.audible_sync_interval_seconds * 2
        return {
            "audible_reported": {
                family: freshness(upstream.get(f"{family}_at"), age)
                | {"duration_ms": upstream.get(f"{family}_duration_ms")}
                for family in ("daily", "monthly", "lifetime")
            },
            "derived_from_audible_daily": {
                "weeks": weekly,
                "as_of_utc": upstream.get("daily_at"),
                "limitation": "Sums of returned upstream date buckets; missing days are unknown.",
            },
            "derived_from_audible_export": {
                "full_title_duration_by_reported_month": imported,
                "limitation": "Export coverage only; grouped by stored UTC or reported date. "
                "Overlapping and cross-month events are not split.",
            },
        }

    def evidence(self, limit: int, inactivity_days: int = 60) -> dict:
        books = self.store.books()
        imported = self.store.import_coverage()
        import_asins = self.store.imported_listening_asins()
        with self.store.connect() as db:
            rolling_activity = db.execute(
                """SELECT count(DISTINCT substr(at,1,10)) FROM history
                   WHERE at>=? AND kind IN ('playback_position_advanced','listening_started')""",
                ((datetime.now(UTC) - timedelta(days=30)).isoformat(),),
            ).fetchone()[0]
        progress_books = [
            b
            for b in books
            if b.listening_status in ("in_progress", "apparently_completed")
            or b.last_observed_activity_at
            or b.asin in import_asins
        ]
        finished = [b for b in books if b.is_finished is True]
        progress_asins = {book.asin for book in progress_books}
        rated = [b for b in books if b.personal_rating is not None]
        ranked: dict[str, list] = {}
        for field in ("authors", "narrators", "genres"):
            sample = defaultdict(list)
            for book in progress_books:
                for value in set(getattr(book, field) or []):
                    sample[value].append(book)
            ranked[field] = [
                {
                    "name": name,
                    "books_with_listening_evidence": len(group),
                    "explicitly_finished_among_them": sum(b.is_finished is True for b in group),
                    "examples": [representative(b) for b in group[:2]],
                }
                for name, group in sorted(
                    sample.items(), key=lambda pair: (-len(pair[1]), pair[0])
                )[:limit]
            ]
        series_sets = defaultdict(list)
        for book in books:
            for ref in book.series or []:
                series_sets[(ref.asin, ref.title)].append(book)
        series = sorted(
            [
                {
                    "series_asin": asin,
                    "series": title,
                    "library_entries": len(group),
                    "explicitly_finished": sum(book.is_finished is True for book in group),
                    "explicitly_unfinished": sum(book.is_finished is False for book in group),
                }
                for (asin, title), group in series_sets.items()
                if any(book.asin in progress_asins or book.is_finished is True for book in group)
            ],
            key=lambda item: (-item["library_entries"], item["series"] or ""),
        )
        known_finish = sum(book.is_finished is not None for book in books)
        durations = [b.duration_minutes for b in progress_books if b.duration_minutes is not None]
        recent = sorted(
            (book for book in books if book.last_observed_activity_at),
            key=lambda b: b.last_observed_activity_at,
            reverse=True,
        )
        cutoff = (datetime.now(UTC) - timedelta(days=inactivity_days)).isoformat()
        inactive = [
            b
            for b in recent
            if b.is_finished is False
            and b.listening_status == "in_progress"
            and b.last_observed_activity_at < cutoff
        ]
        return (
            self.inventory_state()
            | ranked
            | {
                "source": "derived_from_audible_cache_local_observations_and_imports",
                "coverage": {
                    "library_titles": len(books),
                    "titles_with_listening_evidence": len(progress_books),
                    "titles_with_known_finish_flag": known_finish,
                    "titles_with_rating": len(rated),
                    "history_import": imported,
                },
                "completion": {
                    "explicitly_finished": len(finished),
                    "rate_among_known_flags": round(len(finished) / known_finish, 3)
                    if known_finish
                    else None,
                    "median_duration_minutes_with_listening_evidence": median(durations)
                    if durations
                    else None,
                    "duration_sample_size": len(durations),
                },
                "series_all_cached_entries_finished": [
                    item
                    for item in series
                    if item["explicitly_finished"] == item["library_entries"]
                ][:limit],
                "series_started_with_known_unfinished_entries": [
                    item for item in series if item["explicitly_unfinished"]
                ][:limit],
                "frequency": {
                    "utc_days_with_observed_progress_activity_last_30_days": rolling_activity
                },
                "recently_active": [representative(b) for b in recent[:limit]],
                "inactive_at_least_days": inactivity_days,
                "potentially_inactive": [representative(b) for b in inactive[:limit]],
                "potential_relistening": self.history(
                    kinds=("potential_relistening",), limit=limit
                )["items"],
                "representative_finished": [
                    representative(b)
                    for b in sorted(
                        finished, key=lambda b: b.last_observed_activity_at or "", reverse=True
                    )[:limit]
                ],
                "highest_rated": [
                    representative(b)
                    for b in sorted(rated, key=lambda b: -b.personal_rating)[:limit]
                ],
                "counterevidence": {
                    "low_ratings": [representative(b) for b in rated if b.personal_rating <= 2][
                        :limit
                    ],
                    "unfinished_progress_with_inactivity": [
                        representative(b) for b in inactive[:limit]
                    ],
                },
                "limitations": [
                    "No claim about enjoyment. An explicit finished flag is not proof of playback.",
                    "Creator and genre counts are distinct active-library titles with progress evidence "
                    "or imported FullTitle records; one multi-credit title counts for each contributor.",
                    "Series coverage is limited to cached library entries; use get_series for catalogue gaps.",
                    "Inactivity is a tentative signal; a pause or stale observation is not abandonment.",
                ],
            }
        )


def representative(book: Book) -> dict:
    return {
        "asin": book.asin,
        "title": book.title,
        "authors": book.authors,
        "narrators": book.narrators,
        "series": [ref.model_dump(exclude_none=True) for ref in book.series or []],
        "listening_status": book.listening_status,
        "percent_complete": book.percent_complete,
        "last_observed_activity_at": book.last_observed_activity_at,
        "personal_rating": book.personal_rating,
    }
