#!/usr/bin/env python3
"""Run one hotel day through the Azzurro hotel API.

Usage:
    export HOTEL_API_KEY="..."         # optional, otherwise asked at start
    python hotel_manager.py            # start a fresh day
    python hotel_manager.py --resume   # continue the same day after a crash

Files written in the working directory:
    hotel_state.json    saved state, used by --resume
    hotel_manager.log   full run log
"""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import random
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

import requests

API_BASE = "https://ai-interview.azzurrohotels.com:3007/api/hotel/v1"
STATE_FILE = Path("hotel_state.json")
LOG_FILE = Path("hotel_manager.log")

# The API allows 5 requests per second. Stay below that.
MAX_REQUESTS_PER_SECOND = 4.5
MAX_ATTEMPTS = 5
REQUEST_TIMEOUT_SECONDS = 15
LOOP_PAUSE_SECONDS = 0.1
EVENT_PAGE_LIMIT = 50
STATUS_EVERY_CYCLES = 10
BOOKING_RETRY_SECONDS = 3
BOOKING_REFRESH_SECONDS = 60
MAX_EVENT_PAGES_PER_CYCLE = 20
SEEN_EVENT_LIMIT = 3000
MAX_MESSAGE_ATTEMPTS = 10
MAX_MESSAGE_DEFERRALS = 5

CLEANERS = 2
CLEANING_MINUTES = 30
REPAIR_MINUTES = 45
DEFAULT_HOLD_MINUTES = 60
WAIT_LIMIT_MINUTES = 30
# Hotel minutes to wait for the booking report before guessing a room type.
UNKNOWN_TYPE_WAIT_MINUTES = 4

DAY_MINUTES = 24 * 60
FLOORS = 4
ROOMS_PER_FLOOR = 5
ROOMS = frozenset(
    floor * 100 + slot
    for floor in range(1, FLOORS + 1)
    for slot in range(1, ROOMS_PER_FLOOR + 1)
)

KIND_SINGLE = "single"
KIND_DOUBLE = "double"
KIND_FAMILY = "family"
KIND_RANK = {KIND_SINGLE: 1, KIND_DOUBLE: 2, KIND_FAMILY: 3}

CANCELLED_STATUSES = ("cancelled", "canceled")
FINISHED_STATUSES = ("finished", "closed", "ended", "complete", "completed")
CURSOR_KEYS = ("next", "next_after", "next_cursor", "cursor")

TIME_PATTERN = re.compile(r"(\d{1,2}):(\d{2})")
CLOCK_PATTERN = re.compile(r"\b\d{1,2}:\d{2}\b")
ROOM_PATTERN = re.compile(r"\b\d{3}\b")
DURATION_PATTERN = re.compile(r"\bfor\s+(\d+)\s*(hours?|hrs?|minutes?|mins?)\b")
PARTY_PATTERN = re.compile(
    r"\b(\d+|one|two|three|four)\s+(?:adults?|guests?|people|persons?)\b"
)
WORD_COUNTS = {"one": 1, "two": 2, "three": 3, "four": 4}
FLOOR_WORDS = {"ground": 1, "first": 1, "second": 2, "third": 3, "fourth": 4}
FLOOR_LIMIT_PATTERN = re.compile(
    r"\b(?:above|higher than|over|beyond|past)\s+(?:the\s+)?"
    r"(ground|first|second|third|fourth|\d)\s+floor\b"
    r"|\b(?:above|higher than|over)\s+floor\s+(\d)\b"
)
MIN_FLOOR_PATTERN = re.compile(
    r"\bfloor\s+(\d)\s+or\s+(?:higher|above|up)"
    r"|\b(ground|first|second|third|fourth)\s+floor\s+or\s+(?:higher|above|up)"
)
HIGH_FLOOR_PHRASES = (
    "top half",
    "upper half",
    "upper levels",
    "top floors",
    "higher floor",
    "upper floor",
    "high floor",
    "higher up",
)
LOW_FLOOR_PHRASES = (
    "lowest levels",
    "lowest floors",
    "two lowest",
    "lowest two",
    "bottom two",
    "lower floor",
    "lower level",
    "low floor",
    "low level",
    "looks down",
    "look down",
)
HEIGHTS_PHRASES = ("heights", "afraid of height", "scared of height")
BUSY_UNTIL_PATTERN = re.compile(r"busy until (\d{1,2}:\d{2})")
EXTRA_GUEST_PHRASES = (
    "joining me",
    "joining us",
    "is joining",
    "are joining",
    "join me",
    "join us",
    "coming too",
    "also coming",
    "extra guest",
    "another guest",
    "one more guest",
    "plus one",
    "my partner",
    "my wife",
    "my husband",
    "my girlfriend",
    "my boyfriend",
    "got the days off",
    "partner is coming",
    "partner can come",
    "we are two",
    "there are two of us",
)
BIGGER_PHRASES = (
    "bigger bed",
    "bigger room",
    "larger bed",
    "larger room",
    "bigger than i booked",
    "bigger than booked",
    "bigger than we booked",
    "more space",
)

STEP_FREE_PHRASES = (
    "crutch",
    "single step",
    "any step",
    "can't manage",
    "cannot manage",
    "knee surgery",
    "broken leg",
    "broken ankle",
    "injured leg",
    "cane",
    "zimmer",
    "wheelchair",
    "step-free",
    "step free",
    "use stairs",
    "use the stairs",
    "avoid stairs",
    "no stairs",
    "climb stairs",
    "climb the stairs",
    "can't climb",
    "cannot climb",
    "can not climb",
    "mobility",
    "accessible",
    "walker",
    "ground floor",
)
QUIET_PHRASES = (
    "quiet",
    "light sleeper",
    "away from lift",
    "away from the lift",
    "away from elevator",
    "noise",
    "sleep",
)

