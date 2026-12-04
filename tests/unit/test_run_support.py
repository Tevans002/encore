"""Driver plumbing: budget guard, trace binder, tool gate, stop rules, checkpoint payload. Pure."""
import json

import pytest

import messages as msg
import run_support as rs
import states as st


def run(**kw):
    d = st.RunData(city="Missoula")
    for k, v in kw.items():
        setattr(d, k, v)
    return d


class TestBudgetGuard:
    def test_passes_a_charge_through(self):
        b = msg.RunBudget(5)
        rs.BudgetGuard(b).charge("model")
        assert b.used == 1

    def test_cost_n_is_charged(self):
        b = msg.RunBudget(20)
        rs.BudgetGuard(b).charge("verify", 10)
        assert b.used == 10

    def test_overspend_raises_and_is_remembered(self):
        b = msg.RunBudget(3)
        g = rs.BudgetGuard(b)
        g.charge("a", 2)
        with pytest.raises(msg.BudgetExceeded):
            g.charge("b", 2)
        assert g.exceeded is not None and b.used == 2

    def test_nothing_remembered_while_under_the_limit(self):
        g = rs.BudgetGuard(msg.RunBudget(5))
        g.charge("a")
        assert g.exceeded is None

    def test_the_first_overspend_is_kept(self):
        g = rs.BudgetGuard(msg.RunBudget(1))
        g.charge("a")
        with pytest.raises(msg.BudgetExceeded):
            g.charge("first")
        first = g.exceeded
        with pytest.raises(msg.BudgetExceeded):
            g.charge("second")
        assert g.exceeded is first

    def test_other_errors_are_not_swallowed(self):
        with pytest.raises(ValueError):
            rs.BudgetGuard(msg.RunBudget(5)).charge("a", 0)


class TestTrace:
    def make(self, **kw):
        out = []
        return rs.make_trace(lambda event, **f: out.append((event, f)), "r-1", **kw), out

    def test_adds_run_id_and_agent(self):
        t, out = self.make()
        t("step_enter", stage="CURATE")
        assert out == [("step_enter", {"run_id": "r-1", "agent": "driver", "stage": "CURATE"})]

    def test_keeps_a_workers_own_agent(self):
        t, out = self.make()
        t("tool_call", run_id="r-1", agent="curator", stage="CURATE")
        assert out[0][1]["agent"] == "curator"

    def test_fills_a_missing_run_id_or_agent(self):
        t, out = self.make()
        t("x", run_id=None, agent="")
        assert out[0][1]["run_id"] == "r-1" and out[0][1]["agent"] == "driver"

    def test_secrets_are_removed_everywhere(self):
        t, out = self.make(secrets=("tok-abc123",))
        t("tool_call", args={"url": "https://x?t=tok-abc123", "l": ["tok-abc123", {"k": "tok-abc123"}]})
        assert "tok-abc123" not in json.dumps(out)

    def test_very_short_secrets_are_ignored(self):
        t, out = self.make(secrets=("a", ""))
        t("x", message="a banana")
        assert out[0][1]["message"] == "a banana"

    def test_non_text_values_are_untouched(self):
        t, out = self.make(secrets=("tok-abc123",))
        t("x", n=3, ok=True, none=None)
        assert out[0][1]["n"] == 3 and out[0][1]["ok"] is True and out[0][1]["none"] is None

    def test_budget_used_is_added(self):
        b = msg.RunBudget(10)
        t, out = self.make(budget=b)
        b.charge("a", 2)
        t("x")
        assert out[0][1]["budget_used"] == 2

    def test_no_budget_field_without_a_budget(self):
        t, out = self.make()
        t("x")
        assert "budget_used" not in out[0][1]


class TestGate:
    def test_offered_tool_is_allowed(self):
        assert rs.gate_for(run(), "CURATE")("lb_radio") == "allow"

    def test_first_violation_is_rejected_second_halts(self):
        d = run()
        g = rs.gate_for(d, "CURATE")
        assert g("create_playlist") == "reject" and not d.halted
        assert g("delete_playlist") == "halt" and d.halted

    def test_write_is_refused_before_approval(self):
        d = run()
        assert rs.gate_for(d, "WRITE")("create_playlist") == "reject" and d.violations == 1

    def test_write_is_allowed_after_approval(self):
        assert rs.gate_for(run(approved=True), "WRITE")("create_playlist") == "allow"

    def test_gate_is_per_state(self):
        d = run()
        assert rs.gate_for(d, "WEATHER")("lb_radio") == "reject"
        assert rs.gate_for(d, "CURATE")("lb_radio") == "allow"


