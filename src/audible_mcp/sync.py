import asyncio
import logging
from itertools import batched
from pathlib import Path
from time import monotonic

from .auth import OperationError, lease
from .models import utc_now
from .store import Store
from .upstream import AudibleAPI

log = logging.getLogger("audible_mcp")


async def synchronize(api: AudibleAPI, store: Store) -> dict:
    started = monotonic()
    at = utc_now()
    errors = {}
    with lease(Path(f"{store.path}.sync.lockfile")):
        try:
            books, reconcile = await api.library()
        except OperationError as exc:
            result = {"attempt_at": at, "errors": {"library": str(exc)}}
            await asyncio.to_thread(store.set_state, "last_sync", result)
            log.warning("event=sync outcome=failed code=%s", exc)
            return result

        async def optional(name, call):
            try:
                return await call
            except OperationError as exc:
                errors[name] = str(exc)
                return None

        async def progress():
            positions = {}
            for wave in batched(batched((book.asin for book in books), 25), 3):
                replies = await asyncio.gather(
                    *(optional("positions", api.positions(list(chunk))) for chunk in wave)
                )
                for reply in replies:
                    if reply is not None:
                        positions.update(reply)
                if errors.get("positions") in {
                    "upstream_http_404",
                    "auth_rejected",
                    "upstream_retry_deferred",
                    "upstream_http_429",
                }:
                    break
            return positions

        wishlist, stats, finished, positions = await asyncio.gather(
            optional("wishlist", api.wishlist()),
            optional("stats", api.stats()),
            optional("finished", api.finished()),
            progress(),
        )
        for book in books:
            if book.asin in positions and positions[book.asin][0] is not None:
                book.position_ms, book.upstream_playback_at = positions[book.asin]
                book.position_source = "audible_last_position_heard"
            if finished is not None and book.asin in finished:
                book.is_finished = finished[book.asin]
                book.finished_source = "audible_mark_as_finished"
        if stats:
            for family in ("daily", "monthly"):
                if stats.get(f"{family}_error"):
                    errors[f"stats_{family}"] = stats[f"{family}_error"]
        # Shield the commit so shutdown cannot release the cross-process lock
        # before the transaction has actually finished in its worker thread.
        at = utc_now()
        commit = asyncio.create_task(
            asyncio.to_thread(store.apply_sync, books, reconcile, wishlist, stats, errors, at)
        )
        try:
            await asyncio.shield(commit)
        except asyncio.CancelledError:
            await commit
            raise
        log.info(
            "event=sync outcome=%s errors=%s count_confirmed=%s ms=%d",
            "partial" if errors else "ok",
            ",".join(sorted(errors)),
            reconcile,
            (monotonic() - started) * 1000,
        )
        return {"attempt_at": at, "library_size_seen": len(books), "errors": errors}
