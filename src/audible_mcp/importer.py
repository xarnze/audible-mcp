import csv
import hashlib
import io
import json
import re
import stat
import zipfile
import zlib
from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from .auth import OperationError
from .config import MARKETPLACES
from .models import HistoryEvent, date_value, integer, timestamp
from .parsing import asin_value, text
from .store import Store, insert_event

MIB = 1024 * 1024
MAX_ARCHIVE = 64 * MIB
MAX_MEMBER = 64 * MIB
MAX_EXPANDED = 256 * MIB
MAX_ROWS = 500_000
LISTENING = {"ASIN", "Start Date", "Product Name", "Event Duration Milliseconds"}
PURCHASES = {"ASIN", "Order Place Date", "Order ID"}
COMPLETION = {"asin", "last_updated", "is_finished"}


def member_type(path: str, profile: str) -> str | None:
    parts = PurePosixPath(path).parts
    if len(parts) >= 3 and parts[-3:] == ("Audible.Listening", profile, "Listening.csv"):
        return "listening"
    if len(parts) < 2 or not parts[-1].lower().endswith(".csv"):
        return None
    folder, name = parts[-2:]
    if folder.endswith("Library & Listening"):
        if name == "Listening History.csv" and profile == "Account Holder":
            return "listening"
        if name == "Library.csv":
            return "completion"
    if (
        len(parts) >= 4
        and parts[-4].endswith("AudibleLibraryItemFactoryService")
        and parts[-3] == "datasets"
        and folder.startswith("Library")
    ):
        return "completion"
    if folder == "Audible.PurchaseHistory" or (
        folder.endswith("Account & Membership") and name == "Purchase History.csv"
    ):
        return "purchases"
    if folder == "Audible.PlaybackMetrics":
        return "playback"
    return None


def validate_archive(archive: zipfile.ZipFile) -> None:
    members = archive.infolist()
    if len(members) > 2048 or sum(info.file_size for info in members) > MAX_EXPANDED:
        raise OperationError("archive_too_large")
    seen = set()
    for info in members:
        name = info.orig_filename
        path = PurePosixPath(name)
        if (
            not path.parts
            or path.is_absolute()
            or ".." in path.parts
            or "\\" in name
            or ":" in name
            or "\0" in name
            or info.flag_bits & 1
            or stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG, stat.S_IFDIR)
            or path in seen
        ):
            raise OperationError("unsafe_archive_member")
        if info.file_size > MAX_MEMBER:
            raise OperationError("archive_too_large")
        seen.add(path)


def export_date(value: str, *, milliseconds: bool = False) -> tuple[str | None, str]:
    if at := timestamp(value):
        return at, "timestamp"
    if len(value) == 10 and (day := date_value(value)):
        return f"{day.isoformat()}T00:00:00.000000+00:00", "day"
    if milliseconds and value.isascii() and re.fullmatch(r"\d{13}", value):
        return datetime.fromtimestamp(int(value) / 1000, UTC).isoformat(timespec="microseconds"), (
            "timestamp"
        )
    return None, "unknown"


def normalize_header(value: str) -> str:
    return value.strip().lower().replace(" ", "_")


