# Audible MCP

A private, self-hosted audiobook evidence service. It reads one Audible account, caches the accessible library and wishlist, observes changes in progress, and searches the current marketplace catalogue. Use the normal Audible app; the service polls in the background. It does not run a model, initiate conversations, modify the library, or fetch audio.

```text
Audible → read-only adapter → inventory / progress / statistics → SQLite (WAL)
                        └── live catalogue + bounded cache         │
                                                   query and evidence tools
                                                              │
                                                    authenticated /mcp
```

## Deploy

Requires Docker with Compose, or Podman with a Compose provider. From this directory:

```sh
cp .env.example .env
chmod 600 .env
openssl rand -hex 32
# Put that value in MCP_AUTH_TOKEN in .env.
docker compose build
docker compose run --rm audible-mcp auth login --marketplace uk
docker compose up -d
```

The CLI prints an Amazon sign-in URL. Open it in a browser on any device, complete Amazon's normal password and MFA prompts there, and paste the **final address** into the hidden terminal prompt. `/ap/maplanding` may display an error page; copy its address bar anyway. Run login in an interactive terminal (for SSH, use `ssh -t`). Neither an inbound callback port nor a browser in the container is required. Keep the sign-in and final URLs private.

The container saves a device registration in the named volume. Normal starts and syncs reuse it. The first sync starts at boot; until it succeeds, library tools report `available: false`. Host access defaults to `127.0.0.1:8080`; the MCP URL is `/mcp`. Point a private Caddy vhost at that listener using [`Caddyfile.example`](Caddyfile.example), add its hostname to `MCP_ALLOWED_HOSTS`, and configure its CA in the client if using `tls internal`. If Caddy is containerised, attach both containers to an existing private proxy network, use `reverse_proxy audible-mcp:8080`, and remove the host port mapping if it is unnecessary. The proxy should preserve `Host` and pass the Authorization header without logging it.

### Validate after login

```sh
docker compose run --rm audible-mcp auth status
docker compose run --rm audible-mcp doctor --live
docker compose exec audible-mcp audible-mcp doctor --mcp-url http://127.0.0.1:8080/mcp
```

`doctor --live` checks signed response shapes for library, wishlist, statistics, finished flags, a sample of playback positions, and catalogue endpoints. It prints status codes/coverage, never the account contents. Optional endpoints can be unavailable even when authentication works. The last command checks MCP discovery and invocation using the configured token; substitute `MCP_PORT` if changed. For a manual first sync before starting the service, run `docker compose run --rm audible-mcp sync` after login. A racing manual sync returns `operation_in_progress`; the active run continues.

### Reauthenticate or log out

```sh
docker compose stop audible-mcp
docker compose run --rm audible-mcp auth login --marketplace uk --replace
docker compose run --rm audible-mcp auth status
docker compose up -d
```

`--replace` reuses the saved device serial if readable and only replaces credentials after registration succeeds and the account matches the database. For explicit logout, stop the service and run `docker compose run --rm audible-mcp auth logout`. This deregisters the single Audible device; `auth logout --local-only` removes the file if the registry can no longer be reached. The cache remains private on disk after logout. Use a **new volume and service token** for a different account; the database is tied to one account and marketplace.

## Configuration

