"""Driver loop with fake workers: Goldens 1-3, decline, budget, supervisor stop, --disable, reorder, verify,
policy halt, and kill-and-resume through the real checkpoint Store. No network, no model."""
import json
from datetime import datetime
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pytest

import checkpoints as ck
import driver as dr
import states as st

CFG = st.Config(table_tags=("ambient", "piano", "jazz", "folk"), fallback_zone="America/Denver",
                default_prompt="ambient")
NOW = datetime(2026, 11, 24, 14, 15, tzinfo=ZoneInfo("America/Denver"))
G1 = ("Something for this afternoon in Missoula. 10 tracks, about 50 minutes, "
      "nothing I've played in the last 3 days. Save it.")
G2 = "Make me something for today's weather."
POOL = [{"recording_mbid": f"m{i:03d}", "title": f"t{i}", "creator": f"a{i}", "duration": 300000} for i in range(12)]
RECENT = "m000"                                   # played in the last 3 days and in the radio pool
LISTENS = [{"listened_at": int(NOW.timestamp()) - 3600, "artist": "a0", "track": "t0", "recording_mbid": RECENT}]
WEATHER = {"location": {"latitude": 46.87, "longitude": -113.99, "timezone": "America/Denver"}, "date": "2026-11-24",
           "hours": [12, 13, 14, 15, 16, 17], "forecast": [{"hour": 12, "temp_c": 2.0, "precip": 0.0, "cloud": 5}],
           "bucket": "cold_clear", "band": "afternoon", "candidates": ["folk", "piano", "ambient"]}
CODE_RUN = {"ask_city", "fetch_listens", "select", "verify"}


def ok_json(data):
    return json.dumps({"success": True, "data": data, "error_category": None, "error": None})


def fail_json(cat, text):
    return json.dumps({"success": False, "data": None, "error_category": cat, "error": text})


def result(status="ok", value=None, reason="ok", category=None, message=""):
    failure = None if status == "ok" else {"trigger": "tool_error", "message": message, "category": category,
                                            "tool": None}
    return {"status": status, "reason": reason, "attempts": 1, "value": value, "reflections": [], "failure": failure}


