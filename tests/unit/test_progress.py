"""Checkpoint policy: done stages, saving through the real Store, reading the latest state, kill and resume."""
import pytest

import checkpoints as ck
import progress as pg
import run_support as rs
import states as st

CFG = st.Config(table_tags=("ambient", "piano", "jazz", "folk"), fallback_zone="America/Denver",
                default_prompt="ambient")
NOW = "2026-11-24T14:15:00"
ORDER = list(st.STATES)
MBIDS = [f"m{i:03d}" for i in range(10)]
LISTENS = {"status": "covered", "excluded_mbids": [], "in_window": 0, "unmapped": 0}
META = {"request": "Something in Missoula", "hours": [12, 13], "day_offset": 0, "notes": []}
WEATHER = {"bucket": "cold_clear", "band": "afternoon", "candidates": ["folk"], "hours": [12, 13]}
DENY = ["tok-secret-1"]


def run(**kw):
    d = st.RunData(run_id="r-1", city="Missoula", forecast=[{"hour": 12}], listens=dict(LISTENS))
    for k, v in kw.items():
        setattr(d, k, v)
    return d


def pooled(**kw):
    """A run with a 10-track pool and a 10-track selection, half verified unless told otherwise."""
    base = dict(tracks=[{"recording_mbid": m, "creator": f"a{i}", "duration": 300000} for i, m in enumerate(MBIDS)],
                radio_calls=1, tags_used=["folk"], selection=list(MBIDS), verified=MBIDS[:5])
    base.update(kw)
    return run(**base)


@pytest.fixture
def path(tmp_path):
    return str(tmp_path / "c.sqlite")


@pytest.fixture
def store(path):
    s = ck.Store(path, deny=DENY)
    yield s
    s.close()


def save(store, state, d, n=1, status="started", meta=META):
    return pg.checkpoint(store, "r-1", state, d, WEATHER, meta, NOW, n, status)


class TestDoneStages:
    @pytest.mark.parametrize("state,expected", [
        ("LOCATION", []),
        ("WEATHER", ["LOCATION"]),
        ("CONTEXT", ["LOCATION", "WEATHER"]),
        ("CURATE", ["LOCATION", "WEATHER", "CONTEXT"]),
        ("VERIFY", ["LOCATION", "WEATHER", "CONTEXT"]),
        ("APPROVE", ["LOCATION", "WEATHER", "CONTEXT", "CURATE", "VERIFY"]),
        ("WRITE", ["LOCATION", "WEATHER", "CONTEXT", "CURATE", "VERIFY", "APPROVE"]),
    ])
    def test_prefix_without_the_revisitable_stage(self, state, expected):
        assert pg.done_stages(state, run()) == expected

    def test_a_created_playlist_finishes_every_stage(self):
        assert pg.done_stages("DONE", run(playlist_mbid="p1")) == ORDER

    def test_a_declined_run_never_finishes_write(self):
        assert pg.done_stages("DONE", run(approved=False)) == ORDER[:6]

    @pytest.mark.parametrize("state", ["STOP", "nope", None])
    def test_unknown_states_finish_nothing(self, state):
        assert pg.done_stages(state, run()) == []


class TestStopStage:
    def test_the_stops_own_state(self):
        assert pg.stop_stage(run(stop={"state": "CURATE", "kind": "stuck"}), "VERIFY") == "CURATE"

    def test_falls_back_to_the_last_state(self):
        assert pg.stop_stage(run(stop={"state": "?", "kind": "stuck"}), "VERIFY") == "VERIFY"
        assert pg.stop_stage(run(halted=True), "CURATE") == "CURATE"

    def test_nothing_known(self):
        assert pg.stop_stage(run(), None) is None and pg.stop_stage(run(), "DONE") is None


class TestCheckpoint:
    def test_the_current_stage_is_started(self, store):
        out = save(store, "LOCATION", run())
        assert store.statuses("r-1") == {"LOCATION": "started"} and out["saved"] == "LOCATION" and out["done"] == []

    def test_finished_stages_become_done(self, store):
        out = save(store, "CONTEXT", run())
        assert store.statuses("r-1") == {"LOCATION": "done", "WEATHER": "done", "CONTEXT": "started"}
        assert out["done"] == ["LOCATION", "WEATHER"]

    def test_calling_twice_is_safe(self, store):
        save(store, "CONTEXT", run())
        out = save(store, "CONTEXT", run(), n=2)
        assert out["done"] == [] and out["refused"] is None and store.statuses("r-1")["CONTEXT"] == "started"

    def test_curate_stays_open_while_verify_can_send_the_run_back(self, store):
        save(store, "CURATE", run())
        save(store, "VERIFY", pooled(), n=2)
        assert store.statuses("r-1")["CURATE"] == "started" and store.statuses("r-1")["VERIFY"] == "started"
        save(store, "VERIFY", pooled(), n=3)             # a re-select and another verify: no error
        save(store, "APPROVE", pooled(verified=list(MBIDS)), n=4)
        s = store.statuses("r-1")
        assert s["CURATE"] == "done" and s["VERIFY"] == "done" and s["APPROVE"] == "started"

    def test_a_deny_string_is_refused_not_raised(self, store):
        out = save(store, "WEATHER", run(), meta={**META, "request": "play tok-secret-1 now"})
        assert out["refused"] and pg.statuses(store, "r-1") == {}
        assert save(store, "WEATHER", run(), n=2)["refused"] is None and store.statuses("r-1")["WEATHER"] == "started"

    def test_a_created_playlist_finishes_the_run(self, store):
        save(store, "DONE", run(playlist_mbid="p1", approved=True, title="T"))
        assert set(store.statuses("r-1").values()) == {"done"} and len(store.statuses("r-1")) == 7
        assert pg.plan(store, "r-1")["first"] is None
        assert save(store, "DONE", run(playlist_mbid="p1"), n=9)["done"] == []

    def test_a_declined_run_has_no_write_row(self, store):
        save(store, "DONE", run(approved=False, title="T"))
        assert "WRITE" not in store.statuses("r-1") and store.statuses("r-1")["APPROVE"] == "done"

    def test_a_stop_is_saved_as_failed_and_resumes_there(self, store):
        d = run(stop={"state": "CURATE", "kind": "stuck", "message": "no set"})
        save(store, pg.stop_stage(d, "CURATE"), d, status="failed")
        assert store.statuses("r-1")["CURATE"] == "failed" and pg.plan(store, "r-1")["first"] == "CURATE"

    def test_the_counter_is_stored(self, store):
        save(store, "WEATHER", run(), n=7)
        assert store.load("r-1", "WEATHER")["payload"]["n"] == 7


