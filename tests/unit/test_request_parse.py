"""Request parsing: city, part of day, artist, lengths. Pure, no network, no model."""
import pytest

import request_parse as rp

G1 = ("Something for this afternoon in Missoula. 10 tracks, about 50 minutes, "
      "nothing I've played in the last 3 days. Save it.")
G2 = "Make me something for today's weather."


class TestCity:
    def test_golden_1(self):
        assert rp.parse_request(G1, 9)["city"] == "Missoula"

    def test_golden_2_has_no_city(self):
        assert rp.parse_request(G2, 9)["city"] is None

    def test_two_word_city(self):
        assert rp.parse_request("Something in Salt Lake City tonight", 9)["city"] == "Salt Lake City"

    def test_lowercase_word_after_in_is_not_a_city(self):
        assert rp.parse_request("nothing played in the last 3 days", 9)["city"] is None

    def test_trailing_punctuation_is_dropped(self):
        assert rp.parse_request("Music in Butte.", 9)["city"] == "Butte"

    def test_non_text_request(self):
        r = rp.parse_request(None, 9)
        assert r["city"] is None and r["artist"] is None


class TestHours:
    @pytest.mark.parametrize("word,hours", [
        ("morning", [8, 9, 10, 11]), ("afternoon", [12, 13, 14, 15, 16, 17]),
        ("evening", [17, 18, 19, 20, 21]), ("tonight", [22, 23]), ("night", [22, 23])])
    def test_named_part_wins_over_the_clock(self, word, hours):
        assert rp.parse_request(f"Music this {word}", 3)["hours"] == hours

    @pytest.mark.parametrize("hour,first", [(2, 0), (5, 8), (10, 8), (11, 12), (16, 12), (17, 17), (21, 17), (22, 22)])
    def test_no_part_uses_the_local_hour(self, hour, first):
        assert rp.parse_request(G2, hour)["hours"][0] == first

    def test_tomorrow_moves_the_day(self):
        r = rp.parse_request("Something tomorrow morning", 9)
        assert r["day_offset"] == 1 and r["hours"][0] == 8

    def test_today_is_offset_zero(self):
        assert rp.parse_request(G1, 9)["day_offset"] == 0

    def test_each_call_returns_a_fresh_list(self):
        rp.parse_request(G1, 9)["hours"].append(99)
        assert 99 not in rp.parse_request(G1, 9)["hours"]


class TestArtist:
    def test_by(self):
        assert rp.parse_request("Something by Pearl Jam this afternoon in Missoula", 9)["artist"] == "Pearl Jam"

    def test_like(self):
        assert rp.parse_request("Something like Radiohead tonight", 9)["artist"] == "Radiohead"

    def test_lowercase_after_by_is_not_an_artist(self):
        assert rp.parse_request("Something by this afternoon", 9)["artist"] is None

    def test_day_names_are_not_artists(self):
        assert rp.parse_request("I need it by Friday", 9)["artist"] is None

    def test_golden_1_names_no_artist(self):
        assert rp.parse_request(G1, 9)["artist"] is None

    def test_at_most_four_words(self):
        r = rp.parse_request("Something like A B C D E F", 9)
        assert r["artist"] == "A B C D"

    def test_name_stops_at_a_lowercase_word(self):
        assert rp.parse_request("Something by Pearl Jam in Missoula", 9)["artist"] == "Pearl Jam"

    def test_name_is_verbatim_in_the_request(self):
        text = "Something like Pear1 Jam please"
        assert rp.parse_request(text, 9)["artist"] in text

    def test_forbidden_characters_cannot_enter_the_name(self):
        r = rp.parse_request('Something like Evil" (artist:x)', 9)
        assert r["artist"] is None or not any(c in r["artist"] for c in '"():;<>{}[]|\\')


class TestLengths:
    def test_golden_1_values_equal_the_defaults_so_no_note(self):
        r = rp.parse_request(G1, 9)
        assert r["asked"] == {"tracks": 10, "minutes": 50, "days": 3} and r["notes"] == []

    def test_golden_2_gets_the_defaults_note(self):
        notes = rp.parse_request(G2, 9)["notes"]
        assert len(notes) == 1 and "10 tracks" in notes[0] and "50 minutes" in notes[0] and "3-day" in notes[0]

    def test_custom_length_is_reported_not_applied(self):
        r = rp.parse_request("Give me 20 tracks in Missoula", 9)
        assert r["asked"]["tracks"] == 20
        assert len(r["notes"]) == 1 and "not supported" in r["notes"][0]

    def test_custom_window_is_reported(self):
        assert "not supported" in rp.parse_request("nothing in the last 7 days", 9)["notes"][0]

    def test_notes_are_one_line(self):
        for t in (G1, G2, "20 tracks"):
            assert all("\n" not in n for n in rp.parse_request(t, 9)["notes"])
