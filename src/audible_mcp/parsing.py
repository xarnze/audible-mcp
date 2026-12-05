import re
from html import unescape
from urllib.parse import urlsplit

from .config import MARKETPLACES
from .models import Book, SeriesRef, date_value, integer, number, timestamp


def obj(value) -> dict:
    return value if isinstance(value, dict) else {}


def array(value) -> list:
    return value if isinstance(value, list) else []


def text(value, limit: int = 300) -> str | None:
    return value.strip()[:limit] or None if isinstance(value, str) else None


def plain(value, limit: int = 1600) -> str | None:
    if isinstance(value, str):
        cleaned = unescape(re.sub(r"<[^>]*>", " ", value[:16000]))
        return text(" ".join(cleaned.split()), limit)
    return None


def boolean(value) -> bool | None:
    return value if isinstance(value, bool) else None


def asin_value(value) -> str | None:
    return (
        value.upper()
        if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9]{10}", value)
        else None
    )


def https_url(value) -> str | None:
    try:
        if isinstance(value, str) and len(value) < 1000:
            url = urlsplit(value)
            if url.scheme == "https" and url.hostname and not url.username:
                return value
    except ValueError:
        pass
    return None


def names(values) -> list[str] | None:
    if not isinstance(values, list):
        return None
    return list(dict.fromkeys(name for row in values[:30] if (name := text(obj(row).get("name")))))


def series_refs(values) -> list[SeriesRef] | None:
    if not isinstance(values, list):
        return None
    result = []
    for entry in values[:20]:
        row = obj(entry)
        asin, title = asin_value(row.get("asin")), text(row.get("title"))
        if asin or title:
            result.append(SeriesRef(asin=asin, title=title, sequence=text(row.get("sequence"), 40)))
    return result


def parse_book(row: dict, marketplace: str, observed_at: str, *, library: bool = False) -> Book:
    asin = asin_value(row.get("asin"))
    if asin is None:
        raise ValueError("invalid product ASIN")
    rating = obj(obj(row.get("rating")).get("overall_distribution"))
    review = obj(row.get("provided_review")) if library else {}
    personal_rating = number(obj(review.get("ratings")).get("overall_rating"), 5)
    price = obj(obj(row.get("price")).get("list_price"))
    ladders = row.get("category_ladders")
    categories = [
        obj(category)
        for group in array(ladders)[:20]
        for category in array(obj(group).get("ladder"))[:15]
    ]
    plans = array(row.get("plans"))
    # Positive recognition only: absence of a known plan is not a denial.
    is_plus = any(
        (text(obj(plan).get("plan_name")) or "").casefold()
        in {"audible-aycl", "us minerva", "allyoucaneat"}
        and (
            obj(plan).get("start_date") is None
            or (timestamp(obj(plan)["start_date"]) or "~") <= observed_at
        )
        and (
            obj(plan).get("end_date") is None
            or (timestamp(obj(plan)["end_date"]) or "") > observed_at
        )
        for plan in plans[:30]
    )
    origin = text(row.get("origin_type")) if library else None
    if origin == "Purchase":
        ownership = "purchased"
    elif origin in {"Subscription", "AYCL", "Membership"}:
        ownership = "subscription"
    else:
        ownership = "other" if origin else None
    finished = boolean(row.get("is_finished")) if library else None
    position_at_library = (
        number(obj(row.get("last_position_heard")).get("position_in_seconds"), 1e10)
        if library
        else None
    )
    domain = MARKETPLACES[marketplace]
    return Book(
        asin=asin,
        marketplace=marketplace,
        title=text(row.get("title")),
        subtitle=text(row.get("subtitle")),
        authors=names(row.get("authors")),
        narrators=names(row.get("narrators")),
        publisher=text(row.get("publisher_name")),
        description=plain(row.get("publisher_summary") or row.get("merchandising_summary")),
        genres=names(categories) if isinstance(ladders, list) else None,
        category_ids=list(dict.fromkeys(id_ for c in categories if (id_ := text(c.get("id")))))
        if isinstance(ladders, list)
        else None,
        series=series_refs(row.get("series")),
        series_children=[
            SeriesRef(asin=child_asin, sequence=text(relation.get("sequence"), 40))
            for item in array(row.get("relationships"))[:500]
            if (relation := obj(item)).get("relationship_type") == "series"
            and relation.get("relationship_to_product") == "child"
            and (child_asin := asin_value(relation.get("asin")))
        ]
        or None,
        release_date=date_value(row.get("release_date")),
        publication_date=date_value(row.get("publication_datetime")),
        duration_minutes=integer(row.get("runtime_length_min")),
        language=text(row.get("language")),
        format_type=text(row.get("format_type")),
        cover_url=https_url(obj(row.get("product_images")).get("500")),
        product_url=f"https://www.audible.{domain}/pd/{asin}",
        rating=number(rating.get("average_rating"), 5),
        rating_count=integer(rating.get("num_ratings")),
        personal_rating=personal_rating if personal_rating and personal_rating >= 1 else None,
        personal_review=plain(review.get("body"), 800),
        date_added=timestamp(obj(row.get("library_status")).get("date_added")) if library else None,
        purchase_date=timestamp(row.get("purchase_date")) if library else None,
        ownership=ownership,
        entitlement=origin,
        is_finished=finished,
        finished_source="audible_library_is_finished" if finished is not None else None,
        percent_complete=number(row.get("percent_complete"), 100) if library else None,
        position_ms=round(position_at_library * 1000) if position_at_library is not None else None,
        position_source="audible_library_listening_status"
        if position_at_library is not None
        else None,
        wishlist=boolean(row.get("in_wishlist")) if library else None,
        # Library acquisition flags do not establish present catalogue inclusion.
        audible_plus=True if is_plus else None,
        buyable=boolean(row.get("is_buyable")),
        listenable=boolean(row.get("is_listenable")),
        purchasability_suppressed=boolean(row.get("is_purchasability_suppressed")),
        preorderable=boolean(row.get("is_preorderable")),
        list_price=number(price.get("base")),
        currency=text(price.get("currency_code"), 3),
        metadata_at=observed_at,
    )


def playback(row: dict) -> tuple[int | None, str | None]:
    position = obj(row.get("last_position_heard"))
    if position.get("status") not in (None, "Exists"):
        return None, None
    at = next(
        (
            parsed
            for field in ("last_updated", "reported_time", "last_updated_time", "timestamp")
            if (parsed := timestamp(position.get(field)) or timestamp(row.get(field)))
        ),
        None,
    )
    return integer(position.get("position_ms")), at


def statistics(daily: dict, monthly: dict) -> dict:
    def intervals(data: dict, family: str) -> dict[str, int]:
        result = {}
        period = r"\d{4}-\d\d-\d\d" if family == "daily" else r"\d{4}-\d\d"
        for row in array(data.get(f"aggregated_{family}_listening_stats"))[:50]:
            label = obj(row).get("interval_identifier")
            duration = number(obj(row).get("aggregated_sum"))
            if isinstance(label, str) and re.fullmatch(period, label) and duration is not None:
                if date_value(label if family == "daily" else label + "-01"):
                    result[label] = round(duration)
        return result

    total = number(obj(monthly.get("aggregated_total_listening_stats")).get("aggregated_sum"))
    if total is None:
        total = number(obj(daily.get("aggregated_total_listening_stats")).get("aggregated_sum"))
    return {
        "daily_duration_ms": intervals(daily, "daily"),
        "monthly_duration_ms": intervals(monthly, "monthly"),
        "lifetime_duration_ms": round(total) if total is not None else None,
    }