class TestLatest:
    def test_the_highest_counter_wins_across_stages(self, store):
        save(store, "CURATE", run(), n=1)
        save(store, "CURATE", run(radio_calls=1, tags_used=["folk"]), n=2)
        d, w, m = pg.latest(store, "r-1")
        assert d.radio_calls == 1 and w == WEATHER and m == META

    def test_the_newest_stage_row_wins(self, store):
        save(store, "WEATHER", run(), n=1)
        save(store, "CONTEXT", run(radio_calls=2), n=2)
        assert pg.latest(store, "r-1")[0].radio_calls == 2

    def test_unknown_run(self, store):
        with pytest.raises(ck.UnknownRun):
            pg.latest(store, "nope")

    def test_a_payload_of_another_version_is_refused(self, store):
        store.save("r-1", "LOCATION", "started", {"version": 99, "n": 1}, NOW)
        with pytest.raises(ValueError):
            pg.latest(store, "r-1")


class TestEmptyAndOdd:
    def test_an_unknown_run_has_no_statuses(self, store):
        assert pg.statuses(store, "nope") == {}

    def test_the_first_save_of_a_run_works(self, store):
        assert save(store, "LOCATION", run())["refused"] is None

    def test_plan_of_an_unknown_run_raises(self, store):
        with pytest.raises(ck.UnknownRun):
            pg.plan(store, "nope")

    def test_a_stage_without_a_row_is_skipped(self, store):
        save(store, "WEATHER", run(), n=1)
        assert pg.latest(store, "r-1")[0].city == "Missoula"

    def test_a_non_integer_counter_counts_as_zero(self, store):
        bad = rs.dump_payload(run(radio_calls=2), weather=WEATHER, meta=META)
        bad["n"] = "x"
        good = rs.dump_payload(run(radio_calls=1), weather=WEATHER, meta=META)
        good["n"] = 1
        store.save("r-1", "LOCATION", "started", bad, NOW)
        store.save("r-1", "WEATHER", "started", good, NOW)
        assert pg.latest(store, "r-1")[0].radio_calls == 1


class TestKillAndResume:
    def reopen(self, store, path):
        store.close()
        return ck.Store(path, deny=DENY)

    def test_a_crash_in_verify_keeps_the_pool_and_the_radio_call(self, store, path):
        save(store, "VERIFY", pooled())
        s2 = self.reopen(store, path)
        try:
            d, _, _ = pg.latest(s2, "r-1")
            assert d.radio_calls == 1 and d.tags_used == ["folk"] and len(d.tracks) == 10
            assert st.next_step(d, CFG) == st.Step("VERIFY", "verify", {"mbids": MBIDS[5:]})
            p = pg.plan(s2, "r-1")
            assert p["skip"] == ["LOCATION", "WEATHER", "CONTEXT"] and not pg.needs_duplicate_check(p)
        finally:
            s2.close()

    def test_a_crash_in_write_asks_for_a_duplicate_check(self, store, path):
        save(store, "WRITE", pooled(verified=list(MBIDS), approved=True, title="Sunny"))
        s2 = self.reopen(store, path)
        try:
            d, w, m = pg.latest(s2, "r-1")
            assert d.title == "Sunny" and d.approved is True and w == WEATHER and m == META
            assert st.next_step(d, CFG) == st.Step("WRITE", "write", {"mbids": MBIDS})
            p = pg.plan(s2, "r-1")
            assert p["first"] == "WRITE" and pg.needs_duplicate_check(p)
        finally:
            s2.close()

    def test_a_crash_in_approve_does_not_ask_for_a_duplicate_check(self, store, path):
        save(store, "APPROVE", pooled(verified=list(MBIDS), title="Sunny"))
        s2 = self.reopen(store, path)
        try:
            assert pg.plan(s2, "r-1")["first"] == "APPROVE" and not pg.needs_duplicate_check(pg.plan(s2, "r-1"))
        finally:
            s2.close()

    def test_a_finished_run_resumes_to_nothing(self, store, path):
        save(store, "DONE", pooled(verified=list(MBIDS), approved=True, title="Sunny", playlist_mbid="p1"))
        s2 = self.reopen(store, path)
        try:
            d, _, _ = pg.latest(s2, "r-1")
            assert st.next_step(d, CFG) == st.Step("DONE", "created") and not pg.needs_duplicate_check(pg.plan(s2, "r-1"))
        finally:
            s2.close()

    def test_done_stages_are_not_saved_again_after_a_resume(self, store, path):
        save(store, "VERIFY", pooled())
        s2 = self.reopen(store, path)
        try:
            d, w, m = pg.latest(s2, "r-1")
            out = pg.checkpoint(s2, "r-1", "VERIFY", d, w, m, NOW, 5)
            assert out["done"] == [] and out["refused"] is None
        finally:
            s2.close()
