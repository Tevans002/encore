import json

import pytest

import states as st

TABLE = ("ambient", "piano", "jazz", "folk", "acoustic", "classical")


def cfg():
    return st.Config(table_tags=TABLE, fallback_zone="America/Denver", default_prompt="ambient")


def ready():
    d = st.RunData(run_id="r1")
    d.city, d.forecast = "Missoula", []
    d.listens = {"status": "covered", "excluded_mbids": [], "in_window": 0, "unmapped": 0}
    return d


def test_default_is_none_and_next_step_ignores_the_title():
    d = ready()
    assert d.title is None
    before = st.next_step(d, cfg())
    st.set_title(d, "Missoula afternoon 2026-11-24 14:15")
    assert st.next_step(d, cfg()) == before


def test_set_title_stores_a_clean_copy():
    d = ready()
    assert st.set_title(d, "  Missoula \n afternoon\t2026-11-24 ") == "Missoula afternoon 2026-11-24"
    assert d.title == "Missoula afternoon 2026-11-24"


@pytest.mark.parametrize("bad", ["", "   ", "\n", "x" * 101, None, 5, ["a"], "a[b", "a]b", "[Encore] x", "a<b",
                                 "a>b", "a{b", "a}b", "a|b", 'a"b', "a\\b", "a\x00b", "a\x07b", "a\x7fb"])
def test_set_title_rejects_bad_titles(bad):
    d = ready()
    with pytest.raises(ValueError):
        st.set_title(d, bad)
    assert d.title is None


def test_length_boundary():
    d = ready()
    assert st.set_title(d, "x" * 100) == "x" * 100


def test_same_title_is_idempotent_and_a_different_one_is_refused():
    d = ready()
    st.set_title(d, "Missoula")
    assert st.set_title(d, " Missoula ") == "Missoula"
    with pytest.raises(ValueError):
        st.set_title(d, "Elsewhere")
    assert d.title == "Missoula"


@pytest.mark.parametrize("approved", [True, False])
def test_refused_once_approval_was_asked(approved):
    d = ready()
    d.approved = approved
    with pytest.raises(ValueError):
        st.set_title(d, "Missoula")
    assert d.title is None


def test_round_trip_and_old_checkpoints():
    d = ready()
    st.set_title(d, "Missoula")
    assert st.RunData.from_dict(json.loads(json.dumps(d.to_dict()))).title == "Missoula"
    old = d.to_dict()
    del old["title"]
    assert st.RunData.from_dict(old).title is None


def test_the_title_survives_to_the_write_step():
    d = ready()
    d.selection, d.verified = ["m1"], ["m1"]
    st.set_title(d, "Missoula")
    d.approved = True
    step = st.next_step(d, cfg())
    assert (step.state, step.action) == ("WRITE", "write") and d.title == "Missoula"
