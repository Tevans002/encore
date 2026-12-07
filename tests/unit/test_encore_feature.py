"""encore.py Forecast FM entry: --inject mcp_crash_after, --forget section 6, the config, the find adapter, the
model and MCP wrappers (llm_call, mcp_init, mcp_list, mcp_call) and the Deps wiring of run_feature.
No network, no model, no real memory store: everything that would touch one is patched."""
import io
import json
import os
import subprocess
import sys
import time

import pytest

import checkpoints as ck
import driver as dr
import encore
import weather_tags as wt
import weather_tool as wtool


def events(fh):
    return [json.loads(line) for line in fh.getvalue().splitlines()]


@pytest.fixture
def tracer():
    fh = io.StringIO()
    t = encore._FeatureTrace(fh, "s-1", secrets=("tok-secret-1",))
    t.write("step_enter", run_id="r-1", agent="weather", stage="WEATHER")
    return t, fh


class TestInject:
    def load(self, tmp_path, monkeypatch, cfg):
        monkeypatch.setattr(encore, "_INJECT", dict(encore._INJECT))
        p = tmp_path / "inject.json"
        p.write_text(json.dumps(cfg), encoding="utf-8")
        encore.load_inject(str(p))
        return encore._INJECT

    def test_reads_mcp_crash_after(self, tmp_path, monkeypatch):
        inj = self.load(tmp_path, monkeypatch, {"transient_rate": 0.2, "max_steps": 12, "mcp_crash_after": 3})
        assert inj["mcp_crash_after"] == 3 and inj["max_steps"] == 12 and inj["transient_rate"] == 0.2

    def test_absent_is_none(self, tmp_path, monkeypatch):
        assert self.load(tmp_path, monkeypatch, {})["mcp_crash_after"] is None

    def test_the_default_has_the_key(self):
        assert "mcp_crash_after" in encore._INJECT

    @pytest.mark.parametrize("bad", [-1, "3", True, 2.5])
    def test_bad_values_are_refused(self, tmp_path, monkeypatch, bad):
        with pytest.raises(ValueError):
            self.load(tmp_path, monkeypatch, {"mcp_crash_after": bad})


class TestForgetCheckpoints:
    def test_no_store_is_zero_and_none_is_created(self, tmp_path):
        assert encore._forget_checkpoints(str(tmp_path / "none.sqlite")) == 0
        assert not (tmp_path / "none.sqlite").exists()

    def test_rows_are_removed(self, tmp_path):
        path = str(tmp_path / "c.sqlite")
        s = ck.Store(path)
        s.save("r-1", "LOCATION", "done", {"version": 1}, "2026-11-24T14:15:00")
        s.save("r-2", "LOCATION", "started", {"version": 1}, "2026-11-24T14:15:00")
        s.close()
        assert encore._forget_checkpoints(path) == 2
        s = ck.Store(path)
        try:
            assert s.count() == 0
        finally:
            s.close()

    def test_an_unreadable_store_is_reported(self, tmp_path):
        p = tmp_path / "c.sqlite"
        p.write_bytes(b"not a database " * 100)
        assert encore._forget_checkpoints(str(p)).startswith("unavailable (")

    def test_forget_user_has_section_6(self):
        import inspect
        assert 'counts["checkpoints"] = _forget_checkpoints(CHECKPOINT_PATH)' in inspect.getsource(encore.forget_user)

    def test_the_store_lives_in_traces(self):
        assert encore.CHECKPOINT_PATH == os.path.join(encore.TRACE_DIR, "checkpoints.sqlite")


class TestConfig:
    def test_placeholders_and_the_table(self):
        cfg = encore._feature_config()
        assert cfg.default_prompt == "ambient" and cfg.fallback_zone == "America/Denver"
        assert cfg.default_prompt in cfg.table_tags and len(set(cfg.table_tags)) == len(cfg.table_tags)
        for group in wt.BUCKET_TAGS.values():
            assert set(group) <= set(cfg.table_tags)


