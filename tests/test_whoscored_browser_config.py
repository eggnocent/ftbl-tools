import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.scraper import whoscored_http, whoscored_match_context


@pytest.mark.parametrize("raw", [None, "", "  "])
def test_proxy_is_optional(monkeypatch, raw):
    monkeypatch.delenv("WHOSCORED_PROXY", raising=False)
    if raw is not None:
        monkeypatch.setenv("WHOSCORED_PROXY", raw)
    assert whoscored_http.ws_proxy_config() is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (" http://proxy.example:8080 ", {"server": "http://proxy.example:8080"}),
        ("http://proxy.example", {"server": "http://proxy.example"}),
        ("socks5://localhost:1080", {"server": "socks5://localhost:1080"}),
        ("http://[::1]:8080", {"server": "http://[::1]:8080"}),
        (
            "http://user%40example:p%3Ass%2Bword@proxy.example:8080",
            {"server": "http://proxy.example:8080", "username": "user@example", "password": "p:ss+word"},
        ),
        (
            "http://user@proxy.example:8080",
            {"server": "http://proxy.example:8080", "username": "user", "password": ""},
        ),
    ],
)
def test_proxy_url_conversion(monkeypatch, raw, expected):
    monkeypatch.setenv("WHOSCORED_PROXY", raw)
    assert whoscored_http.ws_proxy_config() == expected


@pytest.mark.parametrize(
    "raw",
    [
        "proxy.example:8080",
        "http://",
        "ftp://proxy.example:8080",
        "http://user:secret@proxy.example:bad",
        "http://user:secret@proxy.example:99999",
        "http://user:secret@[::1",
        "http://proxy.example:8080/path",
    ],
)
def test_invalid_proxy_has_actionable_error_without_credentials(monkeypatch, raw):
    monkeypatch.setenv("WHOSCORED_PROXY", raw)
    with pytest.raises(ValueError, match="WHOSCORED_PROXY") as caught:
        whoscored_http.ws_proxy_config()
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize("path", ["team_stats", "match_context", "discovery"])
@pytest.mark.parametrize("proxy", [None, "http://user:pass@proxy.example:8080"])
def test_browser_paths_use_proxy_and_native_user_agent(monkeypatch, path, proxy):
    api = pytest.importorskip("playwright.async_api")
    monkeypatch.delenv("WHOSCORED_PROXY", raising=False)
    if proxy:
        monkeypatch.setenv("WHOSCORED_PROXY", proxy)

    # Stop before navigation: exercise each real browser setup without network.
    class SetupComplete(Exception):
        pass

    context = AsyncMock()
    context.new_page.side_effect = SetupComplete
    browser = AsyncMock()
    browser.new_context.return_value = context
    playwright = MagicMock()
    playwright.firefox.launch = AsyncMock(return_value=browser)
    manager = MagicMock()
    manager.start = AsyncMock(return_value=playwright)
    manager.__aenter__ = AsyncMock(return_value=playwright)
    manager.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(api, "async_playwright", lambda: manager)
    for name in ("_pw", "_browser", "_context", "_page"):
        monkeypatch.setattr(whoscored_http, name, None)

    if path == "team_stats":
        operation = whoscored_http._async_init()
    elif path == "match_context":
        operation = whoscored_match_context._scrape_async("https://www.whoscored.com/matches/1/show/test")
    else:
        operation = whoscored_match_context._discover_match_url_async("Home", "Away", None)
    with pytest.raises(SetupComplete):
        asyncio.run(operation)

    expected = {"server": "http://proxy.example:8080", "username": "user", "password": "pass"} if proxy else None
    playwright.firefox.launch.assert_awaited_once_with(headless=True, proxy=expected)
    assert "user_agent" not in browser.new_context.call_args.kwargs