class TestStages:
    @pytest.mark.parametrize("state", list(st.STATES))
    def test_each_state_is_a_stage(self, state):
        assert rs.stage_of(st.Step(state, "x")) == state

    @pytest.mark.parametrize("state", ["DONE", "STOP"])
    def test_done_and_stop_are_not_stages(self, state):
        assert rs.stage_of(st.Step(state, "x")) is None


class TestStop:
    def test_sets_the_stop(self):
        d = run()
        rs.stop_run(d, "CURATE", "stuck", "no set")
        assert d.stop == {"state": "CURATE", "kind": "stuck", "message": "no set"}

    def test_the_first_stop_wins(self):
        d = run()
        rs.stop_run(d, "CURATE", "budget_exceeded", "a")
        rs.stop_run(d, "VERIFY", "stuck", "b")
        assert d.stop["kind"] == "budget_exceeded"

    def test_a_halted_run_keeps_policy_halt(self):
        d = run(halted=True)
        rs.stop_run(d, "CURATE", "budget_exceeded", "x")
        assert d.stop is None and st.final_status(d) == "policy_halt"

    def test_message_is_cut_to_300(self):
        d = run()
        rs.stop_run(d, "CURATE", "stuck", "x" * 900)
        assert len(d.stop["message"]) == 300

    def test_budget_kind_gives_budget_exceeded(self):
        d = run()
        rs.stop_run(d, "CURATE", "budget_exceeded")
        assert st.final_status(d) == "budget_exceeded"

    def test_other_kinds_give_stuck(self):
        d = run()
        rs.stop_run(d, "CURATE", "fatal")
        assert st.final_status(d) == "stuck"


class TestStopStep:
    def test_a_stuck_ladder_sets_the_stop(self):
        d = run()
        rs.apply_stop_step(d, st.Step("STOP", "stuck", {"state": "CURATE", "reason": "no_set_in_window"}))
        assert d.stop == {"state": "CURATE", "kind": "stuck", "message": "no_set_in_window"}
        assert st.final_status(d) == "stuck"

    def test_a_halt_is_left_alone(self):
        d = run(halted=True)
        rs.apply_stop_step(d, st.Step("STOP", "policy_halt"))
        assert d.stop is None and st.final_status(d) == "policy_halt"

    def test_an_existing_stop_is_kept(self):
        d = run()
        rs.stop_run(d, "CURATE", "budget_exceeded")
        rs.apply_stop_step(d, st.Step("STOP", "stuck", {"state": "VERIFY"}))
        assert d.stop["kind"] == "budget_exceeded"

    def test_no_detail_still_stops(self):
        d = run()
        rs.apply_stop_step(d, st.Step("STOP", "stuck"))
        assert d.stop["state"] == "?" and st.final_status(d) == "stuck"

    def test_a_step_that_is_not_stop_is_refused(self):
        with pytest.raises(ValueError):
            rs.apply_stop_step(run(), st.Step("CURATE", "select"))


def ok():
    return {"status": "ok", "reason": "ok", "attempts": 1, "value": {}, "reflections": [], "failure": None}


def failed(status="escalated", reason="attempts_exhausted", trigger="tool_error", category="input", message="bad"):
    return {"status": status, "reason": reason, "attempts": 3, "value": None, "reflections": [],
            "failure": {"trigger": trigger, "message": message, "category": category, "tool": None}}


