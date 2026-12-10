from __future__ import annotations

import os
from typing import Any
from unittest.mock import MagicMock

import pytest

from bambu_mcp.search import MAX_LIMIT, SITE_NAMES, SORT_KEYS, transport
from bambu_mcp.search.transport import SiteError
from bambu_mcp.server import search_models


# Fixtures representing realistic responses matching parser expectations
FAKE_MAKERWORLD_HIT = {
    "id": 101,
    "title": "Cable Clip MakerWorld",
    "slug": "cable-clip-mw",
    "designCreator": {
        "name": "MWDesigner",
        "handle": "mwdesigner",
    },
    "license": "BY-NC-SA",
    "likeCount": 150,
    "downloadCount": 350,
    "printCount": 42,
    "createTime": "2026-01-10T10:00:00Z",
    "cover": "https://makerworld.com/cover.png",
    "nsfw": False,
}

FAKE_MAKERWORLD_RESPONSE = {
    "hits": [FAKE_MAKERWORLD_HIT],
}

FAKE_PRINTABLES_ITEM = {
    "id": 202,
    "name": "Cable Clip Printables",
    "slug": "cable-clip-pr",
    "nsfw": False,
    "likesCount": 200,
    "downloadCount": 500,
    "makesCount": 88,
    "datePublished": "2026-02-15T12:00:00Z",
    "license": {
        "name": "Creative Commons Attribution",
        "abbreviation": "CC-BY",
    },
    "user": {
        "publicUsername": "PRDesigner",
        "handle": "prdesigner",
    },
    "image": {
        "filePath": "images/thumbs/clip.jpg",
    },
}

FAKE_PRINTABLES_RESPONSE = {
    "data": {
        "searchPrints2": {
            "items": [FAKE_PRINTABLES_ITEM],
        }
    }
}


@pytest.fixture
def mock_both_sites(monkeypatch: pytest.MonkeyPatch):
    """Mock transport GET and POST to return successful fake responses."""
    def fake_get_json(url: str, *, params: Any, timeout: float):
        if "bambulab.com" in url:
            return FAKE_MAKERWORLD_RESPONSE
        raise SiteError(f"Unexpected GET URL: {url}")

    def fake_post_json(url: str, *, payload: Any, timeout: float):
        if "printables.com" in url:
            return FAKE_PRINTABLES_RESPONSE
        raise SiteError(f"Unexpected POST URL: {url}")

    monkeypatch.setattr(transport, "get_json", fake_get_json)
    monkeypatch.setattr(transport, "post_json", fake_post_json)


def test_search_models_success_merged(mock_both_sites):
    """search_models merges results from MakerWorld and Printables sorted by downloads."""
    out = search_models("cable clip", limit=10)

    assert out["query"] == "cable clip"
    assert out["errors"] == []
    results = out["results"]
    assert len(results) == 2

    # Default sort is downloads descending: Printables (500) > MakerWorld (350)
    pr = results[0]
    mw = results[1]

    assert pr["site"] == "printables"
    assert pr["id"] == "202"
    assert pr["title"] == "Cable Clip Printables"
    assert pr["url"] == "https://www.printables.com/model/202-cable-clip-pr"
    assert pr["author"] == "PRDesigner"
    assert pr["license"] == "CC-BY"
    assert pr["downloads"] == 500
    assert pr["likes"] == 200
    assert pr["prints"] == 88
    assert pr["thumbnail"] == "https://media.printables.com/images/thumbs/clip.jpg"

    assert mw["site"] == "makerworld"
    assert mw["id"] == "101"
    assert mw["title"] == "Cable Clip MakerWorld"
    assert mw["url"] == "https://makerworld.com/en/models/101-cable-clip-mw"
    assert mw["author"] == "MWDesigner"
    assert mw["license"] == "CC-BY-NC-SA"
    assert mw["downloads"] == 350
    assert mw["likes"] == 150
    assert mw["prints"] == 42


def test_search_models_single_source(mock_both_sites):
    """Test filtering by specific source (makerworld or printables), case-insensitive."""
    mw_only = search_models("cable clip", source="makerworld")
    assert len(mw_only["results"]) == 1
    assert mw_only["results"][0]["site"] == "makerworld"
    assert mw_only["errors"] == []

    # Case-insensitive
    pr_only = search_models("cable clip", source="Printables")
    assert len(pr_only["results"]) == 1
    assert pr_only["results"][0]["site"] == "printables"
    assert pr_only["errors"] == []


def test_search_models_one_site_failing_partial_with_errors(monkeypatch: pytest.MonkeyPatch):
    """When one site fails, partial results are returned and failure is recorded in errors."""
    def failing_get_json(url: str, *, params: Any, timeout: float):
        raise SiteError("MakerWorld timeout: no answer within 10 s")

    def ok_post_json(url: str, *, payload: Any, timeout: float):
        return FAKE_PRINTABLES_RESPONSE

    monkeypatch.setattr(transport, "get_json", failing_get_json)
    monkeypatch.setattr(transport, "post_json", ok_post_json)

    out = search_models("cable clip")
    assert len(out["results"]) == 1
    assert out["results"][0]["site"] == "printables"
    assert len(out["errors"]) == 1
    assert out["errors"][0]["site"] == "makerworld"
    assert "MakerWorld timeout" in out["errors"][0]["message"]


