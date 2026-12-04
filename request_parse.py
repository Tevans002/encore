"""Pure parsing of the user's request: city, part of day, artist, lengths. No model, no network.

The driver validates the artist with states.artist_prompt and passes it to states.add_artist(source="user").
"""
import re

DEFAULT_TRACKS, DEFAULT_MINUTES, DEFAULT_DAYS = 10, 50, 3
MAX_ARTIST_WORDS = 4
PARTS = {"morning": [8, 9, 10, 11], "afternoon": [12, 13, 14, 15, 16, 17],
         "evening": [17, 18, 19, 20, 21], "night": [22, 23]}
_WORD = {"morning": "morning", "afternoon": "afternoon", "evening": "evening",
         "tonight": "night", "night": "night"}
_NOT_NAMES = frozenset({"Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
                        "Today", "Tomorrow", "Tonight", "January", "February", "March", "April", "May",
                        "June", "July", "August", "September", "October", "November", "December"})
_CAP = r"[A-Z][\w'’.&/-]*"
_NAME = rf"({_CAP}(?: {_CAP}){{0,{MAX_ARTIST_WORDS - 1}}})"
_CITY = re.compile(rf"\bin {_NAME}")
_ARTIST = re.compile(rf"\b(?i:by|like) {_NAME}")


def _clean(name):
    name = name.strip().rstrip(".,!?")
    words = name.split(" ")
    if not name or any(w in _NOT_NAMES for w in words):
        return None
    return name


def _first(pattern, text):
    for m in pattern.finditer(text):
        name = _clean(m.group(1))
        if name and name in text:
            return name
    return None


def hours_for(text, local_hour):
    """(hours, day_offset). A named part of day wins; otherwise the band of the local hour."""
    low = text.lower()
    offset = 1 if "tomorrow" in low else 0
    for word, part in _WORD.items():
        if re.search(rf"\b{word}\b", low):
            return list(PARTS[part]), offset
    if local_hour < 5:
        return [0, 1, 2, 3, 4], offset
    if local_hour < 11:
        return list(PARTS["morning"]), offset
    if local_hour < 17:
        return list(PARTS["afternoon"]), offset
    if local_hour < 22:
        return list(PARTS["evening"]), offset
    return list(PARTS["night"]), offset


def _num(pattern, text):
    m = re.search(pattern, text, re.I)
    return int(m.group(1)) if m else None


def parse_request(text, local_hour):
    """Everything code can read from the request. `notes` are one-line facts for the final reply."""
    text = text if isinstance(text, str) else ""
    hours, offset = hours_for(text, local_hour)
    tracks = _num(r"\b(\d{1,3})\s+tracks?\b", text)
    minutes = _num(r"\b(\d{1,3})\s*(?:min|minutes)\b", text)
    days = _num(r"\blast\s+(\d{1,2})\s+days?\b", text)
    asked = {"tracks": tracks, "minutes": minutes, "days": days}
    notes = []
    if all(v is None for v in asked.values()):
        notes.append(f"You gave no length or window, so I used {DEFAULT_TRACKS} tracks, about "
                     f"{DEFAULT_MINUTES} minutes and a {DEFAULT_DAYS}-day window.")
    elif (tracks, minutes, days) != (tracks if tracks in (None, DEFAULT_TRACKS) else -1,
                                     minutes if minutes in (None, DEFAULT_MINUTES) else -1,
                                     days if days in (None, DEFAULT_DAYS) else -1):
        notes.append(f"Custom lengths are not supported yet, so I used {DEFAULT_TRACKS} tracks, about "
                     f"{DEFAULT_MINUTES} minutes and a {DEFAULT_DAYS}-day window.")
    return {"city": _first(_CITY, text), "artist": _first(_ARTIST, text), "hours": hours,
            "day_offset": offset, "asked": asked, "notes": notes}