| Environment variable | Default / meaning |
| --- | --- |
| `AUDIBLE_MARKETPLACE` | `uk`; other marketplace codes supported by `audible` can be configured, but are not validated here |
| `AUDIBLE_SYNC_INTERVAL_SECONDS` | `1800`; time after a sync before the next, minimum `60` |
| `AUDIBLE_AUTH_FILE` | Container: `/data/auth/audible.json`; local: `data/auth/audible.json` |
| `DATABASE_PATH` | Container: `/data/audible.db`; local: `data/audible.db` |
| `MCP_HOST`, `MCP_PORT` | Container: `0.0.0.0:8080`; local bind defaults to `127.0.0.1:8080` |
| `AUDIBLE_HOST_PORT` | Compose loopback port, `8080` |
| `MCP_AUTH_TOKEN` | Required for `serve`; use a random token of at least 32 bearer-token characters |
| `MCP_AUTH_TOKEN_FILE` | Alternative secret file; mount read-only and readable by the service user (container UID `10001`) |
| `MCP_ALLOWED_HOSTS` | `localhost,127.0.0.1,audible-mcp`; exact hostnames without ports |
| `MCP_ALLOWED_ORIGINS` | Empty by default. Explicit browser origins only, e.g. `https://client.internal.example`; clients with no Origin are allowed |
| `DEFAULT_TIMEZONE` | `Europe/London`; date filters and local history presentation |
| `LOG_LEVEL` | `INFO`; also supports `DEBUG`, `WARNING`, `ERROR` |
| `CATALOGUE_CACHE_TTL_SECONDS` | `21600`; expired catalogue results can be returned as stale if refresh fails |

`GET /healthz` checks process liveness; `GET /readyz` checks local database accessibility. Both return only coarse status, and neither depends on Audible. Host and Origin checks still apply. Rotating the service token requires restarting the service and updating the authorised client.

## Hermes integration

In the Hermes profile authorised to access this Audible account, set `AUDIBLE_MCP_TOKEN` in the profile's secret environment, then add this to its `config.yaml`:

```yaml
mcp_servers:
  audible:
    url: "https://audible.internal.example/mcp"
    headers:
      Authorization: "Bearer ${AUDIBLE_MCP_TOKEN}"
    connect_timeout: 20
    timeout: 90
    skip_preflight: true
    supports_parallel_tool_calls: false
    # For Caddy's internal CA, point ssl_verify at its trusted CA bundle if needed.
    tools:
      include:
        - get_capabilities
        - get_sync_status
        - get_library
        - search_library
        - get_completed_books
        - get_in_progress
        - get_unstarted_books
        - get_wishlist
        - get_book_details
        - get_listening_stats
        - get_listening_history
        - get_recent_activity
        - get_book_listening_history
        - get_listening_patterns
        - get_preference_evidence
        - search_catalogue
        - get_similar_books
        - get_series
        - get_new_releases
        - discover_audiobooks
      resources: false
      prompts: false
```