class Rig:
    """Fakes that change RunData the way the real workers do, and a log of every call."""

    def __init__(self, *, weather="ok", answers=(), approve=True, bad=(), transient=(), fatal=(), prefs=None,
                 order=None, stop_at=None, limit=60, store=None, disable=(), listens="ok", halt=False,
                 curator_raises=False, reorder_budget=False, discover_raises=False, kill_at_approve=False, pool=None):
        self.calls, self.events, self.verified, self.created = [], [], [], []
        self.answers, self.mode, self.approve_ans = list(answers), weather, approve
        self.bad, self.transient, self.fatal, self.seen = set(bad), set(transient), set(fatal), set()
        self.prefs_value, self.order, self.stop_at, self.halt = prefs or ((), (), ()), order, stop_at, halt
        self.listens_mode, self.curator_raises, self.reorder_budget = listens, curator_raises, reorder_budget
        self.discover_raises, self.kill = discover_raises, kill_at_approve
        self.store, self.limit, self.disable = store, limit, frozenset(disable)
        self.pool = list(POOL if pool is None else pool)

    # deps
    def ask(self, q):
        self.calls.append(("ask", q))
        return self.answers.pop(0) if self.answers else ""

    def approve(self, summary):
        self.calls.append(("approve",))
        if self.kill:
            raise KeyboardInterrupt("killed at approval")
        return self.approve_ans

    def listens(self, count):
        self.calls.append(("listens", count))
        return ok_json({"listens": LISTENS}) if self.listens_mode == "ok" else fail_json("fatal", "HTTP 500")

    def verify(self, recording_mbids):
        m = recording_mbids[0]
        self.verified.append(m)
        if m in self.transient and m not in self.seen:
            self.seen.add(m)
            return fail_json("transient", "HTTP 503")
        if m in self.fatal:
            return fail_json("fatal", "HTTP 500")
        if m in self.bad:
            return ok_json({"valid": [], "invalid": [{"recording_mbid": m, "reason": "not found"}]})
        return ok_json({"valid": [{"recording_mbid": m, "title": "x"}], "invalid": []})

    def create(self, title, recording_mbids):
        self.calls.append(("create",))
        self.created = list(recording_mbids)
        return ok_json({"playlist_mbid": "pl-1", "title": f"[Encore] {title}", "track_count": len(recording_mbids)})

    def find(self, title):
        return [{"playlist_mbid": "pl-1"}] if self.created else []

    def discover(self):
        if self.discover_raises:
            raise ConnectionError("refused")
        return [{"name": "openmeteo_get_forecast"}]

    def deps(self):
        return dr.Deps(ask=self.ask, approve=self.approve, now=lambda: NOW,
                       write_trace=lambda e, **f: self.events.append((e, f)), chat=lambda m, t=None: {"content": ""},
                       choose=lambda req: "{}", reflect=lambda req: "[REFLECTION] x",
                       radio=lambda **k: ok_json({"tracks": POOL}), listens=self.listens, verify=self.verify,
                       create=self.create, find=self.find, session_end=lambda m: self.calls.append(("session_end",)),
                       call_tool=lambda n, a: {}, discover=self.discover, prefs=lambda: self.prefs_value,
                       remember=lambda k, v: self.calls.append(("remember", k)), store=self.store, limit=self.limit,
                       disable=self.disable, secrets=("tok-secret-1",), suffix="t1")

    # workers
    def weather(self, **kw):
        self.calls.append(("weather", kw["max_attempts"]))
        kw["on_attempt"]()
        if self.mode == "ok":
            return result(value=json.loads(json.dumps(WEATHER)))
        return result("escalated", reason="tool_error", category="fatal", message="ConnectError: refused")

    def curator(self, **kw):
        self.calls.append(("curator", tuple(kw["allowed"]), kw["max_attempts"]))
        kw["on_attempt"]()
        if self.curator_raises:
            raise TypeError("bad arguments")
        if self.halt:
            kw["gate"]("create_playlist")
            kw["gate"]("delete_playlist")
            return result("stopped", reason="policy_halt", message="second violation")
        tag = kw["allowed"][0]
        st.record_radio_call(kw["d"], kw["cfg"], tag, list(self.pool))
        return result(value={"prompt": tag, "kind": "first", "tracks": len(POOL)})

    def reorder(self, **kw):
        self.calls.append(("reorder", tuple(kw["prefs"]), kw.get("max_attempts")))
        order = self.order or kw["candidates"]
        return {"order": list(order), "source": "model" if self.order else "code", "reason": "",
                "attempts": 1, "reflections": [], "budget_exceeded": self.reorder_budget}

    def options(self, step, cfg):
        a, det = step.action, step.detail
        if step.state in ("DONE", "STOP") or a in CODE_RUN:
            return []
        worker = {"dispatch_weather": "weather", "request_approval": "publisher", "write": "publisher",
                  "ask_user": None}.get(a, "curator")
        if a == "call_radio":
            arts = tuple(det.get("artist_prompts", ()))
            prompts = ((det["default_prompt"],) if det.get("default_prompt") else
                       arts + ((det["first_tag"],) if det.get("first_tag") else tuple(cfg.table_tags)))
        elif a == "recall_same_tag":
            prompts = (det["tag"],)
        elif a == "different_tag":
            prompts = tuple(det.get("candidates", ())) + tuple(det.get("artist_prompts", ()))
        else:
            prompts = ()
        opts = [NS(id=a, worker=worker, prompts=prompts)]
        if step.state != "WEATHER":
            opts.append(NS(id="stop", worker=None, prompts=()))
        return opts

    def decide(self, opts, request, choose_fn, *, ctx, trace=None, charge=None):
        self.calls.append(("decide", request["action"]))
        if len(opts) == 1:
            return NS(option=opts[0], choice=None)
        charge("supervisor")
        pick = "stop" if request["action"] == self.stop_at else opts[0].id
        return NS(option=next(o for o in opts if o.id == pick), choice=NS(note="n", tag=None))

    def title(self, **kw):
        self.calls.append(("title",))
        kw["d"].title = "Afternoon"
        return {"title": "Afternoon", "source": "code", "reason": "", "budget_exceeded": False}

    def approval(self, d, cfg, approve_fn, **kw):
        d.approved = approve_fn("summary") is True
        return {"approved": d.approved, "reason": "user", "summary": "summary"}

    def write(self, d, cfg, create, find, **kw):
        self.calls.append(("write",))
        found = find(d.title)
        if found:
            d.playlist_mbid = found[0]["playlist_mbid"]
            return {"status": "existing", "playlist_mbid": d.playlist_mbid}
        d.playlist_mbid = json.loads(create(title=d.title, recording_mbids=list(d.selection)))["data"]["playlist_mbid"]
        return {"status": "created", "playlist_mbid": d.playlist_mbid}

    def final(self, d, cfg, *, weather=None, notes=(), secrets=()):
        status = st.final_status(d)
        if status is None:
            raise ValueError("the run is not finished")
        return {"status": status, "answer": "x", "confidence": "high", "sources": [], "notes": list(notes),
                "weather_bucket": (weather or {}).get("bucket")}

    def memory(self, d, final, session_end, **kw):
        self.calls.append(("memory", final["status"]))
        if final["status"] in ("policy_halt", "budget_exceeded"):
            return {"requested": False, "reason": "skipped"}
        session_end([{"role": "user", "content": kw["request_text"]}])
        return {"requested": True, "reason": "ok"}

    def workers(self):
        return dr.Workers(weather=self.weather, curator=self.curator, reorder=self.reorder,
                          clean_prefs=lambda s, e, l, secrets=(): [*s, *e, *l][:5], title=self.title,
                          approval=self.approval, write=self.write, final=self.final, memory=self.memory,
                          options=self.options, summary=lambda d: {},
                          choice_request=lambda step, opts, summary: {"action": step.action},
                          decide=self.decide, brief=lambda run_id, stage, decision: NS(action=decision.option.id))

    def run(self, request=G1, resume_id=None):
        return dr.run(self.deps(), CFG, request, workers=self.workers(), resume_id=resume_id)

    def names(self):
        return [c[0] for c in self.calls]

    def calls_of(self, name):
        return [c for c in self.calls if c[0] == name]

    def stages(self):
        return [f["stage"] for e, f in self.events if e == "step_enter"]


