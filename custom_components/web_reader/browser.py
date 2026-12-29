"""Playwright MCP client that reads pages in a real browser."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant

from .const import MAX_DOWNLOAD_BYTES
from .web_content import extract_text

_LOGGER = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-03-26"
NAVIGATE_TOOL = "browser_navigate"
EVALUATE_TOOL = "browser_evaluate"
CLOSE_TOOL = "browser_close"

# Time for closing the page and the session once the content is known
CLEANUP_TIMEOUT = 3

# Pause before reading again after the page navigated away during a read
RETRY_DELAY = 0.5

# Waits until the visible text stops changing (at most 8 s), then returns the
# HTML of what is visible
READ_PAGE_JS = """async () => {
  const size = () => (document.body ? document.body.innerText.length : 0);
  const end = Date.now() + 8000;
  let last = -1;
  let since = Date.now();
  while (Date.now() < end) {
    const now = size();
    if (now !== last) {
      last = now;
      since = Date.now();
    }
    const quiet = Date.now() - since;
    if (document.readyState !== "loading" && quiet >= (now >= 500 ? 1000 : 3000)) break;
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
  const hidden = "data-web-reader-hidden";
  for (const element of document.body.querySelectorAll("*")) {
    // Elements with "display: contents" have no box, but their children do
    if (!element.checkVisibility({ visibilityProperty: true }) &&
        getComputedStyle(element).display !== "contents") {
      element.setAttribute(hidden, "");
    }
  }
  const root = document.documentElement.cloneNode(true);
  root.querySelectorAll(`script,style,svg,noscript,template,link,iframe,[${hidden}]`)
    .forEach((element) => element.remove());
  return { url: location.href, html: root.outerHTML.slice(0, MAX_LENGTH) };
}""".replace("MAX_LENGTH", str(MAX_DOWNLOAD_BYTES))


class BrowserError(Exception):
    """The Playwright MCP server could not be used."""


class BrowserAuthError(BrowserError):
    """The Playwright MCP server rejected the API key."""


class BrowserToolsError(BrowserError):
    """The MCP server does not offer the Playwright tools."""


def _parse_message(content_type: str, text: str, request_id: int) -> dict[str, Any]:
    """Return the JSON-RPC response from a JSON or event stream body."""
    if content_type == "text/event-stream":
        bodies = [
            "\n".join(
                line[5:].removeprefix(" ")
                for line in event.split("\n")
                if line.startswith("data:")
            )
            for event in text.replace("\r\n", "\n").split("\n\n")
        ]
    else:
        bodies = [text]
    for body in bodies:
        if not body:
            continue
        try:
            message = json.loads(body)
        except ValueError as err:
            raise BrowserError("Invalid response from the MCP server") from err
        if isinstance(message, dict) and message.get("id") == request_id:
            return message
    raise BrowserError("No response from the MCP server")


def _parse_page(text: str) -> dict[str, str]:
    """Return the page from the text of a browser_evaluate result."""
    _, found, rest = text.partition("### Result\n")
    try:
        page, _ = json.JSONDecoder().raw_decode(rest)
    except ValueError as err:
        raise BrowserError("Unexpected result from the browser") from err
    if not found or not isinstance(page, dict) or not {"url", "html"} <= page.keys():
        raise BrowserError("Unexpected result from the browser")
    return page


class _McpSession:
    """One MCP session; the browser page only lives as long as the session."""

    def __init__(
        self, session: aiohttp.ClientSession, url: str, api_key: str | None
    ) -> None:
        """Initialize the session."""
        self._session = session
        self._url = url
        self._headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        if api_key:
            self._headers["Authorization"] = f"Bearer {api_key}"
        self._request_id = 0
        self._tools: dict[str, str] = {}

    async def _request(
        self, method: str, params: dict[str, Any], *, notification: bool = False
    ) -> dict[str, Any]:
        """Send a JSON-RPC message and return its result."""
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            self._request_id += 1
            message["id"] = self._request_id
        async with self._session.post(
            self._url, json=message, headers=self._headers
        ) as resp:
            if resp.status in (401, 403):
                raise BrowserAuthError(f"MCP server returned HTTP {resp.status}")
            if resp.status not in (200, 202):
                raise BrowserError(f"MCP server returned HTTP {resp.status}")
            if session_id := resp.headers.get("Mcp-Session-Id"):
                self._headers["Mcp-Session-Id"] = session_id
            if notification:
                return {}
            content_type = resp.headers.get("Content-Type", "").split(";")[0].strip()
            response = _parse_message(
                content_type.lower(), await resp.text(), self._request_id
            )
        if "error" in response:
            raise BrowserError(f"MCP error: {response['error']}")
        return response.get("result") or {}

    async def open(self) -> None:
        """Start the session and look up the Playwright tools."""
        await self._request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "web_reader", "version": "1"},
            },
        )
        await self._request("notifications/initialized", {}, notification=True)
        result = await self._request("tools/list", {})
        for tool in result.get("tools", []):
            for name in (NAVIGATE_TOOL, EVALUATE_TOOL, CLOSE_TOOL):
                # Gateways such as LiteLLM put the server name in front
                if tool["name"] == name or tool["name"].endswith(
                    (f"-{name}", f"_{name}")
                ):
                    self._tools[name] = tool["name"]
        if not {NAVIGATE_TOOL, EVALUATE_TOOL} <= self._tools.keys():
            raise BrowserToolsError("The MCP server has no Playwright tools")

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        """Call a tool and return its text."""
        result = await self._request(
            "tools/call", {"name": self._tools[name], "arguments": arguments}
        )
        text = "\n".join(
            part.get("text", "")
            for part in result.get("content", [])
            if part.get("type") == "text"
        )
        if result.get("isError"):
            raise BrowserError(text.removeprefix("### Error\n").strip()[:300])
        return text

    async def close(self) -> None:
        """Close the page and end the session."""
        with suppress(BrowserError, aiohttp.ClientError, TimeoutError):
            async with asyncio.timeout(CLEANUP_TIMEOUT):
                if CLOSE_TOOL in self._tools:
                    await self.call(CLOSE_TOOL, {})
                if "Mcp-Session-Id" in self._headers:
                    async with self._session.delete(self._url, headers=self._headers):
                        pass


async def async_check_browser(
    session: aiohttp.ClientSession, url: str, api_key: str | None, timeout: float
) -> None:
    """Raise if the MCP server cannot be reached or has no Playwright tools."""
    mcp = _McpSession(session, url, api_key)
    try:
        async with asyncio.timeout(timeout):
            await mcp.open()
    finally:
        await mcp.close()


async def _read_page(mcp: _McpSession) -> dict[str, str]:
    """Read the open page, again if it navigates away in the meantime."""
    while True:
        try:
            return _parse_page(
                await mcp.call(EVALUATE_TOOL, {"function": READ_PAGE_JS})
            )
        except BrowserError as err:
            message = str(err).lower()
            if "navigat" not in message and "context was destroyed" not in message:
                raise
        await asyncio.sleep(RETRY_DELAY)


async def fetch_with_browser(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    mcp_url: str,
    api_key: str | None,
    url: str,
    max_length: int,
    timeout: float,
) -> dict[str, Any]:
    """Open a URL in the browser and return the extracted text.

    Returns {"url", "content"} on success or {"url", "error"} on failure.
    """
    mcp = _McpSession(session, mcp_url, api_key)
    try:
        async with asyncio.timeout(timeout):
            await mcp.open()
            await mcp.call(NAVIGATE_TOOL, {"url": url})
            page = await _read_page(mcp)
    except TimeoutError:
        return {"url": url, "error": "Browser timed out"}
    except (aiohttp.ClientError, BrowserError) as err:
        _LOGGER.debug("Browser could not read %s: %s", url, err)
        return {"url": url, "error": f"Browser failed: {err!s}"}
    finally:
        await mcp.close()

    text = await hass.async_add_executor_job(
        extract_text, page["html"].encode(errors="replace"), "utf-8", max_length
    )
    if not text:
        return {"url": page["url"], "error": "No text content extracted"}
    return {"url": page["url"], "content": text}
