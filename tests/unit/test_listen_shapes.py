"""excluded_window reads both listen shapes: raw ListenBrainz (fixtures) and the flat get_recent_listens output."""
import states as st

NOW = 1_800_000_000
HOUR = 3600


def flat(mbid, ago=HOUR):
    return {"listened_at": NOW - ago, "artist": "a", "track": "t", "recording_mbid": mbid}


def raw(mbid, ago=HOUR):
    return {"listened_at": NOW - ago,
            "track_metadata": {"artist_name": "a", "track_name": "t", "mbid_mapping": {"recording_mbid": mbid}}}


def test_flat_listens_are_excluded():
    w = st.excluded_window([flat("m1"), flat("m2")], NOW)
    assert w["excluded_mbids"] == ["m1", "m2"] and w["unmapped"] == 0


def test_raw_listens_still_work():
    assert st.excluded_window([raw("m1")], NOW)["excluded_mbids"] == ["m1"]


def test_a_flat_listen_without_a_mapping_is_unmapped():
    w = st.excluded_window([flat(None), flat("")], NOW)
    assert w["excluded_mbids"] == [] and w["unmapped"] == 2


def test_a_raw_listen_without_a_mapping_is_unmapped():
    listen = {"listened_at": NOW - HOUR, "track_metadata": {"track_name": "t"}}
    assert st.excluded_window([listen], NOW)["unmapped"] == 1


def test_mixed_shapes_and_duplicates():
    w = st.excluded_window([flat("m1"), raw("m1"), raw("m2")], NOW)
    assert w["excluded_mbids"] == ["m1", "m2"]


def test_old_flat_listens_are_not_excluded():
    w = st.excluded_window([flat("m1", ago=4 * 86400)], NOW)
    assert w["excluded_mbids"] == [] and w["status"] == "covered"


def test_the_excluded_mbid_blocks_the_track():
    d = st.RunData(city="x", tracks=[{"recording_mbid": "m1"}, {"recording_mbid": "m2"}])
    st.apply_listens(d, st.excluded_window([flat("m1")], NOW))
    assert st._blocked(d) == {0}