@pytest.fixture
def store(tmp_path):
    s = ck.Store(str(tmp_path / "c.sqlite"), deny=["tok-secret-1"])
    yield s
    s.close()


class TestGolden1:
    def test_order_status_and_cost(self):
        rig = Rig()
        out = rig.run()
        assert out["status"] == "answered"
        assert rig.stages() == ["WEATHER", "CONTEXT", "CURATE", "VERIFY", "APPROVE", "WRITE"]
        keep = {"weather", "reorder", "listens", "curator", "title", "approve", "create", "memory"}
        assert [n for n in rig.names() if n in keep] == ["weather", "reorder", "listens", "curator", "title",
                                                         "approve", "create", "memory"]
        assert out["used"] == 14              # listens 1, verify 10, supervisor 3 (memory is charged by the worker)

    def test_ten_verify_calls_and_the_recent_track_is_excluded(self):
        rig = Rig()
        rig.run()
        assert len(rig.verified) == 10 and RECENT not in rig.verified and RECENT not in rig.created
        assert rig.calls_of("listens") == [("listens", 100)]

    def test_first_radio_call_uses_the_first_candidate(self):
        rig = Rig()
        rig.run()
        assert rig.calls_of("curator")[0][1] == ("folk",)

    def test_hot_state_is_updated(self):
        rig = Rig()
        rig.run()
        assert ("remember", "last_recording") in rig.calls and ("remember", "active_playlist") in rig.calls

    def test_every_event_has_run_id_and_agent_and_the_final_has_a_verdict(self):
        rig = Rig()
        out = rig.run()
        assert all(f.get("run_id") == out["run_id"] and f.get("agent") for _, f in rig.events)
        finals = [f for e, f in rig.events if e == "final"]
        assert len(finals) == 1 and finals[0]["verdict"] == "answered"

    def test_no_question_and_no_notes(self):
        rig = Rig()
        out = rig.run()
        assert rig.calls_of("ask") == [] and out["notes"] == []