class TestFind:
    def test_a_failed_lookup_raises(self, monkeypatch):
        monkeypatch.setattr(encore, "_encore_playlists_with_title", lambda t: encore.fail("transient", "HTTP 503"))
        with pytest.raises(RuntimeError):
            encore._find_encore_playlist("x")

    def test_matches_are_returned(self, monkeypatch):
        found = [{"playlist_mbid": "p1", "title": "[Encore] x"}]
        monkeypatch.setattr(encore, "_encore_playlists_with_title", lambda t: found)
        assert encore._find_encore_playlist("x") == found


class TestTrace:
    def test_stamped_events_carry_the_latest_run_agent_and_stage(self, tracer):
        t, fh = tracer
        t.stamp("llm_call", model="m")
        e = events(fh)[-1]
        assert (e["event"], e["run_id"], e["agent"], e["stage"]) == ("llm_call", "r-1", "weather", "WEATHER")

    def test_stamped_events_are_redacted(self, tracer):
        t, fh = tracer
        t.stamp("mcp_call", args={"q": "tok-secret-1"})
        assert "tok-secret-1" not in fh.getvalue()


class TestModel:
    def test_calls_are_traced_and_tools_set_tool_choice(self, tracer, monkeypatch):
        t, fh = tracer
        seen = {}

        def fake_chat(messages, mode, tools=None, tool_choice=None, model=None):
            seen.update(mode=mode, tools=tools, tool_choice=tool_choice, model=model)
            return {"content": "hello"}
        monkeypatch.setattr(encore, "chat", fake_chat)
        monkeypatch.setattr(encore, "model_for", lambda tier, mode: "cheap-model")
        chat_fn, ask_fn = encore._feature_model("offline", t)
        assert chat_fn([{"role": "user", "content": "x"}], [{"type": "function"}]) == {"content": "hello"}
        assert seen == {"mode": "offline", "tools": [{"type": "function"}], "tool_choice": "auto",
                        "model": "cheap-model"}
        assert ask_fn({"system": "s", "user": "u"}) == "hello"
        assert seen["tools"] is None and seen["tool_choice"] is None
        calls = [e for e in events(fh) if e["event"] == "llm_call"]
        assert len(calls) == 2 and all(e["run_id"] == "r-1" and e["success"] for e in calls)

    def test_a_failed_call_is_traced_and_raised(self, tracer, monkeypatch):
        t, fh = tracer

        def boom(*a, **k):
            raise ConnectionError("down")
        monkeypatch.setattr(encore, "chat", boom)
        monkeypatch.setattr(encore, "model_for", lambda tier, mode: "m")
        chat_fn, _ = encore._feature_model("offline", t)
        with pytest.raises(ConnectionError):
            chat_fn([], None)
        assert events(fh)[-1]["event"] == "llm_call" and events(fh)[-1]["success"] is False


LISTING = {"tools": [{"name": "openmeteo_get_forecast"}], "server": "open-meteo-mcp-server",
           "server_version": "0.6.1", "protocol_version": "2026-07-28", "more": False}


class TestMCP:
    @pytest.fixture(autouse=True)
    def meta(self, monkeypatch):
        monkeypatch.setattr(wtool, "_LAST", {"server": "open-meteo-mcp-server", "server_version": "0.6.1",
                                             "protocol_version": "2026-07-28"})

    def test_discover_records_init_and_list(self, tracer):
        t, fh = tracer
        _, discover = encore._feature_mcp(t, _call=lambda n, a: {}, _list=lambda: LISTING)
        assert discover() == LISTING["tools"]
        ev = events(fh)
        assert [e["event"] for e in ev[-2:]] == ["mcp_init", "mcp_list"]
        assert ev[-1]["tools"] == 1 and ev[-1]["mcp_server_version"] == "0.6.1"
        assert ev[-1]["mcp_protocol_version"] == "2026-07-28" and ev[-1]["run_id"] == "r-1"

    def test_a_call_is_audited(self, tracer):
        t, fh = tracer
        call, _ = encore._feature_mcp(t, _call=lambda n, a: {"ok": 1}, _list=lambda: LISTING)
        assert call("openmeteo_get_forecast", {"latitude": 1}) == {"ok": 1}
        e = events(fh)[-1]
        assert e["event"] == "mcp_call" and e["tool"] == "openmeteo_get_forecast" and e["success"] is True
        assert e["args"] == {"latitude": 1} and e["mcp_server"] == "open-meteo-mcp-server" and "elapsed_ms" in e

    def test_a_failure_keeps_its_category_and_is_raised(self, tracer):
        t, fh = tracer

        def slow(n, a):
            raise wtool.WeatherError("timeout after 30s calling x", "transient")
        call, _ = encore._feature_mcp(t, _call=slow, _list=lambda: LISTING)
        with pytest.raises(wtool.WeatherError):
            call("x", {})
        e = events(fh)[-1]
        assert e["success"] is False and e["error_category"] == "transient"

    def test_crash_after_n_calls_is_audited_as_fatal(self, tracer):
        t, fh = tracer
        call, _ = encore._feature_mcp(t, crash_after=1, _call=lambda n, a: {}, _list=lambda: LISTING)
        call("a", {})
        with pytest.raises(ConnectionError):
            call("b", {})
        e = events(fh)[-1]
        assert e["tool"] == "b" and e["error_category"] == "fatal" and "injected" in e["error"]


