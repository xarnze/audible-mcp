# Architecture and operational decisions

## Components

- `auth.py` and `cli.py`: external-browser login and device lifecycle, and offline/admin commands. `config.py` validates the environment.
- `upstream.py`: allowlisted Audible reads through `audible.AsyncClient`; `parsing.py` projects documented and corroborated fields into Pydantic `Book` models. No session or credential object crosses that boundary.
- `sync.py`: orchestrates inventory, wishlist, finished flags, positions and statistics. `store.py` owns migrations, transactions, cache, and events.
- `importer.py`: validates and streams selected CSVs directly from ZIP members. Only data needed for audiobook evidence enters `history`.
- `queries.py` and `catalogue.py`: local evidence, filtered selection and catalogue lookups. Discovery combines sources and ranks by number of distinct retrieval signals. It never estimates how much someone will enjoy a title.
- `server.py`: official FastMCP Streamable HTTP with stateless JSON replies. Host, Origin and constant-time bearer-token validation run before protocol dispatch. Only liveness and local readiness are intentionally public.

## Identity and credentials

One service and one database serve one marketplace and account. The DB holds a SHA-256 binding of Audible’s registered customer ID and rejects a different identity. Together, the fixed marketplace and ASIN are the product key. Login uses `Authenticator.from_login_external` with a validated Amazon maplanding redirect and a hidden paste prompt. The upstream client signs requests using the saved registration. An expiring access token is refreshed using the supported library flow under a cross-process file lock, with a private, fsynced atomic replacement. Signed API calls may remain valid when the separate access token refresh fails. Service-token validation has no connection to Amazon’s auth.

SQLite and the auth file live under a private volume; credentials are plaintext on that volume with permissions `0600` and are never read into responses or logs. Encrypt the underlying storage or backups as appropriate. The service lease excludes simultaneous servers or administrative login/logout; the sync lease excludes simultaneous syncs. Run on a local filesystem with POSIX locks and WAL support.

## Sync and failure model

Inventory is polled in full, because an add-date query cannot discover removals or changed progress. The adapter validates complete page shape, repeated ASINs and reported totals; a scan without a corroborating count can add/update but cannot remove. A title must be absent from two count-confirmed observations before it is marked removed. A failed required library scan writes only an error status. The optional datasets fail independently; a failed optional read cannot erase an already cached wishlist or statistics family. Known non-audio catalogue types such as podcasts are excluded where identifiable.

Requests share a three-request semaphore and are spaced by at least 250 ms per process. HTTP calls use timeouts and limited jittered exponential retries on transient errors; 429/503 guidance establishes a process-wide cooldown. Long delays are deferred rather than holding calls open. Progress reads batch up to 25 ASINs at a time. Writes happen only after reads finish, in a single SQLite transaction, with network I/O outside the transaction. Shutdown waits for an already-started commit before releasing the sync lease. Old SQLite versions are migrated transactionally using `user_version`. A newer-than-supported database fails startup.

`library` stores latest projected values and a separate last-known baseline. A missing value does not overwrite the baseline with a fabricated zero or false. Changes create deduplicated snapshots plus separate typed observations and tentative signals. The lifetime of an unavailable or removed title’s history is independent of its membership. Initial sightings establish baselines. Times of actual device actions are only used when reported unambiguously by Audible or the export; date-only release / imported records are not portrayed as midnight events.

## Reads, cache and limits

Reads and analytics use short SQLite operations; library filters and compact behavioural summaries work on the local projected library. Books, response bodies, event counts and history windows are bounded at the relevant entry points. Catalogue calls cache up to 256 bounded results in SQLite with per-query locking. An expired result may be returned with `stale: true`, its original timestamp and an error code when a live fetch fails. The catalogue and private library states are presented separately. Search filters apply to one upstream page, so an empty filtered page does not establish that a title or filter has no matches. `doctor --live` probes current endpoint shapes without exposing their payloads.

Historical ZIP parsing is transactional, ignores unrelated datasets, rejects dangerous names/types and large archives, and writes deduplication fingerprints over normalised event identity. Multipart echoes with the same identity collapse. Day-only records with otherwise identical fields can be indistinguishable; the archive is not treated as a definitive per-session timeline. Observed and inferred events, export events, and server aggregates remain separate throughout the data model.

The service is single-process by design; restart policies depend on the process and local DB, never on Amazon’s availability. It needs no extra daemon, LLM, or frontend. Account partitioning, live upstream schema changes, and deployment are intentionally kept separate from any particular MCP client.