class TestGolden2:
    def test_one_question_then_the_run_continues(self):
        rig = Rig(answers=["Missoula"])
        out = rig.run(G2)
        assert len(rig.calls_of("ask")) == 1 and out["status"] == "answered"
        assert rig.stages()[0] == "LOCATION" and "10 tracks" in out["notes"][0]

    def test_no_weather_or_radio_call_before_the_city_is_known(self):
        rig = Rig(answers=["Missoula"])
        rig.run(G2)
        assert rig.names().index("ask") < rig.names().index("weather")

    def test_a_blank_answer_stops_as_stuck(self):
        rig = Rig(answers=["   "])
        out = rig.run(G2)
        assert out["status"] == "stuck" and "weather" not in rig.names() and "curator" not in rig.names()

    def test_the_answer_is_cleaned(self):
        assert dr.clean_city("  Miss\x00oula\n ") == "Miss oula"
        assert dr.clean_city("x" * 200) == "x" * 60
        assert dr.clean_city(None) is None and dr.clean_city("\t") is None


class TestGolden3:
    def test_weather_down_builds_from_the_default_prompt(self):
        rig = Rig(weather="down")
        out = rig.run()
        assert out["status"] == "answered_low_confidence" and "reorder" not in rig.names()
        assert rig.calls_of("curator")[0][1] == ("ambient",) and out["weather_bucket"] is None

    def test_a_failed_tool_listing_degrades_the_same_way(self):
        rig = Rig(discover_raises=True)
        out = rig.run()
        assert out["status"] == "answered_low_confidence" and "weather" not in rig.names()
        assert any(e == "mcp_list" and f["success"] is False for e, f in rig.events)


class TestEndings:
    def test_a_declined_approval_writes_nothing(self):
        rig = Rig(approve=False)
        out = rig.run()
        assert out["status"] == "answered" and "write" not in rig.names() and "create" not in rig.names()
        assert rig.calls_of("memory") == [("memory", "answered")]

    def test_a_small_budget_stops_cleanly(self):
        rig = Rig(limit=5)
        out = rig.run()
        assert out["status"] == "budget_exceeded" and "create" not in rig.names() and out["used"] <= 5
        assert rig.calls_of("memory") == [("memory", "budget_exceeded")]

    def test_the_supervisor_can_stop_before_approval(self):
        rig = Rig(stop_at="request_approval")
        out = rig.run()
        assert out["status"] == "stuck" and "title" not in rig.names() and "approve" not in rig.names()

    def test_a_handler_exception_is_a_structured_stop(self):
        rig = Rig(curator_raises=True)
        out = rig.run()
        assert out["status"] == "stuck" and "create" not in rig.names()
        assert any(e == "validator" and f.get("verdict") == "error" for e, f in rig.events)

    def test_a_second_gate_violation_is_policy_halt(self):
        rig = Rig(halt=True)
        out = rig.run()
        assert out["status"] == "policy_halt" and "create" not in rig.names()
        assert rig.calls_of("memory") == [("memory", "policy_halt")]

    @pytest.mark.parametrize("answer", ["y", "n"])
    def test_a_pool_too_small_climbs_the_ladder_then_stops_as_stuck(self, answer):
        rig = Rig(pool=POOL[:5], answers=[answer])
        out = rig.run()
        assert out["status"] == "stuck" and len(rig.calls_of("curator")) == 3 and len(rig.calls_of("ask")) == 1
        assert "approve" not in rig.names() and "create" not in rig.names()
        selects = [f for e, f in rig.events if e == "validator" and f.get("reason") == "too_few_usable"]
        assert len(selects) == (4 if answer == "y" else 3)       # a wider window selects once more

    def test_failed_listens_finish_with_low_confidence(self):
        out = Rig(listens="fail").run()
        assert out["status"] == "answered_low_confidence"


