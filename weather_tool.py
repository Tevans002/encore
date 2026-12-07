"""Synchronous wrapper around the public Open-Meteo MCP server (Forecast FM).

call_tool() returns the result's structured_content dict, or raises WeatherError.
Server markdown and notices (e.g. the low-confidence geocoding warning) are never
returned, because they are third-party text. Each call opens a fresh connection.
"""
import asyncio

URL = "https://open-meteo.caseyjhand.com/mcp"
MAX_ERR_CHARS = 500
INVALID_PARAMS = -32602                 # JSON-RPC bad arguments: the tool said no (Part 3.3 input)
CATEGORIES = ("transient", "input", "fatal")
_TIMEOUT_NAMES = frozenset({"TimeoutError", "Timeout", "ReadTimeout", "ConnectTimeout", "WriteTimeout",
                            "PoolTimeout"})
EMPTY_META = {"server": None, "server_version": None, "protocol_version": None}
_LAST = dict(EMPTY_META)


class WeatherError(Exception):
    """Any failure talking to the weather server. Message is short plain text; category is transient,
    input or fatal (Part 3.3). Unknown categories count as fatal."""

    def __init__(self, message, category="fatal"):
        super().__init__(message)
        self.category = category if category in CATEGORIES else "fatal"


def _remember(client):
    """Keep the negotiated server name, version and protocol version for the mcp_* trace fields."""
    global _LAST
    meta = dict(EMPTY_META)
    try:
        info = client.server_info
        meta["server"] = getattr(info, "name", None)
        meta["server_version"] = getattr(info, "version", None)
    except Exception:
        pass
    try:
        meta["protocol_version"] = client.protocol_version
    except Exception:
        pass
    _LAST = meta


async def _call(name, args):
    from mcp import Client  # lazy import so the tests run without mcp
    async with Client(URL) as client:
        _remember(client)
        return await client.call_tool(name, args)


async def _list():
    from mcp import Client
    async with Client(URL) as client:
        _remember(client)
        return await client.list_tools(), client.server_info, client.protocol_version


def _leaves(e):
    subs = getattr(e, "exceptions", None)
    if subs:
        for s in subs:
            yield from _leaves(s)
    else:
        yield e


def _describe(e):
    """Name the real cause. An ExceptionGroup's own str() is generic, so unwrap it."""
    parts = [f"{type(x).__name__}: {str(x)[:200]}" for x in list(_leaves(e))[:3]]
    return "; ".join(parts)[:MAX_ERR_CHARS]


def _text(res):
    return "\n".join(getattr(b, "text", "") or "" for b in (res.content or []))


def call_tool(name, args, timeout=30, _impl=None):
    """Return structured_content (a dict) or raise WeatherError. Never returns server text."""
    impl = _impl or _call
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass  # no loop running: asyncio.run is safe
    else:
        raise WeatherError("called from inside a running event loop")
    try:
        res = asyncio.run(asyncio.wait_for(impl(name, args), timeout))
    except TimeoutError:
        raise WeatherError(f"timeout after {timeout}s calling {name}", "transient") from None
    except Exception as e:  # includes ExceptionGroup from anyio task groups
        raise _from_exception(e) from e
    if res.is_error:
        raise WeatherError("server error: " + _text(res)[:MAX_ERR_CHARS], "input")
    sc = res.structured_content
    if not isinstance(sc, dict):
        raise WeatherError(f"no structured content from {name}")
    return sc


def _names(e):
    return {c.__name__ for c in type(e).__mro__}


def _from_exception(e):
    """Part 3.3: a JSON-RPC -32602 is input; a timeout, 429, 503 or rate limit is transient; the rest is fatal.
    The prefixes match weather_worker.error_category, which still maps by text."""
    leaves, text = list(_leaves(e)), _describe(e)
    if any("MCPError" in _names(x) and getattr(x, "code", None) == INVALID_PARAMS for x in leaves):
        return WeatherError(("server error: " + text)[:MAX_ERR_CHARS], "input")
    if any(_names(x) & _TIMEOUT_NAMES for x in leaves):
        return WeatherError(("timeout after the server stopped answering: " + text)[:MAX_ERR_CHARS], "transient")
    low = text.lower()
    if "429" in text or "503" in text or "rate limit" in low:
        return WeatherError(text, "transient")
    return WeatherError(text, "fatal")


def _tool_dict(t):
    """One discovered tool as a plain dict with the wire names (inputSchema, annotations.readOnlyHint)."""
    if isinstance(t, dict):
        return dict(t)
    return t.model_dump(by_alias=True, exclude_none=True, mode="json")


def list_tools(timeout=30, _impl=None):
    """Runtime discovery (tools/list). Returns {"tools": [dicts], "server", "server_version",
    "protocol_version", "more"}. Every tool is returned; the allowlist lives in weather_worker (ALLOWED)."""
    global _LAST
    impl = _impl or _list
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise WeatherError("called from inside a running event loop")
    try:
        res, info, protocol = asyncio.run(asyncio.wait_for(impl(), timeout))
    except TimeoutError:
        raise WeatherError(f"timeout after {timeout}s listing tools", "transient") from None
    except Exception as e:
        raise _from_exception(e) from e
    try:
        tools = [_tool_dict(t) for t in (res.tools or [])]
    except Exception as e:
        raise WeatherError(f"tools/list reply could not be read: {type(e).__name__}") from e
    meta = {"server": getattr(info, "name", None), "server_version": getattr(info, "version", None),
            "protocol_version": protocol}
    _LAST = dict(meta)
    return {"tools": tools, **meta, "more": bool(getattr(res, "next_cursor", None))}


def last_meta():
    """Server name, version and protocol version from the latest connection (None when unknown)."""
    return dict(_LAST)
