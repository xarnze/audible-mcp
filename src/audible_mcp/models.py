from datetime import UTC, date, datetime
from math import isfinite
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, StringConstraints

ASIN = Annotated[str, StringConstraints(to_upper=True, pattern=r"^[0-9A-Za-z]{10}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
Limit = Annotated[int, Field(ge=1, le=50)]
Offset = Annotated[int, Field(ge=0, le=1_000_000)]
Page = Annotated[int, Field(ge=1, le=100)]
Ownership = Literal["purchased", "subscription", "other"]
Status = Literal["finished", "apparently_completed", "in_progress", "unstarted", "unknown"]
Source = Literal["audible_export", "local_observation", "derived_signal"]


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def timestamp(value: Any) -> str | None:
    try:
        if not isinstance(value, str) or len(value) <= 10:
            return None
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is not None:
            return dt.astimezone(UTC).isoformat(timespec="microseconds")
    except (ValueError, OverflowError):
        pass
    return None


def date_value(value: Any) -> date | None:
    try:
        return date.fromisoformat(value[:10]) if isinstance(value, str) else None
    except ValueError:
        return None


def number(value: Any, maximum: float = 1e16) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        n = float(value)
    except (ValueError, OverflowError):
        return None
    return n if isfinite(n) and 0 <= n <= maximum else None


def integer(value: Any) -> int | None:
    n = number(value)
    return int(n) if n is not None and n.is_integer() else None


class SeriesRef(BaseModel):
    asin: ASIN | None = None
    title: str | None = None
    sequence: str | None = None


class Book(BaseModel):
    asin: ASIN
    marketplace: str
    title: str | None = None
    subtitle: str | None = None
    authors: list[str] | None = None
    narrators: list[str] | None = None
    publisher: str | None = None
    description: str | None = None
    genres: list[str] | None = None
    category_ids: list[str] | None = None
    series: list[SeriesRef] | None = None
    series_children: list[SeriesRef] | None = None
    release_date: date | None = None
    publication_date: date | None = None
    duration_minutes: int | None = None
    language: str | None = None
    format_type: str | None = None
    cover_url: str | None = None
    product_url: str
    rating: float | None = None
    rating_count: int | None = None
    personal_rating: float | None = None
    personal_review: str | None = None
    date_added: str | None = None
    purchase_date: str | None = None
    ownership: Ownership | None = None
    entitlement: str | None = None
    is_finished: bool | None = None
    finished_source: str | None = None
    percent_complete: float | None = None
    position_ms: int | None = None
    position_source: str | None = None
    upstream_playback_at: str | None = None
    last_observed_activity_at: str | None = None
    wishlist: bool | None = None
    audible_plus: bool | None = None
    buyable: bool | None = None
    listenable: bool | None = None
    purchasability_suppressed: bool | None = None
    preorderable: bool | None = None
    list_price: float | None = None
    currency: str | None = None
    metadata_at: str

    @property
    def listening_status(self) -> Status:
        if self.is_finished is True:
            return "finished"
        if self.percent_complete == 100:
            return "apparently_completed"
        if (self.position_ms or 0) > 0 or (self.percent_complete or 0) > 0:
            return "in_progress"
        if (
            self.is_finished is False
            and self.percent_complete == 0
            and self.position_ms in (None, 0)
            and not self.last_observed_activity_at
        ):
            return "unstarted"
        return "unknown"

    def render(self, detailed: bool = False) -> dict:
        data = self.model_dump(mode="json", exclude_none=True)
        data.pop("series_children", None)
        if not detailed:
            for field in (
                "description",
                "personal_review",
                "cover_url",
                "category_ids",
                "subtitle",
            ):
                data.pop(field, None)
        data["listening_status"] = self.listening_status
        return data


class HistoryEvent(BaseModel):
    asin: ASIN | None = None
    at: str
    kind: str
    source: Source
    confidence: Literal["observed", "reported", "tentative"]
    evidence: dict[str, Any] = Field(default_factory=dict)
