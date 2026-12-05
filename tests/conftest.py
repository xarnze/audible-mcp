from collections.abc import Callable

import pytest

from audible_mcp.config import Settings
from audible_mcp.models import Book
from audible_mcp.parsing import parse_book
from audible_mcp.store import Store

AT = "2026-01-10T12:00:00.000000+00:00"
ASIN = "B000TEST01"
TOKEN = "mock_test_only_token_03874993082730"


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        database_path=tmp_path / "library.db",
        audible_auth_file=tmp_path / "auth" / "audible.json",
        mcp_auth_token=TOKEN,
    )


@pytest.fixture
def store(settings):
    storage = Store(settings.database_path, settings.audible_marketplace)
    storage.initialize()
    return storage


@pytest.fixture
def book() -> Callable[..., Book]:
    def make(asin=ASIN, **updates):
        return parse_book(
            {
                "asin": asin,
                "title": "A Mock Audiobook",
                "origin_type": "Purchase",
                "is_finished": False,
                "percent_complete": 0,
                "authors": [{"name": "Test Author"}],
            },
            "uk",
            AT,
            library=True,
        ).model_copy(update=updates)

    return make