def test_search_models_printables_failing_partial_with_errors(monkeypatch: pytest.MonkeyPatch):
    """When printables fails, MakerWorld results are returned and printables in errors."""
    def ok_get_json(url: str, *, params: Any, timeout: float):
        return FAKE_MAKERWORLD_RESPONSE

    def failing_post_json(url: str, *, payload: Any, timeout: float):
        raise SiteError("Printables GraphQL 500 server error")

    monkeypatch.setattr(transport, "get_json", ok_get_json)
    monkeypatch.setattr(transport, "post_json", failing_post_json)

    out = search_models("cable clip")
    assert len(out["results"]) == 1
    assert out["results"][0]["site"] == "makerworld"
    assert len(out["errors"]) == 1
    assert out["errors"][0]["site"] == "printables"
    assert "Printables GraphQL 500" in out["errors"][0]["message"]


def test_search_models_all_failing_raises_runtime_error(monkeypatch: pytest.MonkeyPatch):
    """When every searched site fails, RuntimeError is raised."""
    def failing_get_json(url: str, *, params: Any, timeout: float):
        raise SiteError("DNS lookup failed for MakerWorld")

    def failing_post_json(url: str, *, payload: Any, timeout: float):
        raise SiteError("Network unreachable for Printables")

    monkeypatch.setattr(transport, "get_json", failing_get_json)
    monkeypatch.setattr(transport, "post_json", failing_post_json)

    with pytest.raises(RuntimeError, match="Search failed on every site"):
        search_models("cable clip")

    # Single source failure also raises RuntimeError
    with pytest.raises(RuntimeError, match="Search failed on every site"):
        search_models("cable clip", source="makerworld")


def test_search_models_invalid_source():
    """Invalid source parameter raises ValueError."""
    with pytest.raises(ValueError, match="Invalid source 'thingiverse'"):
        search_models("cable clip", source="thingiverse")


def test_search_models_invalid_sort():
    """Invalid sort parameter raises ValueError."""
    with pytest.raises(ValueError, match="Invalid sort 'random'"):
        search_models("cable clip", sort="random")


def test_search_models_empty_query():
    """Empty query raises ValueError."""
    with pytest.raises(ValueError, match="the search query is empty"):
        search_models("   ")


def test_search_models_limit_clamp(monkeypatch: pytest.MonkeyPatch):
    """Limit is clamped to vendored MAX_LIMIT."""
    recorded_limit = []

    from bambu_mcp.search import core

    original_ask_sites = core._ask_sites

    def spy_ask_sites(query, sites, *, limit, sort, timeout):
        recorded_limit.append(limit)
        return original_ask_sites(query, sites, limit=limit, sort=sort, timeout=timeout)

    monkeypatch.setattr(core, "_ask_sites", spy_ask_sites)
    monkeypatch.setattr(transport, "get_json", lambda url, **kw: FAKE_MAKERWORLD_RESPONSE)
    monkeypatch.setattr(transport, "post_json", lambda url, **kw: FAKE_PRINTABLES_RESPONSE)

    search_models("cable clip", limit=100)
    assert recorded_limit[-1] == MAX_LIMIT

    search_models("cable clip", limit=-5)
    assert recorded_limit[-1] == 1


def test_search_models_sort_criteria(mock_both_sites):
    """Test likes, newest, and relevance sort behaviors."""
    # likes descending: Printables (200) > MakerWorld (150)
    out_likes = search_models("cable clip", sort="likes")
    assert out_likes["results"][0]["site"] == "printables"
    assert out_likes["results"][1]["site"] == "makerworld"

    # newest: Printables (2026-02-15) > MakerWorld (2026-01-10)
    out_newest = search_models("cable clip", sort="newest")
    assert out_newest["results"][0]["site"] == "printables"
    assert out_newest["results"][1]["site"] == "makerworld"

    # relevance: alternates sites
    out_rel = search_models("cable clip", sort="relevance")
    assert len(out_rel["results"]) == 2


def test_transport_urllib_error_formatting():
    """Test transport._describe converts various exceptions to informative reasons."""
    import socket
    import urllib.error

    reason_timeout = transport._describe(socket.timeout(), 10.0)
    assert "no answer within 10 s" in reason_timeout

    url_error_timeout = transport._describe(urllib.error.URLError(socket.timeout()), 5.0)
    assert "no answer within 5 s" in url_error_timeout

    url_error_conn = transport._describe(urllib.error.URLError("connection refused"), 5.0)
    assert "could not connect" in url_error_conn


def test_search_models_live():
    """Live search test hitting real MakerWorld and Printables endpoints.

    Skipped unless BAMBU_NET=1 is set.
    """
    if os.environ.get("BAMBU_NET") != "1":
        pytest.skip("Live search network test skipped unless BAMBU_NET=1 is set")

    out = search_models("cable clip", limit=5)
    assert out["query"] == "cable clip"
    assert len(out["results"]) >= 1
    first = out["results"][0]
    assert first["url"].startswith("https://")
    assert first["title"]
    assert first["site"] in ("makerworld", "printables")