def export_event(row: dict, dataset: str, profile: str) -> tuple[HistoryEvent, str] | None:
    asin = asin_value(row.get("ASIN", row.get("asin", "")))
    evidence = {}
    discriminator = None
    if dataset == "listening":
        at, precision = export_date(row["Start Date"])
        end, end_precision = export_date(row.get("End Date", ""))
        duration = integer(row["Event Duration Milliseconds"])
        title = text(row["Product Name"])
        if not asin and not title:
            return None
        if duration is None or duration > 31 * 24 * 60 * 60 * 1000:
            return None
        if title:
            evidence["title"] = re.sub(r"\s+Part \d+$", "", title, flags=re.I)
        evidence.update(
            duration_ms=duration,
            end_at=end,
            end_precision=end_precision if end else None,
            start_position_ms=integer(row.get("Start Position Milliseconds")),
            end_position_ms=integer(row.get("End Position Milliseconds")),
            audio_type=text(row.get("Audio Type"), 50),
            delivery_type=text(row.get("Delivery Type"), 50),
            listening_mode=text(row.get("Listening Mode"), 50),
        )
        kind = "export_listening"
    elif dataset == "purchases":
        at, precision = export_date(row["Order Place Date"])
        discriminator = row["Order ID"].strip()
        if not asin or not discriminator:
            return None
        evidence.update(
            title=text(row.get("Product Name")),
            order_status=text(row.get("Status")),
            order_type=text(row.get("Type")),
        )
        kind = "export_order"
    elif dataset == "completion":
        at, precision = export_date(row["last_updated"], milliseconds=True)
        flag = row["is_finished"].strip().casefold()
        if not asin or flag not in {"yes", "no"}:
            return None
        evidence["is_finished"] = flag == "yes"
        kind = "export_library_status"
    else:
        at, precision = export_date(
            row.get("Time", row.get("Creation Date", "")), milliseconds=True
        )
        if not asin:
            return None
        evidence.update(
            activity_type=text(row.get("Activity Type")),
            playback_state=text(row.get("Playback State")),
        )
        discriminator = integer(row.get("Sequence"))
        kind = "export_playback_metric"
    if not at:
        return None
    evidence["time_precision"] = precision
    identity_evidence = {key: value for key, value in evidence.items() if value is not None}
    if asin:
        identity_evidence.pop("title", None)
    if dataset == "purchases":
        identity_evidence = {}
    identity = json.dumps(
        [
            kind,
            asin,
            at,
            discriminator,
            identity_evidence,
            profile if dataset == "listening" else None,
        ],
        sort_keys=True,
    )
    fingerprint = hashlib.sha256(identity.encode()).hexdigest()
    return (
        HistoryEvent(
            asin=asin,
            at=at,
            evidence=evidence,
            kind=kind,
            source="audible_export",
            confidence="reported",
        ),
        fingerprint,
    )


def import_history(
    path: Path,
    store: Store | None,
    *,
    profile: str = "Account Holder",
    dry_run: bool = False,
    marketplace: str = "uk",
) -> dict:
    counts = {"files": 0, "rows": 0, "inserted": 0, "duplicates": 0, "skipped": 0}
    seen = set()
    try:
        with path.open("rb") as source, ExitStack() as resources:
            if source.seek(0, io.SEEK_END) > MAX_ARCHIVE:
                raise OperationError("archive_too_large")
            archive = resources.enter_context(zipfile.ZipFile(source))
            validate_archive(archive)
            with store.connect() if store and not dry_run else nullcontext() as db:
                if db:
                    db.execute("BEGIN IMMEDIATE")
                for info in archive.infolist():
                    dataset = member_type(info.filename, profile)
                    if not dataset:
                        continue
                    counts["files"] += 1
                    with io.TextIOWrapper(
                        archive.open(info), encoding="utf-8-sig", newline=""
                    ) as f:
                        records = csv.DictReader(f, strict=True)
                        if dataset == "completion" and records.fieldnames:
                            records.fieldnames = [
                                normalize_header(name) for name in records.fieldnames
                            ]
                        headers = records.fieldnames or []
                        required = {
                            "listening": LISTENING,
                            "purchases": PURCHASES,
                            "completion": COMPLETION,
                            "playback": {"ASIN", "Time" if "Time" in headers else "Creation Date"},
                        }[dataset]
                        if not required.issubset(headers) or len(headers) != len(set(headers)):
                            raise OperationError("unrecognized_export_headers")
                        for row in records:
                            counts["rows"] += 1
                            if counts["rows"] > MAX_ROWS:
                                raise OperationError("archive_row_limit")
                            if None in row or any(
                                value is None or "\0" in value for value in row.values()
                            ):
                                raise OperationError("malformed_csv_row")
                            domain = (
                                row.get("marketplace", row.get("Marketplace", "")).strip().lower()
                            )
                            if domain.startswith(("www.audible.", "audible.")) and domain not in {
                                f"www.audible.{MARKETPLACES[marketplace]}",
                                f"audible.{MARKETPLACES[marketplace]}",
                            }:
                                counts["skipped"] += 1
                                continue
                            event = export_event(row, dataset, profile)
                            if event is None:
                                counts["skipped"] += 1
                            elif db:
                                inserted = insert_event(db, *event)
                                counts["inserted"] += inserted
                                counts["duplicates"] += 1 - inserted
                            elif event[1] in seen:
                                counts["duplicates"] += 1
                            else:
                                seen.add(event[1])
                if not counts["files"]:
                    raise OperationError("no_supported_export_files")
    except (
        OSError,
        csv.Error,
        UnicodeError,
        zipfile.BadZipFile,
        RuntimeError,
        ValueError,
        NotImplementedError,
        zlib.error,
    ):
        raise OperationError("invalid_export_archive") from None
    return counts | {"dry_run": dry_run}
