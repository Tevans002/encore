"""VERIFY waits longer before its one retry (MusicBrainz 503s, Part 3.3: one retry with backoff); other
code-run tools keep the short wait. Reuses the fakes in test_driver.py."""
import dataclasses
import sys
from pathlib import Path

import driver as dr

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_driver import CFG, G1, Rig, fail_json  # noqa: E402


def run_with_sleeps(rig):
    sleeps = []
    deps = dataclasses.replace(rig.deps(), sleep=sleeps.append)
    return dr.run(deps, CFG, G1, workers=rig.workers()), sleeps


def test_the_delays():
    assert dr.VERIFY_RETRY_DELAY_S == 5.0 and dr.RETRY_DELAY_S == 1.0


def test_a_verify_retry_waits_longer_and_costs_one_unit():
    rig = Rig(transient={"m002"})
    out, sleeps = run_with_sleeps(rig)
    assert out["status"] == "answered" and sleeps == [5.0]
    assert rig.verified.count("m002") == 2 and out["used"] == 15


def test_no_failure_no_wait():
    assert run_with_sleeps(Rig())[1] == []


def test_a_listens_retry_keeps_the_short_wait():
    rig = Rig()
    first = {"done": False}
    real = rig.listens

    def flaky(count):
        if not first["done"]:
            first["done"] = True
            return fail_json("transient", "HTTP 503")
        return real(count)
    rig.listens = flaky
    out, sleeps = run_with_sleeps(rig)
    assert out["status"] == "answered" and sleeps == [1.0]
