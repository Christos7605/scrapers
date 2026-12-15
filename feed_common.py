"""Shared helpers for odds feeds and for the match records those feeds write."""

import gzip
import json
import re
from datetime import datetime, timedelta, timezone
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ATHENS = ZoneInfo("Europe/Athens")

# Volleyball, baseball, and rotating tennis events are not a stable JSON
# competition on Stoiximan, Novibet, or Elabet. Those stay on the page scrape.
WEB_ONLY_COMPETITIONS = {"FIVB", "MLB", "ATP_250", "ATP_500", "WTA_500"}

_DATE_RE = re.compile(r"(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?")
_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})")


def http_get_json(url: str, timeout: float = 30):
    request = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        },
    )
    with urlopen(request, timeout=timeout) as response:
        raw = response.read()
        if response.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    return json.loads(raw)


def format_price(value):
    """Decimal odds as a string with two places, the form the JSON files already use."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip().replace(",", ".")
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return text
    else:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
    if number <= 1:
        return None
    return f"{number:.2f}"


def is_live_text(text: str | None) -> bool:
    folded = (text or "").casefold()
    return "live" in folded or "ημίχρονο" in folded or "ημιχρονο" in folded


def is_quarter_line(line: float) -> bool:
    """0.25 / 0.75 lines are split stakes. The other books store .0 and .5 lines."""
    frac = abs(float(line)) % 1
    return abs(frac - 0.25) < 0.01 or abs(frac - 0.75) < 0.01


def pick_balanced(pairs: list):
    """pairs are (line, left_price, right_price, payload). Keep the evenest .0/.5 line."""
    if not pairs:
        return None
    straight = [pair for pair in pairs if not is_quarter_line(pair[0])]
    pool = straight or pairs
    return min(pool, key=lambda pair: abs(pair[1] - pair[2]))


def parse_kickoff(text: str | None) -> datetime | None:
    """Parse a bookmaker kickoff into an aware datetime.

    Date-only site text is read as Europe/Athens. A month/day that is already
    in the past is treated as next year, because the scrapers list upcoming fixtures.
    """
    if not text or is_live_text(text):
        return None
    raw = str(text).strip()
    if not raw:
        return None

    iso = raw.replace("Z", "+00:00")
    if re.match(r"^\d{4}-\d{2}-\d{2}", iso):
        try:
            parsed = datetime.fromisoformat(iso)
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=ATHENS)
            return parsed

    now = datetime.now(ATHENS)
    lowered = raw.casefold()
    day = None
    if "σήμερα" in lowered or lowered.startswith("today"):
        day = now.date()
    elif "αύριο" in lowered or "αυριο" in lowered or lowered.startswith("tomorrow"):
        day = (now + timedelta(days=1)).date()

    if day is None:
        found = _DATE_RE.search(raw)
        if not found:
            return None
        dd, mm = int(found.group(1)), int(found.group(2))
        year = int(found.group(3)) if found.group(3) else now.year
        if year < 100:
            year += 2000
        try:
            day = datetime(year, mm, dd).date()
        except ValueError:
            return None
        if found.group(3) is None and day < (now.date() - timedelta(days=1)):
            try:
                day = datetime(year + 1, mm, dd).date()
            except ValueError:
                return None

    hour, minute = 0, 0
    found_time = _TIME_RE.search(raw)
    if found_time:
        hour, minute = int(found_time.group(1)), int(found_time.group(2))
        if hour > 23 or minute > 59:
            return None
    try:
        return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ATHENS)
    except ValueError:
        return None


def kickoff_date(text: str | None) -> str | None:
    parsed = parse_kickoff(text)
    if parsed is None:
        return None
    return parsed.astimezone(ATHENS).date().isoformat()


def display_kickoff(text: str | None) -> str | None:
    """One kickoff format for every bookmaker when the text contains a real date."""
    if not text:
        return None
    parsed = parse_kickoff(text)
    if parsed is None:
        return str(text).strip() or None
    return parsed.astimezone(ATHENS).strftime("%Y-%m-%d %H:%M")