class TestRunFeature:
    @pytest.fixture
    def rig(self, tmp_path, monkeypatch):
        got = {}
        monkeypatch.setattr(encore, "TRACE_DIR", str(tmp_path / "traces"))
        monkeypatch.setattr(encore, "CHECKPOINT_PATH", str(tmp_path / "c.sqlite"))
        monkeypatch.setattr(encore, "_HOT_CONN", None)

        def start(message):
            got["start"] = message
            return {"warnings": [], "key_facts": ["likes piano"]}
        monkeypatch.setattr(encore, "session_start", start)

        def fake_input(prompt=""):
            got.setdefault("prompts", []).append(prompt)
            return "Something for this afternoon in Missoula"
        monkeypatch.setattr("builtins.input", fake_input)

        def fake_run(deps, cfg, request, resume_id=None):
            got.update(deps=deps, cfg=cfg, request=request, resume_id=resume_id)
            deps.write_trace("final", run_id="r-9", agent="driver", stage="DONE")
            if got.get("raise"):
                raise got["raise"]
            return {"answer": "Saved.", "run_id": "r-9", "status": "answered", "used": 20}
        monkeypatch.setattr(dr, "run", fake_run)
        return got

    def test_deps_use_encores_own_tools(self, rig, capsys):
        encore.run_feature("offline", disable=["supervisor"])
        d = rig["deps"]
        assert d.radio is encore.lb_radio and d.listens is encore.get_recent_listens
        assert d.verify is encore.verify_recordings and d.create is encore.create_playlist
        assert d.find is encore._find_encore_playlist and d.sleep is time.sleep
        assert d.disable == frozenset({"supervisor"}) and isinstance(d.store, ck.Store)
        assert d.crash_after is None and "" not in d.secrets
        assert d.prefs() == ((), ["likes piano"], ())
        assert rig["request"] == "Something for this afternoon in Missoula" == rig["start"]
        assert "Saved." in capsys.readouterr().out

    def test_resume_asks_nothing(self, rig):
        encore.run_feature("offline", resume_id="r-9")
        assert rig["resume_id"] == "r-9" and rig["request"] == "" and "prompts" not in rig

    def test_an_interrupt_prints_the_resume_command(self, rig, capsys):
        rig["raise"] = KeyboardInterrupt()
        encore.run_feature("offline")
        assert "--resume r-9" in capsys.readouterr().out

    def test_a_refused_option_is_one_error_line(self, rig, capsys):
        rig["raise"] = ValueError("--disable step_machine is not built yet")
        encore.run_feature("offline")
        assert "[error] --disable step_machine" in capsys.readouterr().out

    def test_the_trace_file_is_written(self, rig, tmp_path):
        encore.run_feature("offline")
        files = list((tmp_path / "traces").glob("*.jsonl"))
        assert len(files) == 1 and '"run_id": "r-9"' in files[0].read_text(encoding="utf-8")


@pytest.mark.parametrize("argv,text", [(["--disable", "reflexion"], "--disable needs --feature"),
                                       (["--feature", "--disable", "nope"], "invalid choice")])
def test_the_command_line_refuses_bad_options(argv, text):
    r = subprocess.run([sys.executable, encore.__file__, "offline", *argv], capture_output=True, text=True,
                       timeout=120)
    assert r.returncode == 2 and text in r.stderr
