import asyncio
import hashlib
import json
import logging
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import batched
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .auth import OperationError
from .config import Settings
from .models import Book, Text
from .queries import Queries, freshness, matches
from .store import Store
from .upstream import AudibleAPI

log = logging.getLogger("audible_mcp")
Relation = Literal[
    "RawSimilarities", "ByTheSameAuthor", "ByTheSameNarrator", "InTheSameSeries", "NextInSameSeries"
]
Category = Annotated[str, StringConstraints(pattern=r"^\d{1,20}$", max_length=20)]


class CatalogueFilters(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    title: Text | None = None
    author: Text | None = None
    narrator: Text | None = None
    keyword: Text | None = None
    category_id: Category | None = None
    genre: Text | None = None
    series: Text | None = None
    language: Text | None = None
    min_duration_minutes: Annotated[int, Field(ge=0, le=100_000)] | None = None
    max_duration_minutes: Annotated[int, Field(ge=0, le=100_000)] | None = None
    released_from: date | None = None
    released_through: date | None = None
    min_rating: Annotated[float, Field(ge=0, le=5)] | None = None
    audible_plus: bool | None = None
    exclude_library: bool = False

    def upstream(self) -> dict:
        params = {
            "title": self.title,
            "author": self.author,
            "narrator": self.narrator,
            "keywords": self.keyword or self.series or self.genre,
            "category_id": self.category_id,
        }
        if self.released_from or self.released_through:
            params["products_sort_by"] = "-ReleaseDate"
        return {k: v for k, v in params.items() if v is not None}

    def local_checks(self, book: Book) -> dict:
        checks = {}
        for field, requested, actual, predicate in (
            ("language", self.language, book.language, lambda x, y: x.casefold() == y.casefold()),
            ("series", self.series, book.series, lambda x, y: matches(x, (s.title for s in y))),
            ("genre", self.genre, book.genres, lambda x, y: matches(x, y)),
            (
                "min_duration_minutes",
                self.min_duration_minutes,
                book.duration_minutes,
                lambda x, y: y >= x,
            ),
            (
                "max_duration_minutes",
                self.max_duration_minutes,
                book.duration_minutes,
                lambda x, y: y <= x,
            ),
            ("released_from", self.released_from, book.release_date, lambda x, y: y >= x),
            ("released_through", self.released_through, book.release_date, lambda x, y: y <= x),
            ("min_rating", self.min_rating, book.rating, lambda x, y: y >= x),
            ("audible_plus", self.audible_plus, book.audible_plus, lambda x, y: y == x),
        ):
            if requested is not None:
                checks[field] = predicate(requested, actual) if actual is not None else None
        return checks


class Catalogue:
    def __init__(self, settings: Settings, store: Store, api: AudibleAPI, queries: Queries):
        self.settings = settings
        self.store = store
        self.api = api
        self.queries = queries
        self.cache_locks = [asyncio.Lock() for _ in range(32)]

    async def lookup(self, operation: str, *args, **params) -> tuple[list[Book], dict]:
        key = hashlib.sha256(
            json.dumps([operation, args, params], sort_keys=True).encode()
        ).hexdigest()
        async with self.cache_locks[int(key[:4], 16) % len(self.cache_locks)]:
            cached = await asyncio.to_thread(self.store.cache_get, key)
            ttl = self.settings.catalogue_cache_ttl_seconds
            if cached and not freshness(cached[0], ttl)["stale"]:
                log.info("event=catalogue_cache operation=%s outcome=hit", operation)
                return cached[1], freshness(cached[0], ttl) | {"source": "audible_catalogue_cache"}
            try:
                books = await getattr(self.api, operation)(*args, **params)
            except OperationError as exc:
                log.info(
                    "event=catalogue_cache operation=%s outcome=%s",
                    operation,
                    "stale" if cached else "unavailable",
                )
                if cached:
                    cache_meta = freshness(cached[0], ttl)
                    return cached[1], cache_meta | {
                        "source": "audible_catalogue_cache",
                        "error": str(exc),
                    }
                return [], {
                    "source": "audible_catalogue",
                    "as_of_utc": None,
                    "stale": None,
                    "error": str(exc),
                }
            at = await asyncio.to_thread(self.store.cache_set, key, books)
            return books, {"source": "audible_catalogue_live", "as_of_utc": at, "stale": False}

    async def search(
        self, filters: CatalogueFilters, page: int, limit: int, offset: int, detailed: bool
    ) -> dict:
        books, meta = await self.lookup("search", page=page, **filters.upstream())
        library = {book.asin for book in self.store.books()} if filters.exclude_library else set()
        missing = set()
        matched = {}
        for book in books:
            checks = filters.local_checks(book)
            missing.update(field for field, applied in checks.items() if applied is None)
            if all(value is True for value in checks.values()) and book.asin not in library:
                matched.setdefault(book.asin, book)
        values = list(matched.values())
        return meta | {
            "items": [b.render(detailed) for b in values[offset : offset + limit]],
            "upstream_page": page,
            "next_offset_in_page": offset + limit if offset + limit < len(values) else None,
            "possible_next_upstream_page": page + 1 if page < 100 and books else None,
            "filters_with_unknown_values_excluded": sorted(missing),
            "filters_unavailable": ["audible_plus=false (no verified negative flag)"]
            if filters.audible_plus is False
            else [],
            "library_exclusion": self.queries.inventory_state()
            if filters.exclude_library
            else None,
            "limitation": "Local filters apply to one upstream page; catalogue scope is not exhaustive.",
        }

    async def details(self, asin: str, detailed: bool, live: bool) -> dict:
        book, active = self.store.book(asin)
        library = self.queries.inventory_state()
        result = {
            "library_item": book.render(detailed) if book and active is not None else None,
            "in_cached_library": active
            if active is not None
            else (False if library["available"] else None),
            "library_freshness": library,
            "wishlist_item": book.render(detailed) if book and active is None else None,
        }
        if live or book is None:
            titles, meta = await self.lookup("product", asin)
            result.update(
                catalogue_item=titles[0].render(detailed) if titles else None, catalogue=meta
            )
        return result

    async def series(
        self,
        series_name: str | None,
        series_asin: str | None,
        anchor_asin: str | None,
        limit: int,
        offset: int,
        detailed: bool,
    ) -> dict:
        if not any((series_name, series_asin, anchor_asin)):
            return {"error": "series_name_series_asin_or_anchor_asin_required"}
        library = {book.asin: book for book in self.store.books()}
        identity = series_name.casefold() if series_name else None

        def matching_ref(book):
            return next(
                (
                    ref
                    for ref in book.series or []
                    if (
                        ref.asin == series_asin
                        if series_asin
                        else identity and (ref.title or "").casefold() == identity
                    )
                ),
                None,
            )

        anchor_meta = None
        if anchor_asin:
            anchor = library.get(anchor_asin)
            if anchor is None or not anchor.series:
                candidates, anchor_meta = await self.lookup("product", anchor_asin)
                anchor = candidates[0] if candidates else None
            if anchor and not series_asin and not series_name:
                if len(anchor.series or []) > 1:
                    return {
                        "error": "ambiguous_anchor_series",
                        "series_choices": [ref.model_dump() for ref in anchor.series],
                    }
                if anchor.series:
                    series_asin, series_name = anchor.series[0].asin, anchor.series[0].title
                    identity = series_name.casefold() if series_name else None
        local = [book for book in library.values() if matching_ref(book)]
        anchor_asin = anchor_asin or (local[0].asin if local else None)
        if not series_name and local:
            series_name = matching_ref(local[0]).title
        remote = []
        lookups = []
        if series_asin:
            parents, meta = await self.lookup("product", series_asin)
            lookups.append(meta | {"via": "series_parent"})
            if parents:
                parent = parents[0]
                series_name = series_name or parent.title
                children = {ref.asin: ref for ref in parent.series_children or []}
                for chunk in batched(sorted(children)[:150], 25):
                    books, meta = await self.lookup("products", list(chunk))
                    lookups.append(meta | {"via": "series_parent_children"})
                    for book in books:
                        ref = children[book.asin]
                        rest = [r for r in book.series or [] if r.asin != series_asin]
                        book.series = [
                            ref.model_copy(update={"asin": series_asin, "title": series_name})
                        ]
                        book.series.extend(rest)
                        remote.append(book)
        if not remote and anchor_asin and (series_asin or identity):
            related, meta = await self.lookup("similar", anchor_asin, "InTheSameSeries")
            lookups.append(meta | {"via": "InTheSameSeries"})
            # The sims response may omit series metadata, especially for multi-series books.
            # Only use that relationship without a matching ref if the anchor has one known series.
            known_anchor = library.get(anchor_asin)
            if known_anchor is None or not known_anchor.series:
                products, anchor_meta = await self.lookup("product", anchor_asin)
                known_anchor = products[0] if products else None
            unambiguous = (
                known_anchor and len(known_anchor.series or []) == 1 and matching_ref(known_anchor)
            )
            remote.extend(
                book for book in related if matching_ref(book) or (unambiguous and not book.series)
            )
            if known_anchor and matching_ref(known_anchor):
                remote.append(known_anchor)
        if series_name and not remote:
            found, meta = await self.lookup("search", keywords=series_name)
            remote.extend(book for book in found if matching_ref(book))
            lookups.append(meta | {"via": "exact_series_metadata_match"})
        if anchor_meta:
            lookups.append(anchor_meta | {"via": "anchor_metadata"})
        combined = {book.asin: book for book in local}
        for book in remote:
            if book.asin not in combined or matching_ref(book):
                combined[book.asin] = book
        available = self.queries.inventory_state()

        def sequence_key(book):
            ref = matching_ref(book)
            match = re.match(r"^\d{1,12}(?:\.\d{1,6})?", ref.sequence or "") if ref else None
            return (not match, Decimal(match[0]) if match else 0, book.title or "", book.asin)

        items = []
        for book in sorted(combined.values(), key=sequence_key)[offset : offset + limit]:
            ref = matching_ref(book)
            owned = library.get(book.asin)
            items.append(
                book.render(detailed)
                | {
                    "sequence": ref.sequence if ref else None,
                    "in_cached_library": owned is not None if available["available"] else None,
                    "cached_ownership": owned.ownership if owned else None,
                    "cached_is_finished": owned.is_finished if owned else None,
                    "listening_status": owned.listening_status if owned else "unknown",
                    "metadata_source": "audible_library_cache"
                    if book in local
                    else "audible_catalogue",
                }
            )
        return {
            "series": series_name,
            "series_asin": series_asin,
            "anchor_asin": anchor_asin,
            "items": items,
            "known_titles": len(combined),
            "catalogue_lookups": lookups,
            "next_offset": offset + limit if offset + limit < len(combined) else None,
            "library_freshness": available,
            "limitation": "Known matches only; missing sequence sorts last. Editions may differ.",
        }

    async def releases(
        self,
        filters: CatalogueFilters,
        upcoming: bool,
        days: int,
        page: int,
        limit: int,
        offset: int,
        detailed: bool,
    ) -> dict:
        today = datetime.now(ZoneInfo(self.settings.default_timezone)).date()
        start = today + timedelta(days=1) if upcoming else today - timedelta(days=days)
        end = today + timedelta(days=days) if upcoming else today
        filters = filters.model_copy(
            update={
                "released_from": max(start, filters.released_from or start),
                "released_through": min(end, filters.released_through or end),
            }
        )
        return await self.search(filters, page, limit, offset, detailed)

    async def discover(
        self,
        *,
        keyword,
        seed_asins,
        use_library_evidence,
        exclude_library,
        audible_plus,
        limit,
        detailed,
    ) -> dict:
        plans = []
        if keyword:
            plans.append(
                (
                    "search",
                    (),
                    {"keywords": keyword},
                    {"type": "requested_keyword", "value": keyword},
                )
            )
        for asin in dict.fromkeys(seed_asins):
            plans.append(
                (
                    "similar",
                    (asin, "RawSimilarities"),
                    {},
                    {"type": "audible_related_to_seed", "asin": asin},
                )
            )
        if use_library_evidence:
            evidence = await asyncio.to_thread(self.queries.evidence, 2)
            for field, key in (("authors", "author"), ("narrators", "narrator")):
                if evidence[field]:
                    name = evidence[field][0]["name"]
                    plans.append(
                        (
                            "search",
                            (),
                            {key: name},
                            {
                                "type": f"search_for_observed_{key}",
                                "value": name,
                                "library_titles_with_evidence": evidence[field][0][
                                    "books_with_listening_evidence"
                                ],
                            },
                        )
                    )
            finished = evidence["representative_finished"]
            if finished and not seed_asins:
                anchor = finished[0]["asin"]
                plans.append(
                    (
                        "similar",
                        (anchor, "RawSimilarities"),
                        {},
                        {"type": "related_to_finished_title", "asin": anchor},
                    )
                )
            series_anchor = next((b["asin"] for b in finished if b["series"]), None)
            if series_anchor:
                plans.append(
                    (
                        "similar",
                        (series_anchor, "NextInSameSeries"),
                        {},
                        {"type": "audible_next_in_series", "asin": series_anchor},
                    )
                )
        if not plans:
            return {
                "items": [],
                "limitation": "Provide a keyword or seed ASIN, or sync listening evidence.",
            }
        excluded = set(seed_asins)
        if exclude_library:
            excluded.update(book.asin for book in self.store.books())
        matches_by_asin = {}
        lookups = []
        results = await asyncio.gather(
            *(self.lookup(method, *args, **params) for method, args, params, _ in plans)
        )
        for (_, _, _, reason), (books, meta) in zip(plans, results, strict=True):
            lookups.append(meta | {"query_evidence": reason})
            for book in books:
                if book.asin in excluded or (audible_plus and book.audible_plus is not True):
                    continue
                item = matches_by_asin.setdefault(
                    book.asin,
                    {
                        "book": book.render(detailed),
                        "evidence": [],
                    },
                )
                item["evidence"].append(reason | {"retrieval": meta})
        candidates = sorted(matches_by_asin.values(), key=lambda item: -len(item["evidence"]))
        return {
            "items": candidates[:limit],
            "candidates_before_limit": len(candidates),
            "lookups": lookups,
            "library_exclusion": self.queries.inventory_state() if exclude_library else None,
            "limitation": "Ranked by distinct retrieval signals, not predicted enjoyment. "
            "Plus filter requires positive catalogue evidence.",
        }
