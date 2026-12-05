import asyncio
import logging
import stat
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from audible import AsyncClient, Authenticator
from conftest import ASIN, AT
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import ValidationError

from audible_mcp.auth import OperationError, account_key, external_browser, load_auth, save_auth
from audible_mcp.cli import configure_logging
from audible_mcp.config import Settings
from audible_mcp.parsing import parse_book, playback, statistics
from audible_mcp.sync import synchronize
from audible_mcp.upstream import AudibleAPI, payload, retry_after


def fake_auth():
    return Authenticator.from_dict(
        {
            "customer_info": {"user_id": "sanitised-user"},
            "device_info": {"device_serial_number": "sanitised-device"},
            "locale_code": "uk",
            "adp_token": "{enc:TEST}{key:TEST}{iv:TEST}{name:TEST}{serial:Mg==}",
            "device_private_key": "-----BEGIN PRIVATE KEY-----\nTEST\n-----END PRIVATE KEY-----\n",
            "access_token": "Atna|test-only-access",
            "refresh_token": "Atnr|test-only-refresh",
            "expires": 1,
        }
    )


def test_auth_file_atomic_permissions_and_integrity(settings, monkeypatch):
    path = settings.audible_auth_file
    save_auth(path, fake_auth())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert account_key(load_auth(path, "uk")) == account_key(fake_auth())
    first = path.read_bytes()
    with monkeypatch.context() as patch:

        def fail(*_args):
            raise OSError("simulated fs failure")

        patch.setattr("audible_mcp.auth.os.replace", fail)
        with pytest.raises(OSError):
            save_auth(path, fake_auth())
    assert path.read_bytes() == first
    assert list(path.parent.iterdir()) == [path]
    with pytest.raises(OperationError, match="auth_marketplace_mismatch"):
        load_auth(path, "us")
    path.chmod(0o644)
    with pytest.raises(OperationError, match="insecure_auth_file"):
        load_auth(path, "uk")


def test_refresh_persists_and_reuses_existing_device(settings, store, monkeypatch):
    def refresh(self):
        self.access_token = "Atna|refreshed-test-only-access"
        self.expires = (datetime.now(UTC) + timedelta(hours=1)).timestamp()

    monkeypatch.setattr(Authenticator, "refresh_access_token", refresh)
    save_auth(settings.audible_auth_file, fake_auth())
    api = AudibleAPI(settings, store.bind_account)
    api._load_or_refresh()
    restored = load_auth(settings.audible_auth_file, "uk")
    assert restored.access_token == "Atna|refreshed-test-only-access"
    assert restored.device_info["device_serial_number"] == "sanitised-device"
    assert store.state("account") == account_key(restored)
    with pytest.raises(OperationError, match="database_account_mismatch"):
        store.bind_account("another-account")


def test_config_and_redaction(capsys, tmp_path):
    token_path = tmp_path / "token"
    token_path.write_text("abcdefghijklmnopqrstuvwxyz-0123456789\n")
    settings = Settings(_env_file=None, mcp_auth_token_file=token_path)
    assert settings.service_token().startswith(b"abc")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, mcp_allowed_hosts="*")
    with pytest.raises(ValueError, match="strong MCP_AUTH_TOKEN"):
        Settings(_env_file=None, mcp_auth_token="short").service_token()
    root, libs = (
        logging.getLogger(),
        [
            logging.getLogger(name)
            for name in (
                "audible",
                "httpx",
                "httpcore",
                "mcp",
                "sse_starlette",
                "uvicorn.access",
            )
        ],
    )
    old = [(logger, logger.handlers[:], logger.level, logger.propagate) for logger in [root, *libs]]
    try:
        configure_logging("DEBUG")
        logging.getLogger("audible.client").critical("secret device credentials")
        logging.getLogger("httpx").error("secret cookie content")
        logging.getLogger("audible_mcp").info("event=upstream status=401")
        stderr = capsys.readouterr().err
        assert "status=401" in stderr and "secret" not in stderr
    finally:
        for logger, handlers, level, propagate in old:
            logger.handlers[:] = handlers
            logger.setLevel(level)
            logger.propagate = propagate


