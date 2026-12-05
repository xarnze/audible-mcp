import asyncio
import logging
import random
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from time import monotonic
from zoneinfo import ZoneInfo

import httpx
from audible import AsyncClient
from audible.exceptions import NetworkError, NotResponding

from .auth import OperationError, account_key, lease, load_auth, save_auth
from .config import Settings
from .models import Book, utc_now
from .parsing import asin_value, boolean, obj, parse_book, playback, statistics

log = logging.getLogger("audible_mcp")
CATALOGUE_GROUPS = (
    "contributors,media,product_attrs,product_desc,rating,series,"
    "category_ladders,product_plans,price,product_details"
)
SIM_GROUPS = CATALOGUE_GROUPS
LIBRARY_GROUPS = (
    CATALOGUE_GROUPS + ",origin,customer_rights,is_finished,listening_status,percent_complete,"
    "provided_review,order_details,in_wishlist"
)


def retry_after(value: str | None) -> float:
    if not value:
        return 0
    try:
        if value.isascii() and value.isdigit():
            return float(value)
        until = parsedate_to_datetime(value)
        return max(0, (until - datetime.now(UTC)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return 0


def payload(response: httpx.Response) -> tuple[int, httpx.Headers, dict | None]:
    body = None
    if response.status_code == 200:
        try:
            decoded = response.json()
            if isinstance(decoded, dict):
                body = decoded
        except (ValueError, RecursionError):
            pass
    return response.status_code, response.headers, body


def rows(data: dict, key: str) -> list[dict]:
    values = data.get(key)
    if not isinstance(values, list) or not all(isinstance(row, dict) for row in values):
        raise OperationError("unexpected_upstream_schema")
    return values


class AudibleAPI:
    def __init__(self, settings: Settings, bind_account):
        self.settings = settings
        self.marketplace = settings.audible_marketplace
        self.auth_path = settings.audible_auth_file
        self.bind_account = bind_account
        self.client: AsyncClient | None = None
        self.auth_lock = asyncio.Lock()
        self.slots = asyncio.Semaphore(3)
        self.pacer = asyncio.Lock()
        self.next_request = 0.0
        self.next_refresh_check = 0.0
        self.cooldown = 0.0
        self.auth_state = "unchecked"
        self.last_auth_check_at: str | None = None

    def _load_or_refresh(self):
        with lease(Path(f"{self.auth_path}.lockfile"), blocking=True):
            auth = load_auth(self.auth_path, self.marketplace)
            self.bind_account(account_key(auth))
            if auth.access_token_expired and auth.refresh_token:
                try:
                    auth.refresh_access_token()
                except Exception:
                    # Signed requests may still work independently of the bearer token.
                    log.warning("event=auth_refresh outcome=failed signing_available=true")
                else:
                    save_auth(self.auth_path, auth)
                    log.info("event=auth_refresh outcome=saved")
            return auth

    async def _client(self) -> AsyncClient:
        async with self.auth_lock:
            if self.client is None or (
                self.client.session.auth.access_token_expired
                and self.client.session.auth.refresh_token
                and monotonic() >= self.next_refresh_check
            ):
                auth = await asyncio.to_thread(self._load_or_refresh)
                self.next_refresh_check = monotonic() + 300
                if self.client is None:
                    self.client = AsyncClient(
                        auth, timeout=12, response_callback=payload, follow_redirects=False
                    )
                else:
                    self.client.session.auth = auth
            return self.client

    async def close(self) -> None:
        if self.client is not None:
            await self.client.close()

    async def _pace(self) -> None:
        async with self.pacer:
            while True:
                now = monotonic()
                if self.cooldown - now > 15:
                    raise OperationError("upstream_retry_deferred")
                wait = max(self.next_request, self.cooldown) - now
                if wait <= 0:
                    self.next_request = now + 0.25
                    return
                await asyncio.sleep(wait)

    async def _get(self, endpoint: str, path: str, **params) -> tuple[dict, httpx.Headers]:
        try:
            client = await self._client()
        except OperationError as exc:
            self._record_auth_state(str(exc))
            raise
        for attempt in range(3):
            async with self.slots:
                await self._pace()
                try:
                    status, headers, body = await client.get(path, params=params)
                except (NotResponding, NetworkError, httpx.TimeoutException, httpx.NetworkError):
                    status, headers, body = 0, httpx.Headers(), None
                except Exception:
                    raise OperationError("upstream_request_failed") from None
                if status in (429, 503):
                    self.cooldown = max(
                        self.cooldown,
                        monotonic()
                        + max(
                            retry_after(headers.get("Retry-After")), 2**attempt + random.random()
                        ),
                    )
            if status == 200:
                if body is None:
                    raise OperationError("unexpected_upstream_schema")
                if endpoint == "library":
                    rows(body, "items")
                    self._record_auth_state("operational")
                return body, headers
            if status == 401 or (status == 403 and endpoint == "library"):
                self._record_auth_state("auth_rejected")
                raise OperationError("auth_rejected")
            log.warning(
                "event=upstream_error endpoint=%s status=%s attempt=%s",
                endpoint,
                status,
                attempt + 1,
            )
            if status not in (0, 408, 429, 500, 502, 503, 504) or attempt == 2:
                raise OperationError(f"upstream_http_{status}" if status else "upstream_network")
            if status not in (429, 503):
                await asyncio.sleep(0.5 * 2**attempt + random.uniform(0, 0.4))
        raise AssertionError("retry loop exhausted")

    def _record_auth_state(self, state: str) -> None:
        if state != self.auth_state:
            log.info("event=audible_auth status=%s", state)
        self.auth_state = state
        self.last_auth_check_at = utc_now()

    async def _inventory(self, *, library: bool) -> tuple[list[Book], bool]:
        endpoint = "library" if library else "wishlist"
        size = 100 if library else 50
        first = 1 if library else 0
        seen: set[str] = set()
        result: list[Book] = []
        expected = None
        count_confirmed = True
        for page in range(first, first + 500):
            data, headers = await self._get(
                endpoint,
                endpoint,
                page=page,
                num_results=size,
                sort_by="PurchaseDate" if library else "DateAdded",
                response_groups=LIBRARY_GROUPS if library else CATALOGUE_GROUPS,
                image_sizes="500",
            )
            products = rows(data, "items" if library else "products")
            total = headers.get("total-count")
            if total is None:
                count_confirmed = False
            elif not total.isascii() or not total.isdecimal() or len(total) > 8:
                raise OperationError("invalid_inventory_total")
            elif expected is None:
                expected = int(total)
            elif expected != int(total):
                raise OperationError("inventory_changed_during_pagination")
            if len(products) > size:
                raise OperationError("invalid_inventory_page_size")
            for row in products:
                asin = asin_value(row.get("asin"))
                if not asin or asin in seen:
                    raise OperationError("invalid_or_duplicate_inventory_asin")
                seen.add(asin)
                # Count podcasts for pagination integrity; exclude known non-books from SQLite.
                if row.get("content_type") in ("Podcast", "Show") or (
                    str(row.get("content_delivery_type", "")).startswith("Podcast")
                ):
                    continue
                result.append(parse_book(row, self.marketplace, utc_now(), library=library))
            if expected is not None and len(seen) > expected:
                raise OperationError("inventory_count_mismatch")
            if len(products) < size or (expected is not None and len(seen) == expected):
                if expected is not None and expected != len(seen):
                    raise OperationError("incomplete_inventory")
                return result, count_confirmed and expected is not None
        raise OperationError("inventory_page_limit")

    async def library(self) -> tuple[list[Book], bool]:
        return await self._inventory(library=True)

    async def wishlist(self) -> list[Book]:
        books, _ = await self._inventory(library=False)
        return books

    async def auth_probe(self) -> None:
        data, _ = await self._get("library", "library", page=1, num_results=1)
        rows(data, "items")

    async def positions(self, asins: list[str]) -> dict[str, tuple[int | None, str | None]]:
        data, _ = await self._get("positions", "annotations/lastpositions", asins=",".join(asins))
        return {
            asin: playback(row)
            for row in rows(data, "asin_last_position_heard_annots")
            if (asin := asin_value(row.get("asin"))) in asins
        }

    async def finished(self) -> dict[str, bool]:
        data, _ = await self._get(
            "finished", "stats/status/finished", start_date="2001-01-01T00:00:00Z"
        )
        return {
            asin: value
            for row in rows(data, "mark_as_finished_status_list")
            if (asin := asin_value(row.get("asin")))
            and (value := boolean(row.get("is_marked_as_finished"))) is not None
        }

    async def stats(self) -> dict:
        today = datetime.now(ZoneInfo(self.settings.default_timezone)).date()
        oldest_month = today.year * 12 + today.month - 12
        year, month = divmod(oldest_month, 12)
        common = {"store": "Audible", "response_groups": "total_listening_stats"}
        daily_data, monthly_data = await asyncio.gather(
            self._get(
                "stats_daily",
                "stats/aggregates",
                daily_listening_interval_duration=29,
                daily_listening_interval_start_date=(today - timedelta(days=29)).isoformat(),
                **common,
            ),
            self._get(
                "stats_monthly",
                "stats/aggregates",
                monthly_listening_interval_duration=11,
                monthly_listening_interval_start_date=f"{year:04d}-{month + 1:02d}",
                **common,
            ),
            return_exceptions=True,
        )
        daily = daily_data[0] if isinstance(daily_data, tuple) else {}
        monthly = monthly_data[0] if isinstance(monthly_data, tuple) else {}
        result = statistics(daily, monthly)
        if not any(value is not None and value != {} for value in result.values()):
            raise OperationError("statistics_unavailable")
        result["daily_error"] = str(daily_data) if isinstance(daily_data, OperationError) else None
        result["monthly_error"] = (
            str(monthly_data) if isinstance(monthly_data, OperationError) else None
        )
        return result

    async def search(self, *, page: int = 1, **params) -> list[Book]:
        data, _ = await self._get(
            "catalogue",
            "catalog/products",
            page=page,
            num_results=50,
            image_sizes="500",
            response_groups=CATALOGUE_GROUPS,
            **params,
        )
        return self._catalogue_books(rows(data, "products"))

    async def product(self, asin: str) -> list[Book]:
        data, _ = await self._get(
            "product",
            f"catalog/products/{asin}",
            image_sizes="500",
            response_groups=CATALOGUE_GROUPS + ",relationships",
        )
        product = obj(data.get("product"))
        if asin_value(product.get("asin")) != asin:
            raise OperationError("unexpected_upstream_schema")
        return self._catalogue_books([product])

    async def products(self, asins: list[str]) -> list[Book]:
        data, _ = await self._get(
            "products",
            "catalog/products",
            asins=",".join(asins),
            num_results=len(asins),
            response_groups=CATALOGUE_GROUPS,
        )
        return [
            book for book in self._catalogue_books(rows(data, "products")) if book.asin in asins
        ]

    async def similar(self, asin: str, relation: str) -> list[Book]:
        data, _ = await self._get(
            "similar",
            f"catalog/products/{asin}/sims",
            similarity_type=relation,
            num_results=50,
            response_groups=SIM_GROUPS,
        )
        return self._catalogue_books(rows(data, "similar_products"))

    async def recommendations(self) -> list[Book]:
        data, _ = await self._get(
            "recommendations",
            "recommendations",
            num_results=30,
            response_groups=SIM_GROUPS,
        )
        return self._catalogue_books(rows(data, "products"))

    def _catalogue_books(self, products: list[dict]) -> list[Book]:
        now = utc_now()
        if len(products) > 50 or any(asin_value(row.get("asin")) is None for row in products):
            raise OperationError("unexpected_upstream_schema")
        books = {}
        for row in products:
            if row.get("content_type") not in ("Podcast", "Show") and not str(
                row.get("content_delivery_type", "")
            ).startswith("Podcast"):
                book = parse_book(row, self.marketplace, now)
                books.setdefault(book.asin, book)
        return list(books.values())
