import asyncio
import socket
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest
import uvicorn
from conftest import ASIN, AT, TOKEN
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from audible_mcp.auth import OperationError
from audible_mcp.server import create_app
from audible_mcp.upstream import AudibleAPI


@asynccontextmanager
async def http_server(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                lifespan="on",
                log_config=None,
                access_log=False,
                ws="none",
            )
        )
        runner = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if runner.done():
                        await runner
                        pytest.fail("Test server could not start")
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            await runner


async def test_authenticated_http_sdk_tools_and_validation(settings, store, book):
    store.apply_sync([book()], True, None, None, {}, AT)
    api = AudibleAPI(settings, store.bind_account)
    api.search = AsyncMock(return_value=[book("B000TEST02", title="Live Test")])
    api.recommendations = AsyncMock(side_effect=OperationError("upstream_http_404"))
    async with http_server(create_app(settings, store, api, auto_sync=False)) as url:
        async with (
            httpx.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"}) as http,
            streamable_http_client(f"{url}/mcp", http_client=http) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            init = await session.initialize()
            assert "untrusted data" in init.instructions
            tools = (await session.list_tools()).tools
            assert len(tools) == 21 and all(t.annotations.readOnlyHint for t in tools)
            assert {t.name for t in tools} >= {
                "get_library",
                "get_capabilities",
                "get_audible_recommendations",
                "discover_audiobooks",
            }
            library = await session.call_tool("get_library", {"filters": {"status": "unstarted"}})
            assert not library.isError and library.structuredContent["items"][0]["asin"] == ASIN
            result = await session.call_tool(
                "search_catalogue", {"filters": {"author": "Test Author"}}
            )
            assert result.structuredContent["items"][0]["title"] == "Live Test"
            evidence = await session.call_tool("get_preference_evidence", {"limit": 15})
            assert not evidence.isError and evidence.structuredContent["effective_limit"] == 8
            native = await session.call_tool("get_audible_recommendations")
            assert not native.isError and "error" not in native.structuredContent
            assert native.structuredContent["next_tool"] == "discover_audiobooks"
            assert native.structuredContent["upstream_error"] == "upstream_http_404"
            for name, args in (
                ("get_library", {"limit": 0}),
                ("discover_audiobooks", {"seed_asins": [ASIN] * 4}),
                ("get_book_details", {"asin": "../auth/audible.json"}),
                ("search_catalogue", {"filters": {"category_id": "12 OR 1"}}),
                ("search_catalogue", {"filters": {"url": "https://example.org"}}),
            ):
                assert (await session.call_tool(name, args)).isError


async def test_gate_protects_all_mcp_methods_and_validates_host_origin(settings, store):
    api = AudibleAPI(settings, store.bind_account)
    async with http_server(create_app(settings, store, api, auto_sync=False)) as url:
        async with httpx.AsyncClient(base_url=url) as http:
            for method in ("GET", "HEAD", "POST", "DELETE", "OPTIONS"):
                assert (await http.request(method, "/mcp")).status_code == 401
            assert (await http.get("/mcp/")).status_code == 401
            assert (await http.get("/healthz")).json() == {"status": "ok"}
            assert (await http.get("/readyz")).json() == {"status": "ready"}
            headers = {"Authorization": f"Bearer {TOKEN}"}
            assert (
                await http.get("/mcp", headers=headers | {"Host": "attacker.test"})
            ).status_code == 421
            assert (await http.get("/mcp", headers=headers | {"Origin": "null"})).status_code == 403
            assert (
                await http.get("/mcp", headers={"Authorization": "Bearer wrong"})
            ).status_code == 401
            oversized = await http.post(
                "/mcp",
                content=b"x" * (64 * 1024 + 1),
                headers=headers
                | {
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
            )
            assert oversized.status_code == 413
