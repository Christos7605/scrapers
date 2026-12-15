import json
import os
import re
import unicodedata
from datetime import datetime, timezone

from feed_common import display_kickoff, is_live_text, kickoff_date
from teams_config import TEAM_ALIASES

try:
    from filelock import FileLock
except ImportError:
    raise ImportError("Install with: pip install filelock")

DB_FOLDER = "./Databases"
os.makedirs(DB_FOLDER, exist_ok=True)


def get_shared_path(competition: str) -> str:
    return os.path.join(DB_FOLDER, f"{competition.lower()}_odds.json")

def normalize_name(name: str) -> str:
    name = name.strip().lower()

    # Convert common Latin lookalikes to Greek homoglyphs
    homoglyphs = {
        "a": "α",
        "b": "β",
        "e": "ε",
        "h": "η",
        "i": "ι",
        "k": "κ",
        "o": "ο",
        "p": "ρ",
        "t": "τ",
        "x": "χ",
        "y": "υ",
    }
    name = "".join(homoglyphs.get(c, c) for c in name)

    # Normalize unicode accents/diacritics
    name = unicodedata.normalize("NFD", name)
    name = "".join(c for c in name if unicodedata.category(c) != "Mn")

    # Keep alphanumeric characters
    name = re.sub(r"[^\w]", "", name)
    return name


_alias_lookup_cache = {}


def _build_alias_lookup(competition: str) -> dict:
    if competition in _alias_lookup_cache:
        return _alias_lookup_cache[competition]
    lookup = {}
    for canonical, aliases in TEAM_ALIASES.get(competition, {}).items():
        for alias in aliases:
            lookup[normalize_name(alias)] = canonical
    _alias_lookup_cache[competition] = lookup
    return lookup


def resolve_team_name(competition: str, raw_name: str) -> str:
    # Guardrail: Never attempt team resolution on lines or Over/Under labels
    clean_name = raw_name.strip()
    if (
        clean_name in ("Draw", "X", "Χ", "1", "2")
        or re.match(r"^[\+\-]?\d+(\.\d+)?$", clean_name)
        or clean_name.startswith(("O ", "U ", "Over ", "Under "))
    ):
        return "Draw" if clean_name in ("X", "Χ") else clean_name
    
    lookup = _build_alias_lookup(competition)
    normalized = normalize_name(raw_name)
    if normalized in lookup:
        return lookup[normalized]
    print(f"⚠ [teams_config] No alias found for '{raw_name}' in competition '{competition}'. "
          f"Using raw name as-is -- add it to TEAM_ALIASES to merge correctly across bookmakers.")
    return raw_name


def match_key(teams: list[str]) -> str:
    """Team identity only. The stored key also carries the Athens match date when we know it."""
    return "_vs_".join(sorted(normalize_name(t) for t in teams))


def _entry_base(entry: dict) -> str:
    return match_key(entry.get("teams") or [])


def _locate_match(matches: dict, teams: list[str], kickoff: str | None) -> str:
    """Same teams on a different day stay separate. Same fixture keeps one record.

    A bookmaker that only has a clock still joins the one existing fixture.
    Two legs of a tie, once both have dates, do not overwrite each other.
    """
    base = match_key(teams)
    date = kickoff_date(kickoff)
    same = []
    for key, entry in list(matches.items()):
        entry_base = _entry_base(entry)
        key_base = key.split("|", 1)[0]
        if entry_base == base or key_base == base:
            same.append((key, entry))

    if date:
        dated = f"{base}|{date}"
        for key, entry in same:
            existing = kickoff_date(entry.get("kickoff_time"))
            if existing == date:
                return key
            if existing is None:
                matches[dated] = matches.pop(key)
                return dated
        return dated

    if len(same) == 1:
        return same[0][0]
    return base


def _align_name(competition: str, raw_name: str, stored_teams: list[str]) -> str:
    """Map a price label onto the spelling already stored for this fixture.

    Accents differ across books ('Ίσταρ' / 'Ιστάρ'). The match key ignores them,
    so the winner prices have to use the same characters as `teams` or the
    arbitrage lookup misses the price.
    """
    resolved = resolve_team_name(competition, raw_name)
    if resolved in ("Draw", "X", "Χ"):
        return "Draw"
    wanted = normalize_name(resolved)
    for team in stored_teams:
        if normalize_name(team) == wanted:
            return team
    return resolved