def test_metadata_missing_values_and_entitlements():
    missing = parse_book(
        {"asin": ASIN, "authors": "garbage", "percent_complete": True}, "uk", AT, library=True
    )
    assert missing.title is None and missing.authors is None and missing.percent_complete is None
    assert missing.is_finished is None and missing.listening_status == "unknown"
    assert missing.product_url == f"https://www.audible.co.uk/pd/{ASIN}"
    data = {
        "asin": ASIN,
        "origin_type": "Purchase",
        "is_ayce": True,
        "percent_complete": 100,
        "is_finished": False,
        "is_buyable": False,
        "language": "english",
        "provided_review": {"body": "<p>Untrusted</p>", "ratings": {"overall_rating": 4}},
        "library_status": {"date_added": "2025-03-30T13:00:00+01:00"},
        "plans": [{"plan_name": "Audible-AYCL", "end_date": "2099-01-01T00:00:00Z"}],
    }
    book = parse_book(data, "uk", AT, library=True)
    assert book.ownership == "purchased" and book.audible_plus is True
    assert book.buyable is False and book.listening_status == "apparently_completed"
    assert book.personal_rating == 4 and book.personal_review == "Untrusted"
    assert book.date_added == "2025-03-30T12:00:00.000000+00:00"
    assert (
        parse_book(data | {"origin_type": "Subscription"}, "uk", AT, library=True).ownership
        == "subscription"
    )
    assert parse_book(data | {"plans": []}, "uk", AT).audible_plus is None
    assert parse_book(data, "uk", AT).personal_rating is None


def test_stats_and_positions_allow_missing_but_preserve_zero():
    assert playback({"last_position_heard": {"position_ms": "0"}}) == (0, None)
    assert playback({"last_position_heard": {"status": "DoesNotExist", "position_ms": 0}}) == (
        None,
        None,
    )
    result = statistics(
        {},
        {
            "aggregated_monthly_listening_stats": [
                {"interval_identifier": "2026-01", "aggregated_sum": "1.20e6"},
                {"interval_identifier": "2026-02", "aggregated_sum": 0},
                {"interval_identifier": "2026-03", "aggregated_sum": None},
            ],
            "aggregated_total_listening_stats": {"aggregated_sum": 0},
        },
    )
    assert result == {
        "daily_duration_ms": {},
        "monthly_duration_ms": {"2026-01": 1200000, "2026-02": 0},
        "lifetime_duration_ms": 0,
    }


@pytest.mark.parametrize("variant", ["complete", "partial", "duplicate", "missing_total"])
async def test_library_pagination(settings, variant):
    api = AudibleAPI(settings, lambda _: None)
    total = {} if variant == "missing_total" else {"total-count": "101"}
    first = [{"asin": f"B{i:09}"} for i in range(100)]
    second = {
        "complete": [{"asin": ASIN}],
        "partial": [],
        "duplicate": [first[0]],
        "missing_total": [{"asin": ASIN}],
    }[variant]
    api._get = AsyncMock(side_effect=[({"items": first}, total), ({"items": second}, total)])
    if variant in {"partial", "duplicate"}:
        with pytest.raises(OperationError):
            await api.library()
    else:
        books, confirmed = await api.library()
        assert len(books) == 101 and confirmed is (variant == "complete")
    assert [call.kwargs["page"] for call in api._get.await_args_list] == [1, 2]


async def test_verified_catalogue_envelopes(settings):
    api = AudibleAPI(settings, lambda _: None)
    api._get = AsyncMock(
        side_effect=[
            ({"similar_products": [{"asin": ASIN}]}, {}),
            ({"product": {"asin": ASIN}}, {}),
            ({"products": [{"asin": ASIN}]}, {}),
        ]
    )
    assert (await api.similar(ASIN, "NextInSameSeries"))[0].asin == ASIN
    assert (await api.product(ASIN))[0].asin == ASIN
    assert (await api.search(title="Example"))[0].asin == ASIN


async def test_rate_limit_and_retry_after(settings, caplog):
    api = AudibleAPI(settings, lambda _: None)
    get = AsyncMock(return_value=(429, httpx.Headers({"Retry-After": "120"}), None))
    api._client = AsyncMock(return_value=SimpleNamespace(get=get))
    with pytest.raises(OperationError, match="upstream_retry_deferred"):
        await api.search(title="private title")
    assert get.await_count == 1
    with pytest.raises(OperationError, match="upstream_retry_deferred"):
        await api.auth_probe()
    assert get.await_count == 1
    assert "private title" not in caplog.text
    assert retry_after("invalid") == 0 and retry_after("45") == 45
    assert retry_after("Fri, 01 Jan 2100 00:00:00 GMT") > 0