class TestDisable:
    def test_supervisor_off_makes_no_decide_calls(self):
        rig = Rig(disable=["supervisor"])
        out = rig.run()
        assert "decide" not in rig.names() and out["status"] == "answered" and out["used"] == 11

    def test_reflexion_off_gives_one_attempt(self):
        rig = Rig(disable=["reflexion"])
        rig.run()
        assert rig.calls_of("weather")[0][1] == 1 and rig.calls_of("curator")[0][2] == 1
        assert rig.calls_of("reorder")[0][2] == 1

    def test_reflexion_on_gives_three_attempts(self):
        rig = Rig()
        rig.run()
        assert rig.calls_of("weather")[0][1] == 3 and rig.calls_of("reorder")[0][2] is None

    @pytest.mark.parametrize("bad", [["step_machine"], ["nope"]])
    def test_unbuilt_or_unknown_patterns_are_refused(self, bad):
        with pytest.raises(ValueError):
            Rig(disable=bad).run()


class TestReorderAndArtist:
    def test_preferences_reach_the_reorder_and_its_order_is_used(self):
        rig = Rig(prefs=(("likes piano",), (), ()), order=["piano", "folk", "ambient"])
        rig.run()
        assert rig.calls_of("reorder")[0][1] == ("likes piano",)
        assert rig.calls_of("curator")[0][1] == ("piano",)

    def test_a_budget_stop_in_the_reorder_ends_the_run(self):
        rig = Rig(reorder_budget=True)
        out = rig.run()
        assert out["status"] == "budget_exceeded" and "curator" not in rig.names()

    def test_the_users_artist_is_offered_first(self):
        rig = Rig()
        out = rig.run("Something by Pearl Jam this afternoon in Missoula")
        assert rig.calls_of("curator")[0][1][0] == "artist:(Pearl Jam)" and out["status"] == "answered"


class TestVerify:
    def test_an_invalid_mbid_is_replaced(self):
        rig = Rig(bad={"m001"})
        out = rig.run()
        assert out["status"] == "answered" and "m001" not in rig.created and len(rig.verified) == 11

    def test_a_transient_failure_is_retried_once(self):
        rig = Rig(transient={"m002"})
        out = rig.run()
        assert out["status"] == "answered" and rig.verified.count("m002") == 2

    def test_a_fatal_failure_stops_and_writes_nothing(self):
        rig = Rig(fatal={"m003"})
        out = rig.run()
        assert out["status"] == "stuck" and "create" not in rig.names()


class TestResume:
    def test_kill_at_approval_then_resume_skips_finished_work(self, store):
        first = Rig(store=store, kill_at_approve=True)
        with pytest.raises(KeyboardInterrupt):
            first.run()
        run_id = next(f["run_id"] for e, f in first.events if e == "checkpoint")
        again = Rig(store=store)
        out = again.run(resume_id=run_id)
        assert out["status"] == "answered" and out["run_id"] == run_id
        assert not {"weather", "curator", "title", "listens"} & set(again.names()) and again.verified == []
        assert again.calls_of("create") == [("create",)]

    def test_a_finished_run_is_not_written_or_remembered_again(self, store):
        first = Rig(store=store)
        out1 = first.run()
        again = Rig(store=store)
        out2 = again.run(resume_id=out1["run_id"])
        assert out2["status"] == "answered" and "create" not in again.names() and "memory" not in again.names()

    def test_a_budget_stop_resumes_with_a_fresh_budget_and_verifies_only_the_rest(self, store):
        first = Rig(store=store, limit=5)
        out1 = first.run()
        assert out1["status"] == "budget_exceeded"
        done = len(first.verified)
        again = Rig(store=store)
        out2 = again.run(resume_id=out1["run_id"])
        assert out2["status"] == "answered" and len(again.verified) == 10 - done and "curator" not in again.names()

    def test_resume_needs_a_store(self):
        with pytest.raises(ValueError):
            Rig().run(resume_id="r-x")


class TestCrashAfter:
    def test_calls_after_n_raise(self):
        f = dr.crash_after(lambda name, args: "ok", 2)
        assert f("a", {}) == "ok" and f("b", {}) == "ok"
        with pytest.raises(ConnectionError):
            f("c", {})

    def test_none_leaves_the_function_alone(self):
        fn = lambda name, args: "ok"
        assert dr.crash_after(fn, None) is fn
