"""Memory is written only when a run really ends. A stuck stop, which --resume can continue, writes none;
the publisher still decides for budget_exceeded and policy_halt. Reuses the fakes in test_driver.py."""
import sys
from pathlib import Path

import pytest

import checkpoints as ck

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_driver import G2, Rig  # noqa: E402


@pytest.fixture
def store(tmp_path):
    s = ck.Store(str(tmp_path / "c.sqlite"), deny=["tok-secret-1"])
    yield s
    s.close()


def memory_events(rig):
    return [f for e, f in rig.events if e == "memory_write"]


class TestMemoryOnlyAtTheEnd:
    def test_a_blank_city_answer_writes_no_memory(self):
        rig = Rig(answers=["   "])
        out = rig.run(G2)
        assert out["status"] == "stuck" and rig.calls_of("memory") == []
        assert out["memory"] == {"requested": False, "reason": "resumable_stop"}
        ev = memory_events(rig)
        assert len(ev) == 1 and ev[0]["verdict"] == "skipped" and ev[0]["reason"] == "resumable_stop"

    def test_a_supervisor_stop_writes_no_memory(self):
        rig = Rig(stop_at="request_approval")
        out = rig.run()
        assert out["status"] == "stuck" and rig.calls_of("memory") == []

    def test_a_verify_stop_then_resume_writes_memory_once(self, store):
        first = Rig(store=store, fatal={"m003"})
        out1 = first.run()
        assert out1["status"] == "stuck" and first.calls_of("memory") == []
        again = Rig(store=store)
        out2 = again.run(resume_id=out1["run_id"])
        assert out2["status"] == "answered" and again.calls_of("memory") == [("memory", "answered")]

    def test_a_declined_run_still_writes_memory(self):
        rig = Rig(approve=False)
        assert rig.run()["status"] == "answered" and rig.calls_of("memory") == [("memory", "answered")]

    @pytest.mark.parametrize("kw,status", [({"limit": 5}, "budget_exceeded"), ({"halt": True}, "policy_halt")])
    def test_other_stops_still_reach_the_publisher_which_skips_them(self, kw, status):
        rig = Rig(**kw)
        assert rig.run()["status"] == status and rig.calls_of("memory") == [("memory", status)]
