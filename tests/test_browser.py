"""Tests for the Playwright MCP client and the open_url fallback."""

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.web_reader import browser, tools
from custom_components.web_reader.browser import (
    BrowserAuthError,
    BrowserToolsError,
    async_check_browser,
    fetch_with_browser,
)
from custom_components.web_reader.const import (
    CONF_PLAYWRIGHT_API_KEY,
    CONF_PLAYWRIGHT_URL,
)

from .conftest import CONFIG

MCP_URL = "http://playwright.local:8931/mcp"
PAGE_URL = "https://a.com/"
ALL_TOOLS = ("browser_navigate", "browser_evaluate", "browser_close")
LONG_TEXT = "word " * 150


def _page(html: str, url: str = PAGE_URL) -> dict[str, Any]:
    text = f"### Result\n{json.dumps({'url': url, 'html': html})}\n### Ran Playwright code\n"
    return {"content": [{"type": "text", "text": text}]}


def _error(text: str) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": f"### Error\n{text}"}],
        "isError": True,
    }


class FakeMcp:
    """Playwright MCP server answering through the aiohttp mocker."""

    def __init__(
        self,
        mocker: AiohttpClientMocker,
        pages: list[dict[str, Any]],
        *,
        prefix: str = "",
        names: tuple[str, ...] = ALL_TOOLS,
        stream: bool = False,
    ) -> None:
        """Register the server."""
        self.pages = pages
        self.prefix = prefix
        self.names = names
        self.stream = stream
        self.calls: list[tuple[str, dict[str, Any]]] = []
        mocker.post(MCP_URL, side_effect=self.answer)
        mocker.delete(MCP_URL)

    async def answer(self, method: str, url: Any, data: dict) -> Any:
        """Answer one JSON-RPC message."""
        if "id" not in data:
            return AiohttpClientMockResponse(method, url, status=202)
        result: dict[str, Any] = {}
        if data["method"] == "tools/list":
            result = {"tools": [{"name": self.prefix + n} for n in self.names]}
        elif data["method"] == "tools/call":
            name = data["params"]["name"]
            self.calls.append((name, data["params"]["arguments"]))
            if name.endswith("browser_evaluate"):
                result = self.pages.pop(0)
        body = json.dumps({"jsonrpc": "2.0", "id": data["id"], "result": result})
        headers = {"Mcp-Session-Id": "s1", "Content-Type": "application/json"}
        if self.stream:
            headers["Content-Type"] = "text/event-stream; charset=utf-8"
            body = (
                f': ping\n\nevent: message\ndata: {{"method": "x"}}\n\ndata: {body}\n\n'
            )
        return AiohttpClientMockResponse(method, url, text=body, headers=headers)


async def _fetch(hass: HomeAssistant, api_key: str | None = None) -> dict[str, Any]:
    return await fetch_with_browser(
        hass, async_get_clientsession(hass), MCP_URL, api_key, PAGE_URL, 1000, 5
    )


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("prefix", ["", "playwright-"])
async def test_fetch_with_browser(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    prefix: str,
    stream: bool,
) -> None:
    """Test a page is read, and closed, within one session."""
    html = "<body><nav>Menu</nav><main>Grüße</main></body>"
    server = FakeMcp(
        aioclient_mock, [_page(html, "https://b.com/")], prefix=prefix, stream=stream
    )
    result = await _fetch(hass, "key")

    assert result == {"url": "https://b.com/", "content": "Grüße"}
    assert [name for name, _ in server.calls] == [prefix + n for n in ALL_TOOLS]
    assert server.calls[0][1] == {"url": PAGE_URL}
    requests = aioclient_mock.mock_calls
    assert all(headers["Authorization"] == "Bearer key" for *_, headers in requests)
    assert requests[-1][0].upper() == "DELETE"
    assert requests[-1][3]["Mcp-Session-Id"] == "s1"


async def test_fetch_with_browser_retries_after_navigation(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Test a page that reloads itself is read again."""
    lost = "Execution context was destroyed, most likely because of a navigation"
    FakeMcp(aioclient_mock, [_error(lost), _page("<p>Done</p>")])
    with patch.object(browser, "RETRY_DELAY", 0):
        assert (await _fetch(hass))["content"] == "Done"


async def test_fetch_with_browser_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Test browser errors are returned and the session is still closed."""
    server = FakeMcp(aioclient_mock, [_error("Target crashed")])
    result = await _fetch(hass)
    assert result == {"url": PAGE_URL, "error": "Browser failed: Target crashed"}
    assert server.calls[-1][0] == "browser_close"


async def test_check_browser_errors(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Test a wrong key and a server without browser tools are told apart."""
    session = async_get_clientsession(hass)
    FakeMcp(aioclient_mock, [], names=("get_time",))
    with pytest.raises(BrowserToolsError):
        await async_check_browser(session, MCP_URL, None, 5)

    aioclient_mock.clear_requests()
    aioclient_mock.post(MCP_URL, status=401)
    with pytest.raises(BrowserAuthError):
        await async_check_browser(session, MCP_URL, "wrong", 5)


@pytest.mark.parametrize(
    ("download", "rendered", "configured", "used", "expected"),
    [
        ({"content": "short"}, {"content": LONG_TEXT}, True, True, LONG_TEXT),
        ({"content": "short"}, {"error": "failed"}, True, True, "short"),
        ({"error": "HTTP 403"}, {"content": LONG_TEXT}, True, True, LONG_TEXT),
        ({"content": LONG_TEXT}, {}, True, False, LONG_TEXT),
        ({"content": "short"}, {}, False, False, "short"),
        ({"error": "HTTP 404", "permanent": True}, {}, True, False, None),
    ],
)
async def test_open_url_fallback(
    hass: HomeAssistant,
    download: dict[str, Any],
    rendered: dict[str, Any],
    configured: bool,
    used: bool,
    expected: str | None,
) -> None:
    """Test the browser is only used if it may help."""
    config = {**CONFIG, CONF_PLAYWRIGHT_URL: MCP_URL if configured else ""}
    config[CONF_PLAYWRIGHT_API_KEY] = "key"
    fetch_browser = AsyncMock(return_value={"url": PAGE_URL, **rendered})
    context = llm.LLMContext(
        platform="test", context=None, language="en", assistant=None, device_id=None
    )
    with (
        patch.object(
            tools,
            "fetch_page_content",
            AsyncMock(return_value={"url": PAGE_URL, **download}),
        ),
        patch.object(tools, "fetch_with_browser", fetch_browser),
    ):
        result = await tools.OpenUrlTool(config, MagicMock()).async_call(
            hass, llm.ToolInput("open_url", {"url": PAGE_URL}), context
        )
    assert fetch_browser.called is used
    if expected is None:
        assert result == {"url": PAGE_URL, "error": "HTTP 404"}
    else:
        assert result == {"url": PAGE_URL, "content": expected}