def reset_competition_file(competition: str):
    """
    Wipes a competition's JSON back to an empty matches dict. Call this ONCE
    per competition, before any bookmaker scraper starts writing to it, so a
    fresh scrape run doesn't carry over stale/completed matches from before.
    """
    shared_path = get_shared_path(competition)
    lock_path = shared_path + ".lock"

    with FileLock(lock_path, timeout=30):
        with open(shared_path, "w", encoding="utf-8") as f:
            json.dump({"competition": competition, "matches": {}}, f, ensure_ascii=False, indent=4)

    print(f"[shared_storage] Reset {shared_path} for fresh scrape")

def _prefer_kickoff(current, incoming):
    if not incoming:
        return current
    if not current or is_live_text(current):
        return incoming
    if kickoff_date(current) is None and kickoff_date(incoming) is not None:
        return incoming
    return current


def _resolve_markets(competition: str, raw_markets: dict, stored_teams: list[str]) -> dict:
    """
    Converts a scraper's raw market dict (keyed by whatever team names/labels
    that scraper produced) into canonical form:
      - "winner": {canonical_team: odds}
      - "handicap": {"line": float, canonical_team: {"handicap": float, "odds": str}}
      - "totals": {"line": float, "over": str, "under": str}  (no team identity involved)
    """
    resolved = {}

    if "winner" in raw_markets:
        resolved["winner"] = {
            _align_name(competition, raw_name, stored_teams): value
            for raw_name, value in raw_markets["winner"].items()
        }

    if "handicap" in raw_markets:
        h = raw_markets["handicap"]
        resolved_h = {"line": h.get("line")}
        for raw_name, info in h.items():
            if raw_name == "line":
                continue
            resolved_h[_align_name(competition, raw_name, stored_teams)] = info
        resolved["handicap"] = resolved_h

    if "totals" in raw_markets:
        # No team names involved -- store as-is
        resolved["totals"] = raw_markets["totals"]

    return resolved


def merge_match_data(bookmaker_name: str, competition: str, new_matches: list[dict]):
    """
    Merge this bookmaker's freshly scraped matches into the competition's shared JSON file.

    Each item in new_matches must have:
      - "teams": [raw_team_name_1, raw_team_name_2]
      - "markets": {
            "winner": {raw_team_name: odds_str, ...},               # required
            "handicap": {"line": float, raw_team_name: {...}, ...}, # optional
            "totals": {"line": float, "over": str, "under": str},  # optional
        }
    """
    shared_path = get_shared_path(competition)
    lock_path = shared_path + ".lock"

    with FileLock(lock_path, timeout=30):
        if os.path.exists(shared_path):
            with open(shared_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        else:
            data = {"competition": competition, "matches": {}}

        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

        for m in new_matches:
            raw_teams = m["teams"]
            canonical_teams = [resolve_team_name(competition, t) for t in raw_teams]
            kickoff = display_kickoff(m.get("kickoff_time"))

            key = _locate_match(data["matches"], canonical_teams, kickoff)
            entry = data["matches"].get(key)
            if entry is None:
                entry = {
                    "teams": canonical_teams,
                    "league": None,
                    "region": None,
                    "kickoff_time": None,
                    "bookmakers": {}
                }
                data["matches"][key] = entry

            # Keep the first spelling. Later books align their prices onto it.
            if m.get("league") and not entry.get("league"):
                entry["league"] = m["league"]
            if m.get("region") and not entry.get("region"):
                entry["region"] = m["region"]
            entry["kickoff_time"] = _prefer_kickoff(entry.get("kickoff_time"), kickoff)

            resolved_markets = _resolve_markets(competition, m.get("markets", {}), entry["teams"])

            entry["bookmakers"][bookmaker_name] = {
                "event_id": m.get("event_id"),
                "event_url": m.get("event_url"),
                "markets": resolved_markets,
                "last_updated": now,
            }

        with open(shared_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)

    print(f"[{bookmaker_name}] Merged {len(new_matches)} matches into {shared_path}")