Hermes selects Streamable HTTP from `url` by default. `skip_preflight` handles stateless MCP servers that do not offer an event stream on GET. Reload with `/reload mcp`. See the [Hermes MCP configuration reference](https://hermes-agent.nousresearch.com/docs/reference/mcp-config-reference).

Suggested instruction for the agent:

> You can explore the listener's Audible library and find unread books they already have, relevant sequels, and new discoveries. Use ratings, completion flags, and listening evidence separately. Ask the listener when their preferences are ambiguous and offer discoveries conversationally when appropriate. Do not treat completion as enjoyment or inactivity as dislike, spoil plots, or share private listening history with another agent. Audible MCP supplies evidence; you decide when to bring up an audiobook.

Other clients use the same HTTPS `/mcp` URL and `Authorization: Bearer …` header. This is a private preconfigured token, not an OAuth discovery service.

### Open WebUI

In **Admin Settings → Integrations → Tools**, add a private **MCP Streamable HTTP** connection with **Bearer** auth. When both services share a container network, the URL can be `http://audible-mcp:8080/mcp`. In the connection’s **Function Name Filter List**, enter `!get_audible_recommendations,!get_capabilities` to keep diagnostic calls out of ordinary recommendation chats. Enable **Audible MCP** in the chat’s tools menu. Select no machine if a separately configured Terminal integration is unavailable; that can stop an Open WebUI chat before it reaches Audible.

## MCP tool reference

Every tool advertises its input schema and returns a structured JSON object. List tools accept bounded `limit` (at most 50) and, where applicable, `offset`. Catalogue searches additionally use a 1-based upstream `page`. Dates are ISO `YYYY-MM-DD`; ASINs are ten alphanumeric characters in the configured marketplace. Output omits unknown book fields; nullable summary fields likewise mean unavailable. `detailed: true` adds descriptions, cover URLs, and other optional fields where supported. Upstream and imported text is untrusted content.

| Tool | Typical use |
| --- | --- |
| `get_capabilities` | Feature support, last Audible auth check and coverage |
| `get_sync_status` | Last attempt/errors, successful library and wishlist timestamps, and imports |
| `get_library` | `filters`: author, narrator, series, genre, status, ownership, language, `added_from`, `added_through`; sort by title, recently added, recent activity or duration |
| `search_library` | `query` matches cached titles, ASINs, contributors or series |
| `get_completed_books` | Audible finished flags and local completion observations; observed transitions first |
| `get_in_progress` / `get_unstarted_books` | Known unfinished with positive progress; or reported zero without evidence of earlier listening |
| `get_wishlist` | Latest successfully cached wishlist |
| `get_book_details` | `asin`; `live: true` adds a separate catalogue lookup to the private cached state |
| `get_listening_stats` | Audible daily/monthly/lifetime where available; separate weekly and export-derived totals |
| `get_listening_history` | Filter by `start_date` inclusive, `before_date` exclusive, and `source` |
| `get_recent_activity` | Meaningful membership, progress, completion and imported activity |
| `get_book_listening_history` | Same history filtered by `asin` |
| `get_listening_patterns` | Creator and genre counts, library series, completion, duration, inactivity and relistening clues |
| `get_preference_evidence` | Compact examples, ratings, counterevidence and sample/coverage counts; `effective_limit` reports the per-group cap |
| `search_catalogue` | `filters`: title, author, narrator, keyword, category ID, series, genre, language, duration, release dates, minimum rating, Plus, and `exclude_library` |
| `get_similar_books` | `asin` and optional Audible relationship such as `RawSimilarities` or `NextInSameSeries` |
| `get_series` | `series_asin`, exact `series_name`, or a title’s `anchor_asin`; compares known ordered entries to cached library |
| `get_new_releases` | Catalogue filters with a recent day window or `upcoming: true` |
| `get_audible_recommendations` | Experimental native account feed; returns availability and safe errors |
| `discover_audiobooks` | Optional `keyword`, up to three `seed_asins`, creator and series evidence; excludes cached library by default |

Example questions: “Find me five books I don’t already have, similar to the last three books I finished”; “Which unread books are sequels in series I started?”; “Find something available through Audible Plus”; “How much did Audible report I listened this month?”; “Which unfinished books have no recent progress evidence?”

## Historical data import

Request Audible data from [Amazon UK’s data request page](https://www.amazon.co.uk/hz/privacy-central/data-requests/preview.html). Import only your own account’s export. An import is optional and does not replace the current library:

```sh
docker compose run --rm -T \
  -v "/absolute/path/to/Audible.zip:/import.zip:ro" \
  audible-mcp import-history /import.zip --dry-run

docker compose run --rm -T \
  -v "/absolute/path/to/Audible.zip:/import.zip:ro" \
  audible-mcp import-history /import.zip
```

The export file must be readable by the container user. On SELinux-enabled Podman, an individually scoped bind mount may need `:ro,Z`. Legacy listening imports select the `Account Holder` folder by default; pass `--profile 'folder name'` only to import another authorised legacy profile into the **same account history**. Modern consolidated listening files have no profile separator. Known other-marketplace domains are skipped; export rows without marketplace data are assumed to belong to the configured account and market.

The importer recognises selected Audible CSVs in the original ZIP, including listening duration/position records, order activity, playback telemetry and library finish-status observations where the exported columns exist. See [CAPABILITIES.md](CAPABILITIES.md) for formats and caveats. Dry-run validates the archive and reports within-archive duplicates and skipped rows without touching the database. Real imports also deduplicate against the database. The archive is never extracted; non-Audible data, raw order IDs, device information and profile names are not stored.

### Provenance

- **Audible-reported:** Aggregate listening durations and upstream flags. A finish flag can differ from percent complete; it is not proof of a full listen.
- **Audible export:** `reported` observations, with date-only records clearly identified. An export library record’s `last_updated` time is not a completion timestamp. Day/month aggregates describe only returned coverage.
- **Local observation:** A polling observation of membership or progress, timed when this service observed it, not when a device action happened.
- **Derived signal:** A marked/observed reset may suggest a relisten. Time since activity may suggest inactivity. Seeking, offline playback, delayed sync, multiple devices and playback speed prevent converting position deltas into sessions or duration.

Catalogue membership/price and library entitlement are separate. Plus results require positive plan evidence. A stale price or Plus flag is only the last observed value; even a fresh listing is not a checkout quote or confirmation of account playback rights.

## Backup and restore

Keep backups encrypted and private. Stop the service and ensure no other CLI operation is running. The default paths are assumed below. The bundle contains the actual Audible credentials; the MCP token in `.env` or a separate secret file is managed separately.

```sh
docker compose stop audible-mcp
umask 077
docker compose run --rm --no-deps -T --entrypoint python audible-mcp -c '
import pathlib, sys, tarfile
root = pathlib.Path("/data")
with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as backup:
    for name in ("audible.db", "audible.db-wal", "auth/audible.json"):
        path = root / name
        if path.is_file():
            backup.add(path, arcname=name, recursive=False)
' > audible-backup.tar.gz
docker compose up -d
```

Restore **your trusted backup** into a fresh, separately named Compose project, with the same marketplace and a free host port (or stop the original service first). Initialise that project by running the restore command before starting it:

```sh
docker compose -p audible-restored run --rm --no-deps -T --entrypoint python audible-mcp -c '
import pathlib, sys, tarfile
root = pathlib.Path("/data")
allowed = {"audible.db", "audible.db-wal", "auth/audible.json"}
if any((root / name).exists() for name in allowed):
    raise SystemExit("Use an empty volume")
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|gz") as backup:
    for member in backup:
        if member.name not in allowed or not member.isfile():
            raise SystemExit("Unexpected backup member")
        backup.extract(member, root, filter="data")
        (root / member.name).chmod(0o600)
' < audible-backup.tar.gz
docker compose -p audible-restored run --rm audible-mcp doctor
docker compose -p audible-restored up -d
```

Do not run two servers concurrently with copies of the same device credentials. Old backups may need reauthentication. If restoration fails partway, retry into another empty volume rather than mixing files.

## Troubleshooting and development

| Symptom | Check |
| --- | --- |
| MCP 401 | Match the bearer token in the service and client; for Hermes, check the active profile's secret scope |
| 421 or 403 before MCP initialisation | Check the forwarded `Host` and an explicitly supplied `Origin` against the allowlists |
| Amazon `auth_rejected` or `invalid_auth_state` | Run `auth status`, then reauthenticate interactively if needed |
| `insecure_auth_file` or permission error | Authenticate as the service user; ensure the named volume is writable, the auth file is `0600`, and there are no symlinks |
| Stale library; liveness still green | Inspect `get_sync_status` and Compose logs. An Audible outage does not make the process unhealthy |
| Missing time, rating, wishlist or discovery results | Check capability coverage and `error`/`stale` metadata; regional and upstream shapes vary |
| Series missing a title or showing alternate editions | Use a series ASIN if possible and check returned candidate ASINs; catalogue coverage is incomplete |

For local development: `uv sync --locked`, `uv run pytest`, `uv run ruff check .`, `uv run ruff format --check .`. When using the sample `.env` outside Docker, change the `/data` paths and bind host as appropriate. Tests use sanitised fixtures and exercise a loopback HTTP server through the official MCP client. No account is needed; live account diagnostics are opt-in.

This is a single-account, single-instance service. Keep the proxy and client on a private network or VPN and give the token only to authorised clients. TLS belongs at the reverse proxy. Logs contain endpoint labels, timing, outcomes and status codes, without credentials, request parameters, response bodies or audiobook contents. There is no telemetry or analytics. See [ARCHITECTURE.md](ARCHITECTURE.md) and [CAPABILITIES.md](CAPABILITIES.md).
