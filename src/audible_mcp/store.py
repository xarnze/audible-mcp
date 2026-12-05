import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from .auth import OperationError
from .models import Book, HistoryEvent, utc_now

MIGRATIONS = (
    (
        "CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        """CREATE TABLE library (
            asin TEXT PRIMARY KEY, book TEXT NOT NULL, baseline TEXT NOT NULL,
            active INTEGER NOT NULL, missing_count INTEGER NOT NULL DEFAULT 0
        )""",
        "CREATE TABLE wishlist (asin TEXT PRIMARY KEY, book TEXT NOT NULL)",
        """CREATE TABLE history (
            id INTEGER PRIMARY KEY, fingerprint TEXT UNIQUE, asin TEXT, at TEXT NOT NULL,
            kind TEXT NOT NULL, source TEXT NOT NULL, confidence TEXT NOT NULL,
            evidence TEXT NOT NULL
        )""",
        "CREATE INDEX history_at ON history (at DESC, id DESC)",
        "CREATE INDEX history_asin ON history (asin, at DESC, id DESC)",
        """CREATE TABLE catalogue_cache (
            key TEXT PRIMARY KEY, at TEXT NOT NULL, books TEXT NOT NULL
        )""",
    ),
    ("CREATE INDEX history_source ON history (source, kind, at DESC)",),
)
PROGRESS_FIELDS = ("is_finished", "percent_complete", "position_ms")


def state_get(db: sqlite3.Connection, key: str, default=None):
    row = db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def state_set(db: sqlite3.Connection, key: str, value) -> None:
    db.execute(
        "INSERT INTO state VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value)),
    )


def insert_event(db: sqlite3.Connection, event: HistoryEvent, fingerprint: str | None = None):
    return db.execute(
        """INSERT INTO history (fingerprint,asin,at,kind,source,confidence,evidence)
           VALUES (?,?,?,?,?,?,?) ON CONFLICT(fingerprint) DO NOTHING""",
        (
            fingerprint,
            event.asin,
            event.at,
            event.kind,
            event.source,
            event.confidence,
            json.dumps(event.evidence),
        ),
    ).rowcount


def progress_events(book: Book, prior: dict, at: str) -> tuple[dict, list[HistoryEvent]]:
    current = {field: getattr(book, field) for field in PROGRESS_FIELDS}
    updates = {field: value for field, value in current.items() if value is not None}
    previous_at = prior.get("upstream_playback_at")
    if previous_at and book.upstream_playback_at and book.upstream_playback_at < previous_at:
        updates.pop("position_ms", None)
        book.position_ms = book.position_source = book.upstream_playback_at = None
    changes = {field: value for field, value in updates.items() if prior.get(field) != value}
    baseline = prior | updates
    if "is_finished" in updates:
        baseline["finished_source"] = book.finished_source
    if book.upstream_playback_at:
        baseline["upstream_playback_at"] = book.upstream_playback_at
    if "position_ms" in updates:
        baseline["position_source"] = book.position_source
    if not changes:
        return baseline, []
    events = []

    def event(kind: str, evidence: dict, *, inferred: bool = False):
        events.append(
            HistoryEvent(
                asin=book.asin,
                at=at,
                kind=kind,
                source="derived_signal" if inferred else "local_observation",
                confidence="tentative" if inferred else "observed",
                evidence=evidence,
            )
        )

    event(
        "progress_snapshot",
        {
            "previous": {field: prior.get(field) for field in changes},
            "observed": updates,
            "finished_source": book.finished_source,
            "position_source": book.position_source,
            "upstream_playback_at": book.upstream_playback_at,
        },
    )
    before_position, after_position = prior.get("position_ms"), updates.get("position_ms")
    if prior.get("position_source") != book.position_source:
        after_position = None
    before_percent, after_percent = prior.get("percent_complete"), updates.get("percent_complete")
    had_progress = (before_position or 0) > 0 or (before_percent or 0) > 0
    has_progress = (after_position or 0) > 0 or (after_percent or 0) > 0
    if (
        (before_position == 0 or before_percent == 0)
        and not had_progress
        and has_progress
        and prior.get("is_finished") is False
    ):
        event("listening_started", {"basis": "previous_zero_then_positive_progress"}, inferred=True)
    if "is_finished" in changes:
        before = (
            prior.get("is_finished")
            if prior.get("finished_source") == book.finished_source
            else None
        )
        if updates["is_finished"]:
            event(
                "marked_finished" if before is False else "finished_first_observed",
                {"previous": before, "field_source": book.finished_source},
            )
        elif before is True:
            event("finished_status_removed", {"field_source": book.finished_source})
    if before_position is not None and after_position is not None:
        position_evidence = {"from_ms": before_position, "to_ms": after_position}
        if after_position > before_position:
            event("playback_position_advanced", position_evidence)
        elif after_position == 0 and before_position > 0:
            event("playback_position_reset", position_evidence)
    if prior.get("is_finished") is True and (
        (
            before_position is not None
            and before_position - (after_position or 0) > 300_000
            and after_position is not None
            and after_position < before_position * 0.25
        )
        or (
            before_percent is not None
            and before_percent >= 90
            and after_percent is not None
            and after_percent < 20
        )
    ):
        event(
            "potential_relistening",
            {
                "basis": "previously_finished_with_large_backward_progress_change",
                "alternative": "seek, reset or delayed device sync",
            },
            inferred=True,
        )
    return baseline, events


class Store:
    def __init__(self, path: Path, marketplace: str):
        self.path = path
        self.marketplace = marketplace

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    def initialize(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > len(MIGRATIONS):
                raise OperationError("database_schema_too_new")
            for index in range(version, len(MIGRATIONS)):
                for statement in MIGRATIONS[index]:
                    db.execute(statement)
                db.execute(f"PRAGMA user_version={index + 1}")
            installed = state_get(db, "marketplace")
            if installed and installed != self.marketplace:
                raise OperationError("database_marketplace_mismatch")
            state_set(db, "marketplace", self.marketplace)

    def bind_account(self, key: str) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = state_get(db, "account")
            if old is None:
                state_set(db, "account", key)
            elif old != key:
                raise OperationError("database_account_mismatch")

    def state(self, key: str, default=None):
        with self.connect() as db:
            return state_get(db, key, default)

    def set_state(self, key: str, value) -> None:
        with self.connect() as db:
            state_set(db, key, value)

    def books(self, *, wishlist: bool = False) -> list[Book]:
        with self.connect() as db:
            query = (
                "SELECT book FROM wishlist" if wishlist else "SELECT book FROM library WHERE active"
            )
            return [Book.model_validate_json(row[0]) for row in db.execute(query)]

    def book(self, asin: str) -> tuple[Book | None, bool | None]:
        with self.connect() as db:
            row = db.execute("SELECT book,active FROM library WHERE asin=?", (asin,)).fetchone()
            if row:
                return Book.model_validate_json(row[0]), bool(row[1])
            row = db.execute("SELECT book FROM wishlist WHERE asin=?", (asin,)).fetchone()
            return (Book.model_validate_json(row[0]), None) if row else (None, None)

    def _library(
        self,
        db: sqlite3.Connection,
        books: list[Book],
        reconcile: bool,
        inventory: list[Book] | None,
        at: str,
    ) -> None:
        old = {row["asin"]: row for row in db.execute("SELECT * FROM library")}
        first = state_get(db, "library_at") is None
        wishlist_asins = {book.asin for book in inventory} if inventory is not None else None
        for book in books:
            previous = old.pop(book.asin, None)
            prior = json.loads(previous["baseline"]) if previous else {}
            baseline, events = progress_events(book, prior, at)
            if previous:
                old_book = Book.model_validate_json(previous["book"])
                book.last_observed_activity_at = old_book.last_observed_activity_at
            if any(
                event.kind
                in {
                    "listening_started",
                    "playback_position_advanced",
                    "playback_position_reset",
                    "marked_finished",
                    "finished_status_removed",
                }
                for event in events
            ) or (
                events
                and previous
                and any(
                    field in prior and field in baseline and prior[field] != baseline[field]
                    for field in ("percent_complete", "position_ms")
                )
            ):
                book.last_observed_activity_at = at
            if wishlist_asins is not None:
                book.wishlist = book.asin in wishlist_asins
            if not first and (previous is None or not previous["active"]):
                events.append(self._inventory_event(book.asin, at, "library_added"))
            db.execute(
                """INSERT INTO library (asin,book,baseline,active,missing_count) VALUES (?,?,?,1,0)
                   ON CONFLICT(asin) DO UPDATE SET book=excluded.book,baseline=excluded.baseline,
                   active=1,missing_count=0""",
                (book.asin, book.model_dump_json(), json.dumps(baseline)),
            )
            for event in events:
                insert_event(db, event)
        for asin, row in old.items():
            if not row["active"]:
                continue
            misses = row["missing_count"] + 1 if reconcile else 0
            db.execute(
                "UPDATE library SET missing_count=?,active=? WHERE asin=?",
                (misses, misses < 2, asin),
            )
            if misses == 2:
                insert_event(db, self._inventory_event(asin, at, "library_removed"))
        state_set(db, "library_at", at)
        state_set(db, "library_count_confirmed", reconcile)

    @staticmethod
    def _inventory_event(asin: str, at: str, kind: str) -> HistoryEvent:
        return HistoryEvent(
            asin=asin,
            at=at,
            kind=kind,
            source="local_observation",
            confidence="observed",
        )

    def apply_sync(
        self,
        books: list[Book],
        reconcile: bool,
        wishlist: list[Book] | None,
        stats: dict | None,
        errors: dict,
        at: str,
    ) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._library(db, books, reconcile, wishlist, at)
            if wishlist is not None:
                old = {row[0] for row in db.execute("SELECT asin FROM wishlist")}
                new = {book.asin for book in wishlist}
                if state_get(db, "wishlist_at"):
                    for kind, asins in (
                        ("wishlist_added", new - old),
                        ("wishlist_removed", old - new),
                    ):
                        for asin in sorted(asins):
                            insert_event(db, self._inventory_event(asin, at, kind))
                db.execute("DELETE FROM wishlist")
                for book in wishlist:
                    book.wishlist = True
                db.executemany(
                    "INSERT INTO wishlist VALUES (?,?)",
                    [(book.asin, book.model_dump_json()) for book in wishlist],
                )
                state_set(db, "wishlist_at", at)
            if stats is not None:
                prev = state_get(db, "stats", {})
                for family in ("daily", "monthly", "lifetime"):
                    key = f"{family}_duration_ms"
                    value = stats[key]
                    if value is not None and value != {}:
                        prev[key] = value
                        prev[f"{family}_at"] = at
                state_set(db, "stats", prev)
            state_set(
                db,
                "last_library_coverage",
                {
                    "positions": sum(book.position_ms is not None for book in books),
                    "percent_complete": sum(book.percent_complete is not None for book in books),
                    "finished_flag": sum(book.is_finished is not None for book in books),
                    "personal_rating": sum(book.personal_rating is not None for book in books),
                },
            )
            state_set(db, "last_sync", {"attempt_at": at, "errors": errors})

    def history(
        self,
        *,
        asin=None,
        source=None,
        start=None,
        end=None,
        start_day=None,
        end_day=None,
        kinds=None,
        limit=20,
        offset=0,
    ) -> dict:
        conditions, values = [], []
        for column, comparison, value in (
            ("asin", "=", asin),
            ("source", "=", source),
        ):
            if value is not None:
                conditions.append(f"{column} {comparison} ?")
                values.append(value)
        day_only = "coalesce(json_extract(evidence,'$.time_precision')='day',0)"
        for comparison, bound, day in ((">=", start, start_day), ("<", end, end_day)):
            if bound and day:
                conditions.append(
                    f"((at {comparison} ? AND NOT {day_only}) OR "
                    f"({day_only} AND substr(at,1,10) {comparison} ?))"
                )
                values.extend((bound, day.isoformat()))
            elif bound:
                conditions.append(f"at {comparison} ?")
                values.append(bound)
        if kinds:
            conditions.append("kind IN (" + ",".join("?" for _ in kinds) + ")")
            values.extend(kinds)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        with self.connect() as db:
            rows = db.execute(
                f"""SELECT asin,at,kind,source,confidence,evidence FROM history {where}
                    ORDER BY at DESC,id DESC LIMIT ? OFFSET ?""",
                (*values, limit + 1, offset),
            ).fetchall()
        return {
            "items": [
                dict(row) | {"evidence": json.loads(row["evidence"])} for row in rows[:limit]
            ],
            "next_offset": offset + limit if len(rows) > limit else None,
        }

    def import_coverage(self) -> dict:
        with self.connect() as db:
            rows = db.execute(
                """SELECT kind,count(*) count,min(at) from_utc,max(at) through_utc
                   FROM history WHERE source='audible_export' GROUP BY kind"""
            )
            return {row["kind"]: dict(row) for row in rows}

    def observed_completion_dates(self) -> dict[str, str]:
        with self.connect() as db:
            rows = db.execute(
                """SELECT asin,max(at) FROM history WHERE kind='marked_finished' GROUP BY asin"""
            )
            return {row[0]: row[1] for row in rows}

    def imported_listening_asins(self) -> set[str]:
        with self.connect() as db:
            return {
                row[0]
                for row in db.execute(
                    """SELECT DISTINCT asin FROM history WHERE kind='export_listening'
                       AND json_extract(evidence,'$.audio_type')='FullTitle'
                       AND json_extract(evidence,'$.duration_ms')>0 AND asin IS NOT NULL"""
                )
            }

    def cache_get(self, key: str) -> tuple[str, list[Book]] | None:
        with self.connect() as db:
            row = db.execute("SELECT at,books FROM catalogue_cache WHERE key=?", (key,)).fetchone()
        if row is None:
            return None
        return row["at"], [Book.model_validate(book) for book in json.loads(row["books"])]

    def cache_set(self, key: str, books: list[Book]) -> str:
        at = utc_now()
        with self.connect() as db:
            db.execute(
                """INSERT INTO catalogue_cache VALUES (?,?,?)
                   ON CONFLICT(key) DO UPDATE SET at=excluded.at,books=excluded.books""",
                (key, at, json.dumps([book.model_dump(mode="json") for book in books])),
            )
            db.execute(
                """DELETE FROM catalogue_cache WHERE key IN
                   (SELECT key FROM catalogue_cache ORDER BY at DESC,key LIMIT -1 OFFSET 256)"""
            )
        return at
