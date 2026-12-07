"""weather_tool: error categories (Part 3.3), tools/list discovery and the server/protocol metadata.
Offline: fake _impl functions only. Every category is cross-checked against weather_worker.error_category."""
import asyncio
from types import SimpleNamespace as NS

import pytest

import weather_tool as w
import weather_worker as ww


@pytest.fixture(autouse=True)
def fresh_meta(monkeypatch):
    monkeypatch.setattr(w, "_LAST", dict(w.EMPTY_META))


def _result(sc=None, is_error=False, texts=("x",)):
    return NS(structured_content=sc, is_error=is_error, content=[NS(type="text", text=t) for t in texts])


def _fake(res=None, exc=None, delay=0):
    async def impl(*args):
        if delay:
            await asyncio.sleep(delay)
        if exc:
            raise exc
        return res
    return impl


class MCPError(Exception):                  # same class name and .code as mcp.MCPError
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class ReadTimeout(Exception):               # same class name as httpx.ReadTimeout
    pass


def error_of(fn):
    with pytest.raises(w.WeatherError) as info:
        fn()
    return info.value


def call(**kw):
    return lambda: w.call_tool("openmeteo_get_forecast", {}, _impl=_fake(**kw))


class TestWeatherError:
    def test_default_is_fatal_and_the_message_is_kept(self):
        e = w.WeatherError("boom")
        assert e.category == "fatal" and str(e) == "boom"

    @pytest.mark.parametrize("cat", ["transient", "input", "fatal"])
    def test_known_categories(self, cat):
        assert w.WeatherError("x", cat).category == cat

    def test_unknown_category_is_fatal(self):
        assert w.WeatherError("x", "resource").category == "fatal"


class TestCategories:
    def test_timeout_is_transient(self):
        e = error_of(lambda: w.call_tool("t", {}, timeout=0.05, _impl=_fake(_result({}), delay=1)))
        assert e.category == "transient" and str(e).startswith("timeout after")

    def test_is_error_is_input(self):
        e = error_of(call(res=_result(None, is_error=True, texts=("bad latitude",))))
        assert e.category == "input" and str(e).startswith("server error:")

    def test_invalid_params_is_input(self):
        e = error_of(call(exc=MCPError(w.INVALID_PARAMS, "Invalid params")))
        assert e.category == "input" and str(e).startswith("server error:")

    def test_invalid_params_inside_a_group_is_input(self):
        e = error_of(call(exc=ExceptionGroup("tg", [MCPError(w.INVALID_PARAMS, "Invalid params")])))
        assert e.category == "input"

    def test_another_rpc_error_is_fatal(self):
        assert error_of(call(exc=MCPError(-32603, "Internal error"))).category == "fatal"

    def test_a_read_timeout_class_is_transient(self):
        e = error_of(call(exc=ExceptionGroup("tg", [ReadTimeout("read timed out")])))
        assert e.category == "transient" and str(e).startswith("timeout after")

    @pytest.mark.parametrize("text", ["HTTP 429 Too Many Requests", "HTTP 503", "rate limit hit"])
    def test_rate_limits_are_transient(self, text):
        assert error_of(call(exc=RuntimeError(text))).category == "transient"

    def test_refused_connection_is_fatal(self):
        assert error_of(call(exc=ConnectionError("All connection attempts failed"))).category == "fatal"

    def test_no_structured_content_is_fatal(self):
        assert error_of(call(res=_result("not a dict"))).category == "fatal"

    @pytest.mark.parametrize("kw", [
        {"res": _result(None, is_error=True)},
        {"exc": MCPError(w.INVALID_PARAMS, "Invalid params")},
        {"exc": ReadTimeout("slow")},
        {"exc": RuntimeError("HTTP 503")},
        {"exc": ConnectionError("refused")},
    ])
    def test_the_worker_maps_the_message_to_the_same_category(self, kw):
        e = error_of(call(**kw))
        assert ww.error_category(str(e)) == e.category


class Tool:
    """Stands in for mcp.types.Tool: model_dump(by_alias=True) gives the wire names."""

    def __init__(self, name, ro=True):
        self.name, self.ro = name, ro

    def model_dump(self, by_alias, exclude_none, mode):
        assert by_alias and exclude_none and mode == "json"
        return {"name": self.name, "description": "d", "inputSchema": {"type": "object", "properties": {}},
                "annotations": {"readOnlyHint": self.ro}}


INFO = NS(name="open-meteo-mcp-server", version="0.6.1")


def listing(tools, info=INFO, protocol="2026-07-28", cursor=None):
    return _fake((NS(tools=tools, next_cursor=cursor), info, protocol))


class TestListTools:
    def test_tools_and_metadata(self):
        out = w.list_tools(_impl=listing([Tool("a"), Tool("b", ro=False)]))
        assert [t["name"] for t in out["tools"]] == ["a", "b"]
        assert out["tools"][1]["annotations"] == {"readOnlyHint": False} and "inputSchema" in out["tools"][0]
        assert (out["server"], out["server_version"], out["protocol_version"]) == \
            ("open-meteo-mcp-server", "0.6.1", "2026-07-28")
        assert out["more"] is False

    def test_dict_tools_pass_through(self):
        assert w.list_tools(_impl=listing([{"name": "x"}]))["tools"] == [{"name": "x"}]

    def test_an_anonymous_server(self):
        out = w.list_tools(_impl=listing([], info=None))
        assert out["server"] is None and out["server_version"] is None and out["tools"] == []

    def test_a_next_page_is_flagged(self):
        assert w.list_tools(_impl=listing([], cursor="c2"))["more"] is True

    def test_metadata_is_remembered(self):
        w.list_tools(_impl=listing([]))
        assert w.last_meta() == {"server": "open-meteo-mcp-server", "server_version": "0.6.1",
                                 "protocol_version": "2026-07-28"}

    def test_timeout_is_transient(self):
        e = error_of(lambda: w.list_tools(timeout=0.05, _impl=_fake(None, delay=1)))
        assert e.category == "transient"

    def test_refused_connection_is_fatal(self):
        assert error_of(lambda: w.list_tools(_impl=_fake(exc=ConnectionError("refused")))).category == "fatal"

    def test_an_unreadable_reply_is_fatal(self):
        e = error_of(lambda: w.list_tools(_impl=listing([object()])))
        assert e.category == "fatal" and "could not be read" in str(e)

    def test_from_inside_an_event_loop_is_refused(self):
        async def inner():
            return w.list_tools(_impl=listing([]))
        with pytest.raises(w.WeatherError):
            asyncio.run(inner())


class TestMeta:
    def test_empty_before_any_connection(self):
        assert w.last_meta() == w.EMPTY_META

    def test_remember_reads_a_client(self):
        w._remember(NS(server_info=INFO, protocol_version="2026-07-28"))
        assert w.last_meta()["server_version"] == "0.6.1"

    def test_remember_survives_a_client_that_raises(self):
        class Bad:
            @property
            def server_info(self):
                raise RuntimeError("not connected")

            @property
            def protocol_version(self):
                raise RuntimeError("not connected")
        w._remember(Bad())
        assert w.last_meta() == w.EMPTY_META

    def test_last_meta_is_a_copy(self):
        w.last_meta()["server"] = "x"
        assert w.last_meta()["server"] is None