# Stems are regular expressions. Each one must start a word.
SAFETY_STEMS = (
    "fire",
    "smoke(?!-free)",
    "gas",
    "burn",
    "injur",
    "hurt",
    "bleed",
    "blood",
    "faint",
    "unconscious",
    "collaps",
    "chest pain",
    "can.t breathe",
    "cannot breathe",
    "can not breathe",
    "electric shock",
    "shock",
    "spark",
    "trapped",
    "emergency",
    "ambulance",
    "unsafe",
    "danger",
    "threat",
    "attack",
    "assault",
    "unwell",
    "feel sick",
    "help me",
)
REFUND_STEMS = (
    "refund",
    "money back",
    "give me my money",
    "reimburs",
    "compensat",
    "pay me back",
    "charge.?back",
)
ROOM_PROBLEM_STEMS = (
    "broke",
    "not work",
    "doesn.t work",
    "does not work",
    "won.t work",
    "leak",
    "faulty",
    "damag",
    "hot water",
    "heating",
    "no power",
    "electricity",
    "air ?con",
    "a/c",
    "blocked",
    "stuck",
    "flood",
    "mou?ld",
    "bulb",
    "tv",
    "wi-?fi",
    "shower",
    "toilet",
    "tap",
    "sink",
    "fridge",
)
NOISE_STEMS = (
    "nois",
    "loud",
    "music",
    "part(?:y|ies)",
    "shout",
    "bang",
    "disturb",
    "neighbo",
    "stereo",
)
LATE_STEMS = (
    "arriving late",
    "arrive late",
    "late arriv",
    "running late",
    "late check.?in",
    "delayed",
    "after midnight",
    "arrive after",
    "arriv\\w* (?:after|at|around) \\d",
)
EARLY_STEMS = (
    "early check",
    "check.?in early",
    "arrive early",
    "arriving early",
    "before check.?in",
    "before 14",
    "before 2 ?pm",
    "as early as",
)
LOST_STEMS = (
    "lost",
    "left behind",
    "forgot",
    "left my",
    "left our",
    "missing",
)
QUESTION_STEMS = (
    "what",
    "where",
    "how",
    "can i",
    "can we",
    "can you",
    "could",
    "is there",
    "are there",
    "do you",
    "does",
    "when",
    "would",
    "may i",
    "is it",
    "is the",
    "are the",
)
TOPIC_STEMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("safety", SAFETY_STEMS),
    ("refund", REFUND_STEMS),
    ("room_problem", ROOM_PROBLEM_STEMS),
    ("noise", NOISE_STEMS),
    ("late_arrival", LATE_STEMS),
    ("early_checkin", EARLY_STEMS),
    ("lost_property", LOST_STEMS),
)
REPLIES = {
    "safety": (
        "Please move to a safe place now. If anyone is hurt or in danger, "
        "call the emergency services first. The duty manager has been "
        "alerted."
    ),
    "refund": (
        "We cannot agree refunds ourselves. Your request has been passed "
        "to the duty manager, who will reply to you."
    ),
    "room_problem": (
        "Sorry about the problem in your room. A repair visit has been "
        "arranged and we will update you."
    ),
    "noise": "Sorry for the disturbance. We are looking into the noise now.",
    "late_arrival": (
        "Thank you for letting us know. We have noted your expected arrival time."
    ),
    "early_checkin": (
        "Early check-in depends on room availability. We will do our best "
        "to have a room ready for you."
    ),
    "lost_property": (
        "Sorry to hear that. We have passed your lost property request to our team."
    ),
    "question": (
        "Thank you for your message. Our front desk team will follow up "
        "with an answer shortly."
    ),
}
VACATE_PHRASES = (
    "vacat",
    "relocat",
    "evacuat",
    "must move",
    "need to move",
    "needs to move",
    "must be moved",
    "be moved",
    "move guest",
    "guests must",
    "must leave",
    "another room",
    "be empty",
    "empty",
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def normalise(value: Any) -> str:
    """Return a lower-case, trimmed string for text comparisons."""
    return str(value or "").strip().lower()


def text_id(value: Any) -> str:
    """Return an identifier as a string, or an empty string."""
    return "" if value is None else str(value).strip()


def to_int(value: Any, fallback: int | None = None) -> int | None:
    """Convert a value to int, returning fallback when that fails."""
    if isinstance(value, bool):
        return fallback
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def to_bool(value: Any) -> bool:
    """Read a flag that may arrive as a bool or as text."""
    if isinstance(value, bool):
        return value
    return normalise(value) in ("true", "yes", "y", "1")


def matches_stem(text: str, stems: tuple[str, ...]) -> bool:
    """Return True when any stem starts a word in the text."""
    pattern = "|".join(r"\b(?:" + stem + ")" for stem in stems)
    return re.search(pattern, text) is not None


def contains_any(text: str, phrases: tuple[str, ...]) -> bool:
    """Return True when any plain phrase appears in the text."""
    return any(phrase in text for phrase in phrases)


def parse_minutes(value: Any) -> int | None:
    """Convert a hotel time into minutes after midnight.

    Accepts "HH:MM", ISO timestamps that contain a clock time, and numbers
    that already count minutes after midnight.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) % DAY_MINUTES
    match = TIME_PATTERN.search(str(value))
    if match is None:
        return None
    hours, minutes = int(match.group(1)), int(match.group(2))
    if hours > 23 or minutes > 59:
        return None
    return hours * 60 + minutes


def format_minutes(minutes: int | None) -> str:
    """Format minutes after midnight as HH:MM."""
    if minutes is None:
        return "unknown"
    minutes %= DAY_MINUTES
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def parse_room(value: Any) -> int | None:
    """Return the room number when it exists in the hotel, else None."""
    number = to_int(value)
    return number if number in ROOMS else None


def room_kind(room: int) -> str:
    """Return the room type from the last digit of the room number."""
    suffix = room % 10
    if suffix in (1, 2):
        return KIND_SINGLE
    if suffix in (3, 4):
        return KIND_DOUBLE
    return KIND_FAMILY


def room_floor(room: int) -> int:
    """Return the floor of a room."""
    return room // 100


def occupied(item: dict[str, Any]) -> bool:
    """Return True when a room shows a guest inside."""
    return bool(item.get("occupied_by"))


def unwrap_booking(data: dict[str, Any]) -> dict[str, Any]:
    """Return flat booking fields, whether or not they sit under "booking"."""
    inner = data.get("booking")
    if isinstance(inner, dict):
        return {**data, **inner}
    return data


def find_records(data: Any, id_key: str, depth: int = 3) -> list[dict[str, Any]]:
    """Find the list of records that carry id_key, wherever it is nested."""
    if isinstance(data, list):
        records = [item for item in data if isinstance(item, dict)]
        return records if any(id_key in item for item in records) else []
    if isinstance(data, dict) and depth > 0:
        for value in data.values():
            found = find_records(value, id_key, depth - 1)
            if found:
                return found
        nested = [value for value in data.values() if isinstance(value, dict)]
        if nested and all(id_key in value for value in nested):
            return nested
    return []


def extract_list(response: Any, key: str) -> list[dict[str, Any]]:
    """Return the list of dict items from an API answer."""
    value = response
    if isinstance(response, dict):
        value = response.get(key, response.get("data"))
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def is_finished(status: dict[str, Any]) -> bool:
    """Return True when the status says the hotel day is over."""
    if status.get("finished") is True:
        return True
    return normalise(status.get("status")) in FINISHED_STATUSES


def next_cursor(response: Any, events: list[dict[str, Any]], current: Any) -> Any:
    """Return the cursor for the next events page."""
    if isinstance(response, dict):
        for key in CURSOR_KEYS:
            value = response.get(key)
            if value not in (None, "", current):
                return value
    if events and events[-1].get("event_id") is not None:
        return events[-1]["event_id"]
    return current


# ---------------------------------------------------------------------------
# Booking rules
# ---------------------------------------------------------------------------


def stronger_kind(first: str, second: str) -> str:
    """Return the larger of two room kinds."""
    return first if KIND_RANK[first] >= KIND_RANK[second] else second


def party_size(comment: str) -> int:
    """Return the party size written in a comment, or 0."""
    match = PARTY_PATTERN.search(comment)
    if match is None:
        return 0
    token = match.group(1)
    return WORD_COUNTS.get(token) or to_int(token, 0) or 0


def base_kind(booking: dict[str, Any]) -> str:
    """Return the room kind the booking type and party need.

    Unknown room types default to double, so a guest is never sent to a
    single room by mistake.
    """
    room_type = normalise(booking.get("room_type"))
    if "family" in room_type:
        needed = KIND_FAMILY
    elif "single" in room_type:
        needed = KIND_SINGLE
    else:
        needed = KIND_DOUBLE

    children = to_int(booking.get("children"), 0) or 0
    party = party_size(normalise(booking.get("comment")))
    if children >= 1:
        needed = stronger_kind(needed, KIND_DOUBLE)
    if party >= 3:
        needed = stronger_kind(needed, KIND_FAMILY)
    elif party == 2:
        needed = stronger_kind(needed, KIND_DOUBLE)
    return needed


def required_kind(booking: dict[str, Any]) -> str:
    """Return the smallest room kind acceptable for a booking.

    A guest may get a bigger room than booked, never a smaller one. Requests
    learned from comments or messages can raise the minimum via min_kind.
    """
    needed = base_kind(booking)
    learned = booking.get("min_kind")
    if learned in KIND_RANK:
        needed = stronger_kind(needed, learned)
    return needed


def bump_kind(kind: str) -> str:
    """Return the next room kind up, capped at family."""
    if kind == KIND_SINGLE:
        return KIND_DOUBLE
    return KIND_FAMILY


def max_floor_from(lowered: str) -> int | None:
    """Return the highest floor a guest accepts, if they said so."""
    match = FLOOR_LIMIT_PATTERN.search(lowered)
    if match is not None:
        word = match.group(1)
        return FLOOR_WORDS.get(word) or to_int(word)
    if contains_any(lowered, HEIGHTS_PHRASES):
        return 2
    if contains_any(lowered, LOW_FLOOR_PHRASES):
        return 2
    return None


def min_floor_from(lowered: str) -> int | None:
    """Return the lowest floor a guest accepts, if they said so."""
    match = MIN_FLOOR_PATTERN.search(lowered)
    if match is not None:
        word = match.group(1) or match.group(2)
        return FLOOR_WORDS.get(word) or to_int(word)
    if "top floor" in lowered:
        return FLOORS
    if contains_any(lowered, HIGH_FLOOR_PHRASES):
        return 3
    return None


def learn_constraints(booking: dict[str, Any], text: str) -> bool:
    """Store room needs found in a comment or message. Return True if new."""
    lowered = normalise(text)
    changed = False

    floor = max_floor_from(lowered)
    if floor is not None and booking.get("max_floor") != floor:
        booking["max_floor"] = floor
        changed = True

    low_floor = min_floor_from(lowered)
    if low_floor is not None and booking.get("min_floor") != low_floor:
        booking["min_floor"] = low_floor
        changed = True

    if contains_any(lowered, STEP_FREE_PHRASES) and not to_bool(
        booking.get("step_free")
    ):
        booking["step_free"] = True
        changed = True

    wanted = None
    if contains_any(lowered, EXTRA_GUEST_PHRASES):
        wanted = KIND_DOUBLE
    if contains_any(lowered, BIGGER_PHRASES):
        wanted = bump_kind(base_kind(booking))
    if wanted is not None:
        current = booking.get("min_kind")
        better = wanted if current not in KIND_RANK else stronger_kind(current, wanted)
        if better != current:
            booking["min_kind"] = better
            changed = True
    return changed


def wants_step_free(booking: dict[str, Any]) -> bool:
    """Return True when the guest must be on floor 1."""
    if to_bool(booking.get("step_free")):
        return True
    return contains_any(normalise(booking.get("comment")), STEP_FREE_PHRASES)


def wants_quiet(booking: dict[str, Any]) -> bool:
    """Return True when the guest asked for a quiet room."""
    return contains_any(normalise(booking.get("comment")), QUIET_PHRASES)


def room_suits(room: int, booking: dict[str, Any]) -> bool:
    """Return True when a room meets the booking's rules, ignoring state."""
    if KIND_RANK[room_kind(room)] < KIND_RANK[required_kind(booking)]:
        return False
    if wants_step_free(booking) and room_floor(room) != 1:
        return False
    max_floor = to_int(booking.get("max_floor"))
    if max_floor is not None and room_floor(room) > max_floor:
        return False
    min_floor = to_int(booking.get("min_floor"))
    if min_floor is not None and room_floor(room) < min_floor:
        return False
    return True


# ---------------------------------------------------------------------------
# Guest messages
# ---------------------------------------------------------------------------


def is_question(lowered: str) -> bool:
    """Return True when the text asks something.

    A question mark counts. So does a sentence that starts with a question
    word, which stops "not what we paid for" from counting as a question.
    """
    if "?" in lowered:
        return True
    pattern = "|".join(QUESTION_STEMS)
    return any(
        re.match(r"\s*(?:" + pattern + r")\b", sentence)
        for sentence in re.split(r"[.!;]", lowered)
    )


def classify_message(text: str) -> tuple[list[str], bool, str]:
    """Return topics, the escalate flag and the reply for a guest message."""
    lowered = normalise(text)
    topics = [topic for topic, stems in TOPIC_STEMS if matches_stem(lowered, stems)]
    if is_question(lowered):
        topics.append("question")
    if not topics:
        topics.append("question")

    escalate = "safety" in topics or "refund" in topics
    reply = " ".join(REPLIES[topic] for topic in topics)
    return topics, escalate, reply


# ---------------------------------------------------------------------------
# Notices
# ---------------------------------------------------------------------------


FLOOR_NOTICE_PATTERN = re.compile(r"\bfloors?\s+(\d)\b")
ABOVE_THAT_PATTERN = re.compile(
    r"\b(?:above|over|beyond|higher than)\s+(?:that|this|the)\s+floor\b"
    r"|\b(?:above|over|beyond|higher than)\s+(?:the\s+)?"
    r"(ground|first|second|third|fourth)\s+floor\b"
    r"|\b(?:above|over|beyond|higher than)\s+floor\s+(\d)\b"
)


def rooms_from_floors(lowered: str) -> list[int]:
    """Return every room on floors a notice closes, when it names no room."""
    mentioned = [int(n) for n in FLOOR_NOTICE_PATTERN.findall(lowered)]
    mentioned = [n for n in mentioned if 1 <= n <= FLOORS]
    if not mentioned:
        return []
    above = ABOVE_THAT_PATTERN.search(lowered)
    if above is not None:
        word = above.group(1) or above.group(2)
        limit = FLOOR_WORDS.get(word) if word else None
        if limit is None:
            limit = to_int(word) if word else mentioned[0]
        blocked = [f for f in range(1, FLOORS + 1) if f > (limit or 0)]
    else:
        blocked = sorted(set(mentioned))
    return sorted(
        floor * 100 + index
        for floor in blocked
        for index in range(1, ROOMS_PER_FLOOR + 1)
    )


def parse_notice(text: str, now: int) -> dict[str, Any] | None:
    """Turn a notice into a plan: rooms, deadline, hold window and action.

    Returns None when the notice names no hotel room.
    """
    rooms = sorted(
        {
            int(token)
            for token in ROOM_PATTERN.findall(text)
            if parse_room(token) is not None
        }
    )
    lowered_text = normalise(text)
    if not rooms:
        rooms = rooms_from_floors(lowered_text)
    if not rooms:
        return None

    times = [
        minutes
        for minutes in (parse_minutes(token) for token in CLOCK_PATTERN.findall(text))
        if minutes is not None
    ]
    deadline = times[0] if times else now
    end = times[1] if len(times) > 1 else None

    lowered = lowered_text
    duration = DURATION_PATTERN.search(lowered)
    if duration is not None:
        amount = int(duration.group(1))
        unit = duration.group(2)
        minutes = amount * 60 if unit.startswith("h") else amount
        hold_until = deadline + minutes
    elif end is not None:
        hold_until = end
    elif FLOOR_NOTICE_PATTERN.search(lowered) and not ROOM_PATTERN.search(text):
        hold_until = DAY_MINUTES
    else:
        hold_until = deadline + DEFAULT_HOLD_MINUTES

    return {
        "rooms": rooms,
        "deadline": deadline,
        "hold_until": hold_until,
        "vacate": contains_any(lowered, VACATE_PHRASES),
        "text": text[:300],
    }


# Ways the report might take a page number. The first one that returns new
# records wins and is remembered.
PAGE_QUERIES: tuple[Callable[[int, int], dict[str, int]], ...] = (
    lambda page, size: {"page": page},
    lambda page, size: {"p": page},
    lambda page, size: {"page_number": page},
    lambda page, size: {"pageNumber": page},
    lambda page, size: {"pg": page},
    lambda page, size: {"offset": (page - 1) * size},
    lambda page, size: {"skip": (page - 1) * size},
    lambda page, size: {"start": (page - 1) * size},
)


# ---------------------------------------------------------------------------
# API client
# ---------------------------------------------------------------------------


def backoff_seconds(attempt: int) -> float:
    """Return an exponential wait with a little jitter."""
    return min(0.4 * 2 ** (attempt - 1), 3) + random.uniform(0, 0.2)


def retry_after_seconds(response: requests.Response) -> float | None:
    """Return the Retry-After header as seconds, if present."""
    value = response.headers.get("Retry-After")
    try:
        return float(value) if value else None
    except ValueError:
        return None


class HotelAPI:
    """Rate-limited client for the hotel API."""

    def __init__(self, base_url: str, key: str) -> None:
        self._base_url = base_url.rstrip("/")
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {key}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
        )
        self._min_gap = 1.0 / MAX_REQUESTS_PER_SECOND
        self._last_call = float("-inf")
        self.hotel_minutes: int | None = None
        self.last_status = 0
        self.last_error = ""
        self.day_over = False

    def _throttle(self) -> None:
        """Wait until the next request is allowed."""
        elapsed = time.monotonic() - self._last_call
        if elapsed < self._min_gap:
            time.sleep(self._min_gap - elapsed)
        self._last_call = time.monotonic()

    def _call(
        self,
        method: str,
        endpoint: str,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """Send a request. Return the parsed JSON, or None on failure.

        Reads are retried on errors. Writes are retried only on rate
        limits, because a failed write may still have happened.
        """
        url = self._base_url + endpoint
        for attempt in range(1, MAX_ATTEMPTS + 1):
            self._throttle()
            try:
                response = self._session.request(
                    method,
                    url,
                    params=params,
                    json=body,
                    timeout=REQUEST_TIMEOUT_SECONDS,
                )
            except requests.RequestException as error:
                logging.warning("%s %s connection problem: %s", method, endpoint, error)
                if method != "GET":
                    return None
                time.sleep(backoff_seconds(attempt))
                continue

            if response.status_code == 429:
                delay = retry_after_seconds(response) or backoff_seconds(attempt)
                logging.warning("%s rate limited. Waiting %.1f s.", endpoint, delay)
                time.sleep(delay)
                continue

            if response.status_code >= 500 and method == "GET":
                logging.warning(
                    "%s returned %s. Retrying.", endpoint, response.status_code
                )
                time.sleep(backoff_seconds(attempt))
                continue

            if response.status_code == 410:
                self.day_over = True
            self.last_status = response.status_code
            self.last_error = response.text[:300]
            if not response.ok:
                logging.error(
                    "%s %s failed: %s %s",
                    method,
                    endpoint,
                    response.status_code,
                    response.text[:300],
                )
                return None

            return self._parse(response, endpoint)

        logging.error("%s gave up after %d attempts.", endpoint, MAX_ATTEMPTS)
        return None

    def _parse(self, response: requests.Response, endpoint: str) -> Any:
        """Parse a successful answer and keep the hotel clock current."""
        if not response.content:
            return {}
        try:
            data = response.json()
        except ValueError:
            logging.error("Invalid JSON from %s.", endpoint)
            return None
        if isinstance(data, dict):
            minutes = parse_minutes(data.get("hotel_time"))
            if minutes is not None:
                self.hotel_minutes = minutes
        return data

    def get_status(self) -> Any:
        """Return the hotel status."""
        return self._call("GET", "/status")

    def get_rooms(self) -> Any:
        """Return every room with its current state."""
        return self._call("GET", "/rooms")

    def get_bookings(self, params: dict[str, Any] | None = None) -> Any:
        """Return one page of the booking report."""
        return self._call("GET", "/bookings", params=params)

    def get_events(self, after: Any) -> Any:
        """Return up to 50 events after the given cursor."""
        return self._call("GET", "/events", params={"after": after})

    def assign(self, booking_id: str, room: int) -> Any:
        """Give a booking a room. Moves the guest if already staying."""
        return self._call("POST", "/assign", {"booking_id": booking_id, "room": room})

    def clean(self, room: int) -> Any:
        """Send a cleaner to a room."""
        return self._call("POST", "/clean", {"room": room})

    def repair(self, room: int) -> Any:
        """Send the repair person to a room."""
        return self._call("POST", "/repair", {"room": room})

    def reply(
        self, message_id: str, text: str, topics: list[str], escalate: bool
    ) -> Any:
        """Reply to a guest message. Each message gets one reply."""
        return self._call(
            "POST",
            "/reply",
            {
                "message_id": message_id,
                "text": text,
                "topics": topics,
                "escalate": escalate,
            },
        )


# ---------------------------------------------------------------------------
# Persistent state
# ---------------------------------------------------------------------------


@dataclass
class BotState:
    """Everything the manager must remember between cycles."""

    event_cursor: Any = 0
    seen_events: list[str] = field(default_factory=list)
    bookings: dict[str, dict[str, Any]] = field(default_factory=dict)
    booking_room: dict[str, int] = field(default_factory=dict)
    room_booking: dict[str, str] = field(default_factory=dict)
    arrived: list[str] = field(default_factory=list)
    pending_arrivals: dict[str, int] = field(default_factory=dict)
    dirty_since: dict[str, int] = field(default_factory=dict)
    cleaning: dict[str, int] = field(default_factory=dict)
    repair_queue: list[dict[str, int]] = field(default_factory=list)
    repair_busy_until: int = 0
    move_from: dict[str, int] = field(default_factory=dict)
    repairing: dict[str, int] = field(default_factory=dict)
    holds: dict[str, int] = field(default_factory=dict)
    notice_plans: list[dict[str, Any]] = field(default_factory=list)
    messages: dict[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> BotState:
        """Load saved state. Return an empty state when nothing usable exists."""
        if not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            logging.warning("Could not read %s (%s). Starting empty.", path, error)
            return cls()
        known = {item.name for item in fields(cls)}
        return cls(**{key: value for key, value in data.items() if key in known})

    def save(self, path: Path) -> None:
        """Write state atomically so a crash never leaves a broken file."""
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        os.replace(temporary, path)


# ---------------------------------------------------------------------------
# Hotel manager
# ---------------------------------------------------------------------------


class HotelManager:
    """Runs one hotel day from events and room state."""

    def __init__(self, api: HotelAPI, state: BotState, path: Path) -> None:
        self.api = api
        self.state = state
        self.path = path
        self.rooms: dict[int, dict[str, Any]] = {}
        self.bookings_stale = True
        self.bookings_fresh = False
        self.report_warned = False
        self.seen_kinds: set[str] = set()
        self.report_logged = False
        self.report_time: str | None = None
        self.page_query: Callable[[int, int], dict[str, int]] | None = None
        self.cycles = 0
        self.last_booking_refresh = float("-inf")
        self.handlers: dict[str, Callable[[dict[str, Any]], None]] = {
            "booking.created": self.on_booking_created,
            "booking.changed": self.on_booking_changed,
            "booking.cancelled": self.on_booking_cancelled,
            "guest.arrived": self.on_guest_arrived,
            "guest.checked_out": self.on_guest_checked_out,
            "message.received": self.on_message_received,
            "cleaning.finished": self.on_cleaning_finished,
            "repair.finished": self.on_repair_finished,
            "notice": self.on_notice,
        }

    @property
    def now(self) -> int:
        """Current hotel time in minutes after midnight."""
        minutes = self.api.hotel_minutes
        return minutes if minutes is not None else 0

    def save(self) -> None:
        """Persist the state to disk."""
        self.state.save(self.path)

    # -- room and booking knowledge ---------------------------------------

    def refresh_rooms(self) -> bool:
        """Load every room. Return False when the API did not answer."""
        response = self.api.get_rooms()
        if response is None:
            return False
        rooms: dict[int, dict[str, Any]] = {}
        for item in extract_list(response, "rooms"):
            number = parse_room(item.get("room"))
            if number is not None:
                rooms[number] = item
        self.rooms = rooms
        return True

    def merge_report(self, response: Any) -> int:
        """Merge one report page into the booking cache. Return its size."""
        records = find_records(response, "booking_id")
        if not self.report_logged:
            self.report_logged = True
            logging.info("Booking report page 1 has %d records.", len(records))
        for item in records:
            booking_id = text_id(item.get("booking_id"))
            if booking_id:
                booking = self.state.bookings.setdefault(booking_id, {})
                booking.update(item)
                learn_constraints(booking, str(item.get("comment") or ""))
        return len(records)

    def fetch_report_page(self, page: int, first_ids: set[str], size: int) -> Any:
        """Fetch one later report page, finding the page parameter if needed.

        Return None when the API failed, or {} when no parameter worked.
        """
        if self.page_query is not None:
            candidates = [self.page_query]
        else:
            candidates = list(PAGE_QUERIES)
        for build in candidates:
            query = build(page, size)
            response = self.api.get_bookings(query)
            if response is None:
                if 400 <= self.api.last_status < 500:
                    continue
                return None
            records = find_records(response, "booking_id")
            ids = {text_id(item.get("booking_id")) for item in records}
            reported = response.get("page") if isinstance(response, dict) else None
            if reported == page or ids - first_ids:
                if self.page_query is None:
                    logging.info("Report page parameter found: %s", query)
                self.page_query = build
                return response
        logging.warning("No parameter returned report page %d.", page)
        return {}

    def refresh_bookings(self) -> bool:
        """Read the paged booking report into the cache.

        The report changes once per hotel hour. Pages after the first are
        read only when its report time has moved on.
        """
        first = self.api.get_bookings()
        if first is None:
            return False
        self.merge_report(first)
        report_time = first.get("report_time") if isinstance(first, dict) else None
        pages = to_int(first.get("pages"), 1) if isinstance(first, dict) else 1
        if report_time is None or report_time != self.report_time:
            records = find_records(first, "booking_id")
            first_ids = {text_id(item.get("booking_id")) for item in records}
            for page in range(2, (pages or 1) + 1):
                response = self.fetch_report_page(page, first_ids, len(records) or 1)
                if response is None:
                    return False
                if not self.merge_report(response):
                    logging.warning("Report page %d had no records.", page)
        self.report_time = report_time
        self.bookings_stale = False
        self.bookings_fresh = True
        self.last_booking_refresh = time.monotonic()
        return True

    def is_free(self, number: int) -> bool:
        """Return True when a room can take a new guest right now."""
        item = self.rooms.get(number)
        if item is None:
            return False
        if occupied(item) or item.get("clean") is not True:
            return False
        if item.get("cleaner_inside"):
            return False
        if str(number) in self.state.room_booking:
            return False
        return self.state.holds.get(str(number), -1) <= self.now

    def choose_room(
        self, booking: dict[str, Any], exclude: frozenset[int] = frozenset()
    ) -> int | None:
        """Pick the best free room for a booking.

        Smallest fitting room wins, which keeps family rooms free. Quiet
        guests get the highest floor.
        """
        needed = KIND_RANK[required_kind(booking)]
        quiet = wants_quiet(booking)
        step_free = wants_step_free(booking)
        options = []
        for number in self.rooms:
            if number in exclude or not room_suits(number, booking):
                continue
            if not self.is_free(number):
                continue
            excess = KIND_RANK[room_kind(number)] - needed
            quiet_rank = -room_floor(number) if quiet else 0
            keep_floor_one = 1 if room_floor(number) == 1 and not step_free else 0
            options.append((keep_floor_one, excess, quiet_rank, number))
        if not options:
            return None
        return min(options)[3]

    def reserve(self, booking_id: str, room: int) -> None:
        """Record that a room now belongs to a booking."""
        self.state.room_booking[str(room)] = booking_id
        self.state.booking_room[booking_id] = room

    def release_room(self, booking_id: str) -> None:
        """Forget the room reserved for a booking."""
        room = self.state.booking_room.pop(booking_id, None)
        if room is not None and self.state.room_booking.get(str(room)) == booking_id:
            self.state.room_booking.pop(str(room), None)

    def guest_room(self, booking_id: str) -> int | None:
        """Find the room a guest is in or was given."""
        if booking_id in self.state.booking_room:
            return self.state.booking_room[booking_id]
        booking = self.state.bookings.get(booking_id, {})
        room = parse_room(booking.get("room"))
        if room is not None:
            return room
        guest = normalise(booking.get("guest"))
        for number, item in self.rooms.items():
            occupant = normalise(item.get("occupied_by"))
            if occupant and occupant in (normalise(booking_id), guest):
                return number
        return None

    def room_holding(self, booking_id: str) -> int | None:
        """Return the room that already shows this guest inside, if any."""
        guest = normalise(self.state.bookings.get(booking_id, {}).get("guest"))
        for number, item in self.rooms.items():
            occupant = normalise(item.get("occupied_by"))
            if occupant and occupant in (normalise(booking_id), guest):
                return number
        return None

    def occupant_booking(self, room: int, item: dict[str, Any]) -> str | None:
        """Find which booking is inside an occupied room."""
        reserved = self.state.room_booking.get(str(room))
        if reserved:
            return reserved
        occupant = text_id(item.get("occupied_by"))
        if occupant in self.state.bookings:
            return occupant
        for booking_id, booking in self.state.bookings.items():
            if normalise(booking.get("guest")) == normalise(occupant):
                return booking_id
        return None

    # -- event handlers -----------------------------------------------------

    def on_booking_created(self, data: dict[str, Any]) -> None:
        """Store a new booking and its requests."""
        data = unwrap_booking(data)
        booking_id = text_id(data.get("booking_id"))
        if not booking_id:
            return
        booking = self.state.bookings.setdefault(booking_id, {})
        booking.update(data)
        learn_constraints(booking, str(data.get("comment") or ""))
        self.bookings_stale = True
        logging.info("Booking %s created.", booking_id)

    def on_booking_changed(self, data: dict[str, Any]) -> None:
        """Update a booking and move the guest if the room no longer fits."""
        data = unwrap_booking(data)
        booking_id = text_id(data.get("booking_id"))
        if not booking_id:
            return
        booking = self.state.bookings.setdefault(booking_id, {})
        booking.update(data)
        changes = data.get("changes")
        if isinstance(changes, dict):
            booking.update(changes)
        learn_constraints(booking, str(booking.get("comment") or ""))
        self.recheck_room(booking_id)

    def recheck_room(self, booking_id: str) -> None:
        """Release and re-queue a guest whose room breaks their rules."""
        room = self.state.booking_room.get(booking_id)
        booking = self.state.bookings.get(booking_id, {})
        if room is None or room_suits(room, booking):
            return
        logging.warning(
            "Booking %s no longer suits room %s. Reassigning.", booking_id, room
        )
        self.release_room(booking_id)
        self.state.move_from[booking_id] = room
        self.state.pending_arrivals.setdefault(booking_id, self.now)

    def on_booking_cancelled(self, data: dict[str, Any]) -> None:
        """Cancel a booking and free its room if the guest has not arrived."""
        booking_id = text_id(data.get("booking_id"))
        if not booking_id:
            return
        self.state.bookings.setdefault(booking_id, {})["status"] = "cancelled"
        self.state.pending_arrivals.pop(booking_id, None)
        if booking_id not in self.state.arrived:
            self.release_room(booking_id)
        logging.info("Booking %s cancelled.", booking_id)

    def on_guest_arrived(self, data: dict[str, Any]) -> None:
        """Queue an arriving guest for a room."""
        booking_id = text_id(data.get("booking_id"))
        if not booking_id:
            return
        if booking_id not in self.state.bookings:
            self.bookings_stale = True
        if booking_id not in self.state.arrived:
            self.state.arrived.append(booking_id)
        self.state.pending_arrivals.setdefault(booking_id, self.now)
        logging.info("Guest %s arrived at %s.", booking_id, format_minutes(self.now))

    def on_guest_checked_out(self, data: dict[str, Any]) -> None:
        """Free the room and mark it dirty."""
        booking_id = text_id(data.get("booking_id"))
        room = parse_room(data.get("room"))
        if room is None and booking_id:
            room = self.state.booking_room.get(booking_id)
        if room is not None:
            self.state.room_booking.pop(str(room), None)
            self.state.dirty_since.setdefault(str(room), self.now)
        if booking_id:
            self.release_room(booking_id)
            self.state.pending_arrivals.pop(booking_id, None)
            if booking_id in self.state.arrived:
                self.state.arrived.remove(booking_id)
            self.state.bookings.setdefault(booking_id, {})["status"] = "checked_out"
        logging.info("Room %s checked out.", room)

    def on_message_received(self, data: dict[str, Any]) -> None:
        """Queue a guest message. Apply any room request it contains."""
        message_id = text_id(data.get("message_id"))
        if not message_id or message_id in self.state.messages:
            return
        booking_id = text_id(data.get("booking_id"))
        text = str(data.get("text") or "")
        changed = False
        if booking_id:
            booking = self.state.bookings.setdefault(booking_id, {})
            changed = learn_constraints(booking, text)
            if booking_id not in self.state.bookings or not booking.get("room_type"):
                self.bookings_stale = True
            self.recheck_room(booking_id)
        self.state.messages[message_id] = {
            "booking_id": booking_id,
            "text": text,
            "attempts": 0,
            "repair_queued": False,
            "deferrals": 0,
            "constraints_changed": changed,
        }

    def on_cleaning_finished(self, data: dict[str, Any]) -> None:
        """Mark a room cleaned in our records."""
        room = parse_room(data.get("room"))
        if room is None:
            return
        self.state.cleaning.pop(str(room), None)
        self.state.dirty_since.pop(str(room), None)

    def on_repair_finished(self, data: dict[str, Any]) -> None:
        """Free the repair person."""
        room = parse_room(data.get("room"))
        if room is not None:
            self.state.repairing.pop(str(room), None)

    def on_notice(self, data: dict[str, Any]) -> None:
        """Store a notice as a plan to carry out."""
        text = str(data.get("text") or "")
        logging.warning("NOTICE: %s", text)
        plan = parse_notice(text, self.now)
        if plan is None:
            logging.error("Notice names no room. Manual review needed: %s", text)
            return
        self.state.notice_plans.append(plan)
        logging.warning(
            "Notice plan: rooms %s, deadline %s, hold until %s, move guests: %s.",
            plan["rooms"],
            format_minutes(plan["deadline"]),
            format_minutes(plan["hold_until"]),
            plan["vacate"],
        )

    # -- event intake -------------------------------------------------------

    def process_event(self, event: dict[str, Any]) -> None:
        """Dispatch one event once."""
        event_id = event.get("event_id")
        if event_id is None:
            return
        key = str(event_id)
        if key in self.state.seen_events:
            return
        self.state.seen_events.append(key)
        del self.state.seen_events[:-SEEN_EVENT_LIMIT]

        data = event.get("data")
        if not isinstance(data, dict):
            data = {}
        kind = str(event.get("type", ""))
        if kind not in self.seen_kinds:
            self.seen_kinds.add(kind)
            logging.info("First %s event: %s", kind, str(event)[:400])
        handler = self.handlers.get(kind)
        if handler is None:
            logging.info("No handler for event %s.", kind)
            return
        handler(data)

    def read_events(self) -> None:
        """Read new events until the feed is empty or the page cap is hit."""
        for _ in range(MAX_EVENT_PAGES_PER_CYCLE):
            cursor = self.state.event_cursor
            response = self.api.get_events(cursor)
            if response is None:
                return
            events = extract_list(response, "events")
            if not events:
                return
            for event in events:
                self.process_event(event)
            new_cursor = next_cursor(response, events, cursor)
            if new_cursor == cursor:
                return
            self.state.event_cursor = new_cursor
            self.save()
            if len(events) < EVENT_PAGE_LIMIT:
                return

    # -- guest messages -----------------------------------------------------

    def queue_repair(self, room: int) -> None:
        """Add a repair job once per room."""
        if str(room) in self.state.repairing:
            return
        if any(job["room"] == room for job in self.state.repair_queue):
            return
        self.state.repair_queue.append({"room": room, "reported": self.now})
        logging.info("Repair queued for room %s.", room)

    def process_messages(self) -> None:
        """Reply to queued messages and queue repairs they report."""
        for message_id, item in list(self.state.messages.items()):
            if item["attempts"] >= MAX_MESSAGE_ATTEMPTS:
                logging.error("Giving up on message %s.", message_id)
                self.state.messages.pop(message_id, None)
                continue

            topics, escalate, reply = classify_message(item["text"])
            if item.get("constraints_changed"):
                reply += (
                    " We are checking a room that suits your "
                    "request and will move you if one is free."
                )
            if "room_problem" in topics and not item["repair_queued"]:
                room = self.guest_room(item["booking_id"])
                if room is not None:
                    self.queue_repair(room)
                    item["repair_queued"] = True
                elif item["deferrals"] < MAX_MESSAGE_DEFERRALS:
                    # Wait a cycle so the guest's room is known first.
                    item["deferrals"] += 1
                    self.bookings_stale = True
                    continue
                else:
                    logging.warning("No room for message %s. No repair.", message_id)

            item["attempts"] += 1
            self.api.last_status = 0
            sent = self.api.reply(message_id, reply, topics, escalate)
            already_sent = self.api.last_status == 409
            if sent is not None or already_sent:
                self.state.messages.pop(message_id, None)
                logging.info(
                    "Replied to %s. Topics=%s Escalate=%s.",
                    message_id,
                    topics,
                    escalate,
                )

    # -- notices ------------------------------------------------------------

    def process_notices(self) -> None:
        """Hold notice rooms and move guests out when the notice requires it."""
        plans = self.state.notice_plans
        plans[:] = [plan for plan in plans if self.now <= plan["hold_until"]]
        for plan in plans:
            for room in plan["rooms"]:
                key = str(room)
                self.state.holds[key] = max(
                    self.state.holds.get(key, 0), plan["hold_until"]
                )
        for plan in plans:
            if plan["vacate"]:
                for room in plan["rooms"]:
                    self.clear_room_for_notice(room)
        self.state.holds = {
            key: until for key, until in self.state.holds.items() if until > self.now
        }

    def clear_room_for_notice(self, room: int) -> None:
        """Move the guest out of a notice room, if one is inside."""
        item = self.rooms.get(room)
        if item is None or not occupied(item):
            return
        booking_id = self.occupant_booking(room, item)
        if booking_id is None:
            logging.error("Cannot identify guest in room %s.", room)
            return
        if self.state.booking_room.get(booking_id, room) != room:
            return  # already moved; the room view is just behind
        booking = self.state.bookings.get(booking_id, {})
        if "room_type" not in booking and not self.bookings_fresh:
            self.bookings_stale = True
            return
        target = self.choose_room(booking, exclude=frozenset({room}))
        if target is None:
            logging.error("No room to move %s out of room %s.", booking_id, room)
            return
        if self.api.assign(booking_id, target) is None:
            return
        if self.state.room_booking.get(str(room)) == booking_id:
            self.state.room_booking.pop(str(room), None)
        self.reserve(booking_id, target)
        logging.warning(
            "Moved %s from room %s to room %s for notice.", booking_id, room, target
        )

    # -- arrivals, cleaning and repairs -------------------------------------

    def assign_arrivals(self) -> None:
        """Give each waiting guest a room, oldest arrival first."""
        state = self.state
        missing = any(
            "room_type" not in state.bookings.get(booking_id, {})
            for booking_id in state.pending_arrivals
        )
        waited_report = time.monotonic() - self.last_booking_refresh
        if (
            missing
            and not self.bookings_fresh
            and waited_report > BOOKING_RETRY_SECONDS
        ):
            self.refresh_bookings()
        waiting = sorted(state.pending_arrivals.items(), key=lambda pair: pair[1])
        for booking_id, since in waiting:
            if booking_id in state.booking_room:
                state.pending_arrivals.pop(booking_id, None)
                continue

            placed = self.room_holding(booking_id)
            if placed is not None and placed != state.move_from.get(booking_id):
                self.reserve(booking_id, placed)
                state.pending_arrivals.pop(booking_id, None)
                logging.info("Guest %s already in room %s.", booking_id, placed)
                continue

            booking = state.bookings.get(booking_id) or {}
            waited = self.now - since
            if "room_type" not in booking:
                # The report lags behind events. Ask for it again and wait.
                self.bookings_stale = True
                if waited < UNKNOWN_TYPE_WAIT_MINUTES:
                    continue
                logging.warning(
                    "Booking %s has no room type after %d min.", booking_id, waited
                )
            if normalise(booking.get("status")) in CANCELLED_STATUSES:
                state.pending_arrivals.pop(booking_id, None)
                continue

            room = self.choose_room(booking)
            waited = self.now - since
            if room is None:
                if waited >= WAIT_LIMIT_MINUTES - 10:
                    logging.warning(
                        "Guest %s has waited %d min with no room.", booking_id, waited
                    )
                continue
            if self.api.assign(booking_id, room) is None:
                continue
            self.reserve(booking_id, room)
            state.move_from.pop(booking_id, None)
            state.pending_arrivals.pop(booking_id, None)
            logging.info(
                "Assigned %s to room %s (booked %s, needs %s).",
                booking_id,
                room,
                booking.get("room_type"),
                required_kind(booking),
            )

    def start_cleaning(self) -> None:
        """Send free cleaners to the most urgent dirty rooms."""
        state = self.state
        for key in list(state.cleaning):
            room = self.rooms.get(int(key))
            done = (
                room is not None
                and room.get("clean") is True
                and not room.get("cleaner_inside")
            )
            expired = self.now - state.cleaning[key] > CLEANING_MINUTES + 15
            if done or expired:
                state.cleaning.pop(key, None)

        for key in list(state.dirty_since):
            room = self.rooms.get(int(key))
            if room is None or room.get("clean") is True:
                state.dirty_since.pop(key, None)

        inside = {
            str(number)
            for number, item in self.rooms.items()
            if item.get("cleaner_inside")
        }
        busy = set(state.cleaning) | inside
        free = CLEANERS - len(busy)
        if free <= 0:
            return

        notice_rooms = {room for plan in state.notice_plans for room in plan["rooms"]}
        needs = [
            KIND_RANK[required_kind(state.bookings.get(booking_id) or {})]
            for booking_id in state.pending_arrivals
        ]

        candidates = []
        for number, item in self.rooms.items():
            key = str(number)
            if item.get("clean") is True or occupied(item) or key in busy:
                continue
            since = state.dirty_since.setdefault(key, self.now)
            urgent = 0 if number in notice_rooms else 1
            wanted = (
                0 if any(KIND_RANK[room_kind(number)] >= need for need in needs) else 1
            )
            candidates.append((urgent, wanted, since, number))

        candidates.sort()
        for _urgent, _wanted, _since, number in candidates[:free]:
            if self.api.clean(number) is not None:
                state.cleaning[str(number)] = self.now
                logging.info("Cleaning room %s.", number)

    def start_repairs(self) -> None:
        """Send the single repair person to the next queued room."""
        state = self.state
        for key in list(state.repairing):
            started = state.repairing[key]
            if (
                self.now - started > REPAIR_MINUTES + 15
                and self.now >= state.repair_busy_until
            ):
                state.repairing.pop(key, None)
        if state.repairing or not state.repair_queue:
            return
        if self.now < state.repair_busy_until:
            return
        job = state.repair_queue[0]
        if self.api.repair(job["room"]) is None:
            if self.api.last_status == 409:
                busy = BUSY_UNTIL_PATTERN.search(self.api.last_error)
                if busy is not None:
                    state.repair_busy_until = parse_minutes(busy.group(1)) or 0
                    logging.warning(
                        "Repair person busy until %s.",
                        format_minutes(state.repair_busy_until),
                    )
            return
        state.repair_queue.pop(0)
        state.repairing[str(job["room"])] = self.now
        logging.info("Repair sent to room %s.", job["room"])

    # -- main loop ----------------------------------------------------------

    def run_cycle(self) -> bool:
        """Run one pass. Return False when the hotel day is over."""
        self.bookings_fresh = False
        self.cycles += 1
        if self.cycles % STATUS_EVERY_CYCLES == 1:
            status = self.api.get_status()
            if status is not None and is_finished(status):
                self.api.day_over = True
        if self.api.day_over:
            logging.info("Hotel day has finished.")
            return False

        self.read_events()
        if not self.refresh_rooms():
            logging.warning("Rooms unavailable. Skipping actions.")
            self.save()
            return True

        since_report = time.monotonic() - self.last_booking_refresh
        if (self.bookings_stale and since_report > BOOKING_RETRY_SECONDS) or (
            since_report > BOOKING_REFRESH_SECONDS
        ):
            self.refresh_bookings()

        self.assign_arrivals()
        self.process_messages()
        self.process_notices()
        self.start_cleaning()
        self.start_repairs()
        self.save()
        return True

    def run(self) -> None:
        """Run cycles until the hotel day ends."""
        logging.info(
            "Hotel day running. Hotel time %s.", format_minutes(self.api.hotel_minutes)
        )
        while True:
            try:
                keep_going = self.run_cycle()
            except Exception:  # keep the day running; the error is logged
                logging.exception("Cycle failed. Continuing.")
                keep_going = True
            if not keep_going:
                break
            time.sleep(LOOP_PAUSE_SECONDS)
        logging.info("Hotel state saved.")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Read command-line options."""
    parser = argparse.ArgumentParser(description="Run one hotel day.")
    parser.add_argument(
        "--resume",
        action="store_true",
        help="continue from the saved state of the same day",
    )
    parser.add_argument("--state-file", type=Path, default=STATE_FILE)
    parser.add_argument("--base-url", default=API_BASE)
    return parser.parse_args(argv)


def read_key() -> str:
    """Read the API key from the environment, or ask for it."""
    key = os.environ.get("HOTEL_API_KEY", "").strip()
    if key:
        return key
    return getpass.getpass("Enter your hotel API key: ").strip()


def configure_logging() -> None:
    """Log to the console and to a file."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(LOG_FILE, encoding="utf-8"),
        ],
    )


def main(argv: list[str] | None = None) -> int:
    """Start the hotel day. Return the process exit code."""
    args = parse_args(argv)
    configure_logging()

    key = read_key()
    if not key:
        logging.error("An API key is required.")
        return 1

    api = HotelAPI(args.base_url, key)
    if api.get_status() is None:
        logging.error("Could not connect. Check the URL and key.")
        return 1

    if args.resume:
        state = BotState.load(args.state_file)
    else:
        state = BotState()
        if args.state_file.exists():
            previous = args.state_file.with_name(
                args.state_file.stem + ".previous.json"
            )
            args.state_file.replace(previous)
            logging.info("Old state moved to %s.", previous)

    manager = HotelManager(api, state, args.state_file)
    try:
        manager.run()
    except KeyboardInterrupt:
        logging.warning("Stopped by user.")
    finally:
        manager.save()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())