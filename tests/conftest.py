import json
from pathlib import Path

import pytest

from arb.registry import TeamRegistry

FIXTURES_DIR = Path(__file__).parent / "fixtures"
CASSETTES_DIR = Path(__file__).parent / "cassettes"


@pytest.fixture(scope="session")
def team_registry() -> TeamRegistry:
    return TeamRegistry.from_file()


@pytest.fixture(scope="session")
def sample_polymarket_event() -> dict:
    return json.loads((FIXTURES_DIR / "sample_polymarket_event.json").read_text())


@pytest.fixture(scope="session")
def sample_kambi_event() -> dict:
    return json.loads((FIXTURES_DIR / "sample_kambi_event.json").read_text())


@pytest.fixture(scope="module")
def vcr_config():
    return {
        "filter_headers": ["authorization", "POLY-API-KEY"],
        "filter_query_parameters": ["api_key"],
        "record_mode": "none",
        "cassette_library_dir": str(CASSETTES_DIR),
    }