class TestWorkerOutcome:
    def test_ok(self):
        d = run()
        assert rs.worker_outcome(d, "CURATE", ok()) == "ok" and d.stop is None

    def test_a_failed_weather_worker_degrades_and_the_run_continues(self):
        d = run()
        assert rs.worker_outcome(d, "WEATHER", failed(reason="reflection_ignored")) == "degraded"
        assert d.weather_failed and d.stop is None

    def test_weather_schema_change_degrades(self):
        d = run()
        r = failed(reason="server_schema_changed", category="fatal")
        assert rs.worker_outcome(d, "WEATHER", r) == "degraded" and d.weather_failed

    def test_a_failed_curator_stops_the_run(self):
        d = run()
        assert rs.worker_outcome(d, "CURATE", failed(category="input", message="bad tag")) == "stopped"
        assert d.stop == {"state": "CURATE", "kind": "input", "message": "bad tag"}
        assert st.final_status(d) == "stuck"

    def test_missing_category_counts_as_fatal(self):
        d = run()
        rs.worker_outcome(d, "CURATE", failed(category=None))
        assert d.stop["kind"] == "fatal"

    def test_radio_cap_lets_the_ladder_decide(self):
        d = run()
        r = failed(status="stopped", reason="cap_reached", trigger="cap_reached", category=None)
        assert rs.worker_outcome(d, "CURATE", r) == "continue" and d.stop is None

    def test_budget_flag_stops_even_an_optional_state(self):
        d = run()
        g = rs.BudgetGuard(msg.RunBudget(1))
        g.charge("a")
        with pytest.raises(msg.BudgetExceeded):
            g.charge("b")
        assert rs.worker_outcome(d, "WEATHER", failed(reason="x"), g) == "stopped"
        assert not d.weather_failed and st.final_status(d) == "budget_exceeded"

    def test_budget_reason_without_a_guard_stops(self):
        d = run()
        r = failed(status="stopped", reason="budget_exceeded", trigger="budget_exceeded", category=None)
        assert rs.worker_outcome(d, "CURATE", r) == "stopped" and st.final_status(d) == "budget_exceeded"

    def test_budget_during_reflection_stops(self):
        d = run()
        assert rs.worker_outcome(d, "WEATHER", failed(reason="budget_exceeded")) == "stopped"
        assert st.final_status(d) == "budget_exceeded"

    def test_halted_run_is_stopped_as_policy_halt(self):
        d = run(halted=True)
        assert rs.worker_outcome(d, "CURATE", failed(reason="policy_halt")) == "stopped"
        assert d.stop is None and st.final_status(d) == "policy_halt"

    def test_a_clean_result_after_a_halt_is_still_stopped(self):
        assert rs.worker_outcome(run(halted=True), "CURATE", ok()) == "stopped"

    def test_garbage_result_is_a_fatal_failure(self):
        d = run()
        assert rs.worker_outcome(d, "CURATE", None) == "stopped" and d.stop["kind"] == "fatal"

    def test_garbage_failure_field_is_tolerated(self):
        d = run()
        assert rs.worker_outcome(d, "WEATHER", {"status": "escalated", "failure": "oops"}) == "degraded"

    def test_context_failure_degrades_to_an_unknown_window(self):
        d = run()
        assert rs.worker_outcome(d, "CONTEXT", failed()) == "degraded"
        assert d.listens["status"] == "unknown" and d.stop is None


class TestPayload:
    def full(self):
        d = run(forecast=[{"hour": 12}], tracks=[{"recording_mbid": "m1"}], radio_calls=1, tags_used=["acoustic"],
                tag_order=["acoustic", "folk"], title="Sunny", artists=[{"name": "Pearl Jam", "source": "user"}])
        weather = {"bucket": "cold_clear", "band": "afternoon", "candidates": ["acoustic"], "hours": [12]}
        meta = {"request": "Something in Missoula", "hours": [12, 13], "day_offset": 0, "notes": []}
        return d, weather, meta

    def test_round_trip_through_json(self):
        d, w, m = self.full()
        text = json.dumps(rs.dump_payload(d, weather=w, meta=m), sort_keys=True)
        d2, w2, m2 = rs.load_payload(json.loads(text))
        assert d2.to_dict() == d.to_dict() and w2 == w and m2 == m

    def test_no_weather_is_allowed(self):
        d, _, m = self.full()
        _, w2, _ = rs.load_payload(rs.dump_payload(d, weather=None, meta=m))
        assert w2 is None

    def test_payload_has_a_version(self):
        d, w, m = self.full()
        assert rs.dump_payload(d, weather=w, meta=m)["version"] == rs.PAYLOAD_VERSION

    @pytest.mark.parametrize("bad", [None, [], "x", {}, {"version": 99, "data": {}, "meta": {}}])
    def test_unknown_payloads_are_refused(self, bad):
        with pytest.raises(ValueError):
            rs.load_payload(bad)

    def test_missing_data_is_refused(self):
        with pytest.raises(ValueError):
            rs.load_payload({"version": 1, "weather": None, "meta": {}})

    def test_weather_of_the_wrong_type_is_refused(self):
        d, _, m = self.full()
        p = rs.dump_payload(d, weather=None, meta=m)
        p["weather"] = "sunny"
        with pytest.raises(ValueError):
            rs.load_payload(p)

    def test_unknown_run_field_is_refused(self):
        d, w, m = self.full()
        p = rs.dump_payload(d, weather=w, meta=m)
        p["data"]["nope"] = 1
        with pytest.raises(ValueError):
            rs.load_payload(p)

    def test_loaded_weather_and_meta_are_copies(self):
        d, w, m = self.full()
        p = rs.dump_payload(d, weather=w, meta=m)
        _, w2, m2 = rs.load_payload(p)
        w2["bucket"], m2["request"] = "x", "x"
        assert p["weather"]["bucket"] == "cold_clear" and p["meta"]["request"] == "Something in Missoula"

    def test_resume_continues_with_next_step_state(self):
        d, w, m = self.full()
        d.approved = True
        d2, _, _ = rs.load_payload(rs.dump_payload(d, weather=w, meta=m))
        assert d2.approved is True and d2.title == "Sunny" and d2.tags_used == ["acoustic"]