async def test_transient_network_backoff_then_success(settings, monkeypatch):
    api = AudibleAPI(settings, lambda _: None)
    sleeps = []
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr("audible_mcp.upstream.asyncio.sleep", fake_sleep)
    monkeypatch.setattr(api, "_pace", AsyncMock())
    client = SimpleNamespace(
        get=AsyncMock(
            side_effect=[
                httpx.ReadTimeout("private"),
                (200, httpx.Headers(), {"items": []}),
            ]
        )
    )
    api._client = AsyncMock(return_value=client)
    await api.auth_probe()
    assert 0.5 <= sleeps[0] <= 0.9 and api.auth_state == "operational"
    assert payload(httpx.Response(200, text="not JSON"))[2] is None


async def test_invalid_live_auth_sanitises_server_error(settings):
    api = AudibleAPI(settings, lambda _: None)
    client = SimpleNamespace(get=AsyncMock(return_value=(403, httpx.Headers(), None)))
    api._client = AsyncMock(return_value=client)
    with pytest.raises(OperationError, match="auth_rejected"):
        await api.auth_probe()
    assert api.auth_state == "auth_rejected" and api.last_auth_check_at


async def test_signed_sdk_adapter_to_sqlite_with_mock_transport(settings, store):
    auth = fake_auth()
    auth.expires = (datetime.now(UTC) + timedelta(hours=1)).timestamp()
    auth.device_private_key = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )
    api = AudibleAPI(settings, store.bind_account)

    def route(request):
        assert request.method == "GET" and request.url.host == "api.audible.co.uk"
        assert request.headers["x-adp-token"] == auth.adp_token
        assert request.headers.get("x-adp-signature")
        path = request.url.path
        if path == "/1.0/library":
            return httpx.Response(
                200,
                headers={"total-count": "1"},
                json={
                    "items": [
                        {
                            "asin": ASIN,
                            "title": "Mock signed book",
                            "is_finished": False,
                            "origin_type": "Subscription",
                            "percent_complete": 17,
                        },
                    ]
                },
            )
        if path == "/1.0/annotations/lastpositions":
            assert request.url.params["asins"] == ASIN
            return httpx.Response(
                200,
                json={
                    "asin_last_position_heard_annots": [
                        {"asin": ASIN, "last_position_heard": {"position_ms": 443000}},
                    ]
                },
            )
        if path == "/1.0/stats/status/finished":
            return httpx.Response(200, json={"mark_as_finished_status_list": []})
        if path == "/1.0/stats/aggregates":
            return httpx.Response(
                200, json={"aggregated_total_listening_stats": {"aggregated_sum": 92000}}
            )
        assert path == "/1.0/wishlist" and request.url.params["page"] == "0"
        return httpx.Response(200, json={"products": []})

    api.client = AsyncClient(auth, transport=httpx.MockTransport(route), response_callback=payload)
    try:
        assert (await synchronize(api, store))["errors"] == {}
    finally:
        await api.close()
    cached, active = store.book(ASIN)
    assert active and cached.position_ms == 443000 and cached.ownership == "subscription"
    assert store.state("stats")["lifetime_duration_ms"] == 92000


def test_browser_paste_requires_expected_amazon_host(monkeypatch, capsys):
    signin = "https://www.amazon.co.uk/ap/signin?openid.return_to=https%3A%2F%2Fwww.amazon.co.uk%2Fap%2Fmaplanding"
    good = "https://www.amazon.co.uk/ap/maplanding?openid.oa2.authorization_code=test-only"
    urls = iter((good.replace("www.amazon.co.uk", "elsewhere.test"), good))
    monkeypatch.setattr("audible_mcp.auth.os.isatty", lambda _: True)
    monkeypatch.setattr("audible_mcp.auth.getpass", lambda _: next(urls))
    assert external_browser(signin) == good
    assert "elsewhere.test" not in capsys.readouterr().out
