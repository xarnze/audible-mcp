import argparse
import asyncio
import json
import logging
import os
import sqlite3
from pathlib import Path

import httpx
import uvicorn
from audible import Authenticator
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from pydantic import ValidationError

from .auth import (
    OperationError,
    account_key,
    external_browser,
    fsync_directory,
    lease,
    load_auth,
    save_auth,
)
from .config import Settings
from .importer import import_history
from .server import CAPABILITIES, create_app
from .store import Store
from .sync import synchronize
from .upstream import AudibleAPI


def configure_logging(level: str) -> None:
    # The upstream library's debug mode can emit URLs, bodies, and credentials.
    # Only our fixed-field application records and Uvicorn lifecycle are emitted.
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    for name in ("audible", "httpx", "httpcore", "mcp", "sse_starlette", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers[:] = [logging.NullHandler()]
        logger.propagate = False


def emit(data) -> None:
    print(json.dumps(data, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="audible-mcp")
    commands = parser.add_subparsers(dest="command", required=True)
    auth = commands.add_parser("auth", help="Manage the Audible device registration")
    auth_commands = auth.add_subparsers(dest="action", required=True)
    login = auth_commands.add_parser("login", help="Register via Amazon in an external browser")
    login.add_argument("--marketplace", help="Must match AUDIBLE_MARKETPLACE; default: uk")
    login.add_argument("--replace", action="store_true", help="Explicitly reauthenticate")
    auth_commands.add_parser("status", help="Probe Audible authentication")
    logout = auth_commands.add_parser(
        "logout", help="Deregister and remove local Audible credentials"
    )
    logout.add_argument("--local-only", action="store_true", help="Forget local credentials only")
    commands.add_parser("serve", help="Run the authenticated Streamable HTTP service")
    commands.add_parser("sync", help="Fetch a complete library snapshot and optional account data")
    doctor = commands.add_parser("doctor", help="Check storage, auth, configuration and MCP")
    doctor.add_argument("--live", action="store_true", help="Probe additional Audible endpoints")
    doctor.add_argument(
        "--mcp-url", help="Optional live MCP URL (sends the configured service token)"
    )
    history = commands.add_parser(
        "import-history", help="Validate/import an Amazon Audible export ZIP"
    )
    history.add_argument("path", type=Path)
    history.add_argument("--dry-run", action="store_true")
    history.add_argument(
        "--profile", default="Account Holder", help="Legacy listening export profile folder"
    )
    return parser


def auth_admin(args, settings: Settings, store: Store) -> int:
    auth_path = settings.audible_auth_file
    with (
        lease(Path(f"{store.path}.service.lockfile")),
        lease(Path(f"{store.path}.sync.lockfile")),
        lease(Path(f"{auth_path}.lockfile")),
    ):
        if args.action == "login":
            if args.marketplace and args.marketplace.lower() != settings.audible_marketplace:
                raise OperationError("marketplace_must_match_AUDIBLE_MARKETPLACE")
            serial = None
            if auth_path.exists() or auth_path.is_symlink():
                if not args.replace:
                    raise OperationError("auth_exists_use_status_or_login_replace")
                try:
                    previous = load_auth(auth_path, settings.audible_marketplace)
                    serial = (previous.device_info or {}).get("device_serial_number")
                except OperationError as exc:
                    if str(exc) not in {"invalid_auth_state", "auth_missing_account_identity"}:
                        raise
            try:
                auth = Authenticator.from_login_external(
                    settings.audible_marketplace,
                    serial=serial,
                    login_url_callback=external_browser,
                )
            except OperationError:
                raise
            except Exception:
                raise OperationError("browser_login_or_registration_failed") from None
            store.bind_account(account_key(auth))
            save_auth(auth_path, auth)
            emit({"status": "saved", "marketplace": settings.audible_marketplace})
        else:
            if not args.local_only:
                auth = load_auth(auth_path, settings.audible_marketplace)
                try:
                    auth.deregister_device()
                except Exception:
                    raise OperationError(
                        "deregistration_failed_use_logout_local_only_if_needed"
                    ) from None
            auth_path.unlink(missing_ok=True)
            if auth_path.parent.exists():
                fsync_directory(auth_path.parent)
            emit({"status": "logged_out", "cached_data_retained": True})
    return 0


async def diagnose(args, settings: Settings, store: Store, api: AudibleAPI) -> int:
    with store.connect() as db:
        database_ok = db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        journal_mode = db.execute("PRAGMA journal_mode").fetchone()[0]
    outcome = {"database_ok": database_ok, "journal_mode": journal_mode}
    outcome.update(marketplace=settings.audible_marketplace, capabilities=CAPABILITIES)
    try:
        settings.service_token()
        settings.origins
        settings.hosts
        outcome["mcp_configuration"] = "ok"
    except ValueError as exc:
        outcome["mcp_configuration"] = str(exc)
    try:
        await api.auth_probe()
        outcome["audible_auth"] = "operational"
    except OperationError as exc:
        outcome["audible_auth"] = str(exc)
    if args.live and outcome["audible_auth"] == "operational":
        probes = [
            ("library", api.library()),
            ("wishlist", api.wishlist()),
            ("stats", api.stats()),
            ("finished", api.finished()),
            ("catalogue", api.search(keywords="Sherlock Holmes")),
            ("product", api.product("B0052EFCH0")),
            ("similar", api.similar("B0052EFCH0", "RawSimilarities")),
            ("recommendations", api.recommendations()),
        ]
        reports = await asyncio.gather(*(call for _, call in probes), return_exceptions=True)
        upstream = {}
        for (name, _), result in zip(probes, reports, strict=True):
            if isinstance(result, Exception):
                upstream[name] = (
                    str(result) if isinstance(result, OperationError) else "probe_failed"
                )
            elif name == "stats":
                upstream[name] = {
                    part: "present"
                    if result[f"{part}_duration_ms"]
                    or (part == "lifetime" and result[f"{part}_duration_ms"] == 0)
                    else "not_returned"
                    for part in ("daily", "monthly", "lifetime")
                }
            else:
                upstream[name] = "shape_ok"
        library = reports[0]
        if isinstance(library, tuple) and library[0]:
            try:
                positions = await api.positions([book.asin for book in library[0][:3]])
                upstream["positions"] = (
                    "shape_ok" if positions else "no_positions_returned_for_sample"
                )
            except OperationError as exc:
                upstream["positions"] = str(exc)
        outcome["upstream_probes"] = upstream
    if args.mcp_url and outcome["mcp_configuration"] == "ok":
        try:
            async with (
                httpx.AsyncClient(
                    headers={"Authorization": f"Bearer {settings.service_token().decode()}"},
                    timeout=15,
                    follow_redirects=False,
                ) as http,
                streamable_http_client(args.mcp_url, http_client=http) as (read, write, _),
                ClientSession(read, write) as session,
                asyncio.timeout(20),
            ):
                await session.initialize()
                tools = await session.list_tools()
                result = await session.call_tool("get_sync_status")
                outcome["mcp_probe"] = (
                    "ok"
                    if tools.tools and not result.isError and result.structuredContent
                    else "probe_failed"
                )
        except Exception:
            outcome["mcp_probe"] = "probe_failed"
    emit(outcome)
    return int(
        not (
            database_ok
            and outcome["mcp_configuration"] == "ok"
            and outcome["audible_auth"] == "operational"
            and outcome.get("mcp_probe", "ok") == "ok"
        )
    )


async def run_remote(args, settings: Settings, store: Store, api: AudibleAPI) -> int:
    try:
        if args.command == "sync":
            outcome = await synchronize(api, store)
            emit(outcome)
            return int("library" in outcome["errors"])
        if args.command == "doctor":
            return await diagnose(args, settings, store, api)
        await api.auth_probe()
        emit(
            {
                "status": api.auth_state,
                "marketplace": settings.audible_marketplace,
                "checked_at": api.last_auth_check_at,
            }
        )
        return 0
    finally:
        await api.close()


def main() -> int:
    args = build_parser().parse_args()
    os.umask(0o077)
    try:
        settings = Settings()
        configure_logging(settings.log_level)
        store = Store(settings.database_path, settings.audible_marketplace)
        api = AudibleAPI(settings, store.bind_account)
        if args.command == "serve":
            app = create_app(settings, store, api)
            uvicorn.run(
                app,
                host=settings.mcp_host,
                port=settings.mcp_port,
                access_log=False,
                log_config=None,
                proxy_headers=False,
                timeout_graceful_shutdown=15,
                ws="none",
                limit_concurrency=64,
                lifespan="on",
            )
            return 0
        if args.command == "import-history" and args.dry_run:
            emit(
                import_history(
                    args.path,
                    None,
                    profile=args.profile,
                    dry_run=True,
                    marketplace=settings.audible_marketplace,
                )
            )
            return 0
        store.initialize()
        if args.command == "import-history":
            emit(
                import_history(
                    args.path, store, profile=args.profile, marketplace=settings.audible_marketplace
                )
            )
            return 0
        if args.command == "auth" and args.action in {"login", "logout"}:
            return auth_admin(args, settings, store)
        return asyncio.run(run_remote(args, settings, store, api))
    except ValidationError as exc:
        emit(
            {
                "error": "invalid_configuration",
                "fields": [
                    {"field": ".".join(map(str, e["loc"])), "type": e["type"]}
                    for e in exc.errors(
                        include_input=False, include_context=False, include_url=False
                    )
                ],
            }
        )
    except (OperationError, ValueError) as exc:
        emit({"error": str(exc)})
    except (OSError, sqlite3.Error):
        emit({"error": "local_storage_or_socket_error"})
    except (KeyboardInterrupt, EOFError):
        emit({"error": "interrupted"})
    return 1
