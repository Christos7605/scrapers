"""Read the JSON a bookmaker page already requests, before falling back to the DOM.

Stoiximan, Novibet, and Elabet do not publish an open odds API. Their pages
request the prices as JSON, and a bare HTTP call is rejected. The scraper
listens to that response in the browser session it already opens. FIVB, MLB,
and the rotating ATP/WTA stops are not in those feeds, so they stay on the
page scrape (see WEB_ONLY_COMPETITIONS).
"""

from feed_common import WEB_ONLY_COMPETITIONS, format_price, is_live_text, pick_balanced
from market_utils import classify_shortname

# Re-exported so the scrapers share one skip list.
__all__ = [
    "WEB_ONLY_COMPETITIONS",
    "attach_collector",
    "fill_missing_league",
    "matches_from_payloads",
]

# Greek / English names used to keep a sport-wide payload on the right league.
# Matching is the first segment (text before "•") equal to the hint, or ending
# with it. A leading "2." does not count as Bundesliga.
COMPETITION_HINTS = {
    "Scottish_Premiership": ["Premiership"],
    "NBA": ["NBA"],
    "WNBA": ["WNBA"],
    "Euroleague": ["Euroleague"],
    "Bundesliga_Austria": ["Bundesliga"],
    "Copa_do_Brasil": ["Copa do Brasil"],
    "Brasileirao_Serie_A": ["Brasileirao - Serie A", "Brasileiro Serie A", "Serie A"],
    "Brasileirao_Serie_B": ["Brasileirao - Serie B", "Brasileiro Serie B"],
    "Champions_League": ["Champions League"],
    "Nations_League": ["Nations League"],
    "Nicaragua": ["Primera Division", "Νικαράγουα"],
    "League_2_China_North": ["Βορράς", "North", "League 2"],
    "nbl": ["NBL"],
    "Copa_Paulista": ["Copa Paulista"],
    "Campeonato_Carioca_Serie_A2": ["Carioca"],
}


def attach_collector(page):
    """Keep JSON bodies from this page. Returns the list the listener fills."""
    found = []

    async def on_response(response):
        try:
            if response.status != 200:
                return
            ctype = (response.headers.get("content-type") or "").lower()
            if "json" not in ctype:
                return
            url = response.url.lower()
            if any(skip in url for skip in ("google", "sentry", "cookie", "analytics", "hotjar", "facebook", "tiktok", "doubleclick")):
                return
            length = int(response.headers.get("content-length") or 0)
            if length > 8_000_000:
                return
            found.append(await response.json())
        except Exception:
            return

    page.on("response", on_response)
    return found


async def fill_missing_league(page, matches: list[dict]) -> list[dict]:
    if not matches or all(match.get("league") for match in matches):
        return matches
    try:
        heading = await page.evaluate(
            """() => {
                const h = document.querySelector('h1');
                return h ? (h.innerText || '').trim() : null;
            }"""
        )
    except Exception:
        heading = None
    if not heading:
        return matches
    for match in matches:
        if not match.get("league"):
            match["league"] = heading
    return matches


def _hint_matches(league: str, hints: list[str]) -> bool:
    if not league or not hints:
        return False
    first = " ".join(league.split("•")[0].split()).casefold()
    for hint in hints:
        wanted = " ".join(hint.split()).casefold()
        if not wanted:
            continue
        if first == wanted:
            return True
        if first.endswith(wanted):
            prefix = first[: len(first) - len(wanted)].strip()
            if prefix[:1].isdigit():
                continue
            return True
    return False


def _keep(events: list[dict], hints: list[str]) -> list[dict]:
    if not events:
        return []
    if not hints:
        leagues = {event.get("league") for event in events}
        return events if len(leagues) <= 1 else []
    matched = [event for event in events if _hint_matches(event.get("league") or "", hints)]
    if matched:
        return matched
    leagues = {event.get("league") for event in events}
    # The page URL was already one competition, and the payload has one league name.
    if len(leagues) == 1:
        return events
    return []


def matches_from_payloads(payloads, hints: list[str] | None = None) -> list[dict]:
    hints = hints or []
    collected = {}
    for payload in payloads or []:
        for match in _parse_payload(payload):
            if is_live_text(match.get("kickoff_time")):
                continue
            if "winner" not in (match.get("markets") or {}):
                continue
            key = tuple(sorted(match["teams"]))
            previous = collected.get(key)
            if previous is None or len(match["markets"]) >= len(previous["markets"]):
                collected[key] = match
    return _keep(list(collected.values()), hints)


def _parse_payload(payload) -> list[dict]:
    matches = []
    matches.extend(_altenar_matches(payload))
    if matches:
        return matches
    matches.extend(_novibet_matches(payload))
    if matches:
        return matches
    matches.extend(_stoiximan_matches(payload))
    return matches


def _walk(node, key: str):
    if isinstance(node, dict):
        if key in node:
            yield node[key]
        for value in node.values():
            yield from _walk(value, key)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item, key)


# ---------------------------------------------------------------- Novibet


def _novibet_matches(payload) -> list[dict]:
    matches = []
    for views in _walk(payload, "betViews"):
        if not isinstance(views, list):
            continue
        for view in views:
            if not isinstance(view, dict):
                continue
            for item in view.get("items") or []:
                parsed = _novibet_item(item)
                if parsed:
                    matches.append(parsed)
    return matches


def _novibet_item(item: dict) -> dict | None:
    if not isinstance(item, dict) or item.get("liveData"):
        return None
    captions = item.get("additionalCaptions") or {}
    home = captions.get("competitor1")
    away = captions.get("competitor2")
    if not home or not away:
        return None
    teams = [home, away]
    markets = {}
    for block in item.get("markets") or []:
        kind = _novibet_kind(block.get("betTypeSysname") or "")
        if kind is None or kind in markets:
            continue
        parsed = _novibet_market(block, kind, teams)
        if parsed:
            markets[kind] = parsed
    if "winner" not in markets:
        return None
    event_id = item.get("eventBetContextId")
    path = item.get("path") or ""
    return {
        "event_id": str(event_id) if event_id else None,
        "event_url": ("/stoixima/" + path.lstrip("/")) if path else None,
        "region": item.get("regionCaption"),
        "league": item.get("competitionCaption"),
        "kickoff_time": item.get("startDateTime") or "",
        "teams": teams,
        "markets": markets,
    }


def _novibet_kind(sysname: str) -> str | None:
    name = sysname.upper()
    if any(skip in name for skip in ("FIRST_HALF", "SECOND_HALF", "QUARTER", "CORNER", "CARD", "SET_", "GAME_")):
        return None
    if name.endswith("MATCH_RESULT") or name.endswith("_MONEYLINE") or name.endswith("_WINNER"):
        return "winner"
    if "HANDICAP" in name:
        return "handicap"
    if "UNDER_OVER" in name or name.endswith("_TOTAL") or name.endswith("_TOTALS"):
        return "totals"
    return None


def _novibet_market(block: dict, kind: str, teams: list[str]):
    items = [row for row in block.get("betItems") or [] if row.get("isAvailable") is not False]
    if kind == "winner":
        if len(items) not in (2, 3):
            return None
        result = {}
        for index, row in enumerate(items):
            code = str(row.get("code") or "")
            price = format_price(row.get("price"))
            if price is None:
                return None
            if code == "1":
                result[teams[0]] = price
            elif code == "2":
                result[teams[1]] = price
            elif code in ("X", "Χ"):
                result["Draw"] = price
            elif len(items) == 2:
                result[teams[index]] = price
            else:
                return None
        return result if len(result) == len(items) else None

    if kind == "totals":
        by_line = {}
        for row in items:
            line = _to_float(row.get("instanceCaption") or block.get("instanceCaption"))
            code = str(row.get("code") or "").upper()
            price = format_price(row.get("price"))
            side = "over" if code in ("O", "OVER") else "under" if code in ("U", "UNDER") else None
            if line is None or price is None or side is None:
                continue
            by_line.setdefault(line, {})[side] = price
        pairs = []
        for line, sides in by_line.items():
            if "over" not in sides or "under" not in sides:
                continue
            over, under = _to_float(sides["over"]), _to_float(sides["under"])
            if over is None or under is None:
                continue
            pairs.append((line, over, under, sides))
        chosen = pick_balanced(pairs)
        if not chosen:
            return None
        line, _over, _under, sides = chosen
        return {"line": line, "over": sides["over"], "under": sides["under"]}

    by_line = {}
    for row in items:
        raw_code = str(row.get("code") or "").strip()
        sign = None if raw_code in {"1", "2", "X", "Χ"} else _to_float(raw_code)
        if sign is None:
            sign = _to_float(row.get("instanceCaption"))
        line = _to_float(row.get("instanceCaption") or block.get("instanceCaption"))
        price = format_price(row.get("price"))
        if line is None or sign is None or price is None:
            continue
        by_line.setdefault(abs(line), []).append((sign, price))
    pairs = []
    for line, rows in by_line.items():
        if len(rows) != 2:
            continue
        left, right = _to_float(rows[0][1]), _to_float(rows[1][1])
        if left is None or right is None:
            continue
        pairs.append((line, left, right, rows))
    chosen = pick_balanced(pairs)
    if not chosen:
        return None
    line, _left, _right, rows = chosen
    return {
        "line": line,
        teams[0]: {"handicap": rows[0][0], "odds": rows[0][1]},
        teams[1]: {"handicap": rows[1][0], "odds": rows[1][1]},
    }


# -------------------------------------------------------------- Stoiximan


def _stoiximan_matches(payload) -> list[dict]:
    matches = []
    seen = set()
    for event in _walk_events(payload):
        event_id = str(event.get("id") or event.get("eventId") or "")
        if event_id and event_id in seen:
            continue
        parsed = _stoiximan_event(event)
        if not parsed:
            continue
        if event_id:
            seen.add(event_id)
        matches.append(parsed)
    return matches


def _walk_events(node):
    if isinstance(node, dict):
        if _is_stoiximan_event(node):
            yield node
            return
        for value in node.values():
            yield from _walk_events(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_events(item)


def _is_stoiximan_event(node: dict) -> bool:
    has_prices = any(key in node for key in ("markets", "sixPackBlocks", "sixpackBlocks"))
    has_teams = bool(node.get("participants")) or (" - " in str(node.get("name") or "") and has_prices)
    return has_prices and has_teams


def _stoiximan_event(event: dict) -> dict | None:
    teams = _stoiximan_teams(event)
    if not teams:
        return None
    markets = {}
    for market in event.get("markets") or []:
        parsed = _stoiximan_market(market, teams)
        if not parsed:
            continue
        kind, body = parsed
        if kind not in markets:
            markets[kind] = body
    if "winner" not in markets:
        for block in event.get("sixPackBlocks") or event.get("sixpackBlocks") or []:
            for kind, body in _sixpack_block(block, teams):
                if kind not in markets:
                    markets[kind] = body
    if "winner" not in markets:
        return None
    url = event.get("url")
    return {
        "event_id": str(event.get("id") or event.get("eventId") or "") or None,
        "event_url": url,
        "region": event.get("regionName") or event.get("region"),
        "league": event.get("leagueName") or event.get("league"),
        "kickoff_time": _stoiximan_time(event.get("startTime")),
        "teams": teams,
        "markets": markets,
    }


def _stoiximan_teams(event: dict) -> list[str] | None:
    participants = event.get("participants") or []
    if len(participants) >= 2:
        home = next((p.get("name") for p in participants if p.get("isHome") is True), None)
        away = next((p.get("name") for p in participants if p.get("isHome") is False), None)
        if not home or not away:
            names = [p.get("name") for p in participants if p.get("name")]
            if len(names) >= 2:
                home, away = names[0], names[1]
        if home and away:
            return [home, away]
    name = str(event.get("name") or "")
    if " - " in name:
        left, right = [part.strip() for part in name.split(" - ", 1)]
        if left and right:
            return [left, right]
    return None


def _stoiximan_time(value):
    if isinstance(value, (int, float)) and value > 10_000_000_000:
        from datetime import datetime, timezone
        return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat().replace("+00:00", "Z")
    return value or ""


def _stoiximan_market(market: dict, teams: list[str]):
    kind = _stoiximan_kind(market)
    if kind is None:
        return None
    selections = []
    for row in market.get("selections") or []:
        if row.get("isSuspended") or row.get("isDisabled"):
            continue
        price = format_price(row.get("price") if row.get("price") is not None else row.get("odds"))
        label = row.get("fullName") or row.get("name") or row.get("shortName") or ""
        if price is None:
            continue
        selections.append((str(label), str(row.get("name") or row.get("shortName") or ""), price))
    if kind == "winner":
        return ("winner", _winner_from_labels(selections, teams))
    if kind == "totals" and len(selections) >= 2:
        return ("totals", _totals_from_labels(selections, market.get("handicap")))
    if kind == "handicap" and len(selections) >= 2:
        return ("handicap", _handicap_from_labels(selections, teams, market.get("handicap")))
    return None


def _stoiximan_kind(market: dict) -> str | None:
    code = str(market.get("type") or market.get("marketType") or "").upper()
    name = str(market.get("name") or "")
    folded = name.casefold()
    if any(skip in folded for skip in ("ημίχρονο", "ημιχρονο", "first half", "quarter", "περίοδος", "σετ")):
        return None
    if code in {"MRES", "MR12", "MWIN", "1X2"} or folded in {"match result", "τελικό αποτέλεσμα", "νικητής αγώνα", "νικητής"}:
        return "winner"
    if code in {"HCTG", "OUGO", "TOTG", "OU"} or "over" in folded or "under" in folded or "συνολ" in folded:
        return "totals"
    if code in {"AHCP", "FHCP", "HCSP", "HCP"} or "χάντικαπ" in folded or "handicap" in folded:
        return "handicap"
    return None


def _winner_from_labels(selections, teams):
    if len(selections) not in (2, 3):
        return None
    result = {}
    for index, (full, short, price) in enumerate(selections):
        token = short or full
        if token in ("1",) or full == teams[0]:
            result[teams[0]] = price
        elif token in ("2",) or full == teams[1]:
            result[teams[1]] = price
        elif token in ("X", "Χ", "Draw") or full in ("Draw", "Ισοπαλία", "X", "Χ"):
            result["Draw"] = price
        elif len(selections) == 2:
            result[teams[index]] = price
        else:
            return None
    return result if len(result) == len(selections) else None


def _classify(text):
    if not text:
        return None
    try:
        return classify_shortname(text)
    except Exception:
        return None


def _totals_from_labels(selections, market_line):
    by_line = {}
    fallback = _to_float(market_line)
    for full, short, price in selections:
        classified = _classify(short) or _classify(full)
        side = None
        line = fallback
        if classified and classified[0] == "totals":
            side, line = classified[1], classified[2]
        else:
            folded = (short or full).casefold()
            if folded.startswith("over") or folded.startswith("o "):
                side = "over"
            elif folded.startswith("under") or folded.startswith("u "):
                side = "under"
            if side and line is None:
                line = _to_float(folded)
        if side and line is not None:
            by_line.setdefault(line, {})[side] = price
    pairs = []
    for line, sides in by_line.items():
        if "over" not in sides or "under" not in sides:
            continue
        over, under = _to_float(sides["over"]), _to_float(sides["under"])
        if over is None or under is None:
            continue
        pairs.append((line, over, under, sides))
    chosen = pick_balanced(pairs)
    if not chosen:
        return None
    line, _over, _under, sides = chosen
    return {"line": line, "over": sides["over"], "under": sides["under"]}


def _handicap_from_labels(selections, teams, market_line):
    parsed = []
    for full, short, price in selections:
        classified = _classify(short) or _classify(full)
        if classified and classified[0] == "handicap":
            parsed.append((classified[1], price))
    pairs = []
    for index in range(0, len(parsed) - 1, 2):
        sign_a, price_a = parsed[index]
        sign_b, price_b = parsed[index + 1]
        if abs(sign_a + sign_b) > 0.001:
            continue
        left, right = _to_float(price_a), _to_float(price_b)
        if left is None or right is None:
            continue
        pairs.append((abs(sign_a), left, right, (sign_a, price_a, sign_b, price_b)))
    chosen = pick_balanced(pairs)
    if not chosen:
        return None
    line, _left, _right, payload = chosen
    sign_a, price_a, sign_b, price_b = payload
    return {
        "line": line,
        teams[0]: {"handicap": sign_a, "odds": price_a},
        teams[1]: {"handicap": sign_b, "odds": price_b},
    }


def _sixpack_block(block, teams):
    """Basketball six-pack: columns of winner, spread, total."""
    columns = block.get("columns") or block.get("selections") or []
    if columns and isinstance(columns[0], dict) and "selections" not in columns[0] and "price" in columns[0]:
        columns = [columns]
    found = []
    for column in columns:
        rows = column.get("selections") if isinstance(column, dict) else column
        if not isinstance(rows, list):
            continue
        selections = []
        for row in rows:
            price = format_price(row.get("price") if isinstance(row, dict) else None)
            if price is None:
                continue
            short = str((row.get("shortName") or row.get("name") or "")) if isinstance(row, dict) else ""
            full = str((row.get("fullName") or row.get("name") or "")) if isinstance(row, dict) else ""
            selections.append((full, short, price))
        winner = _winner_from_labels(selections, teams)
        totals = _totals_from_labels(selections, None)
        handicap = _handicap_from_labels(selections, teams, None) if len(selections) == 2 else None
        if winner and "Draw" not in winner and len(selections) == 2 and not totals and not handicap:
            found.append(("winner", winner))
        elif totals:
            found.append(("totals", totals))
        elif handicap:
            found.append(("handicap", handicap))
    return found


# ----------------------------------------------------------------- Elabet


def _altenar_matches(payload) -> list[dict]:
    tables = _find_altenar(payload)
    if tables is None:
        return []
    events, markets, odds, competitors, champs = tables
    market_by_id = {row.get("id"): row for row in markets if isinstance(row, dict)}
    odd_by_id = {row.get("id"): row for row in odds if isinstance(row, dict)}
    comp_by_id = {row.get("id"): row.get("name") for row in competitors if isinstance(row, dict)}
    champ_by_id = {row.get("id"): row.get("name") for row in champs if isinstance(row, dict)}
    matches = []
    for event in events:
        if not isinstance(event, dict):
            continue
        parsed = _altenar_event(event, market_by_id, odd_by_id, comp_by_id, champ_by_id)
        if parsed:
            matches.append(parsed)
    return matches


def _find_altenar(node):
    if isinstance(node, dict) and isinstance(node.get("events"), list) and isinstance(node.get("odds"), list) and isinstance(node.get("competitors"), list):
        return (
            node.get("events") or [],
            node.get("markets") or [],
            node.get("odds") or [],
            node.get("competitors") or [],
            node.get("champs") or [],
        )
    if isinstance(node, dict):
        for value in node.values():
            found = _find_altenar(value)
            if found:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _find_altenar(item)
            if found:
                return found
    return None


def _altenar_event(event, market_by_id, odd_by_id, comp_by_id, champ_by_id) -> dict | None:
    ids = event.get("competitorIds") or []
    if len(ids) < 2:
        return None
    home = comp_by_id.get(ids[0])
    away = comp_by_id.get(ids[1])
    if not home or not away:
        name = str(event.get("name") or "")
        if " vs. " in name:
            home, away = [part.strip() for part in name.split(" vs. ", 1)]
        elif " vs " in name:
            home, away = [part.strip() for part in name.split(" vs ", 1)]
    if not home or not away:
        return None
    teams = [home, away]
    markets = {}
    for market_id in event.get("marketIds") or []:
        market = market_by_id.get(market_id)
        if not market:
            continue
        parsed = _altenar_market(market, odd_by_id, teams)
        if not parsed:
            continue
        kind, body = parsed
        if kind not in markets:
            markets[kind] = body
    if "winner" not in markets:
        return None
    return {
        "event_id": str(event.get("id") or "") or None,
        "event_url": None,
        "region": None,
        "league": champ_by_id.get(event.get("champId")) or event.get("champName"),
        "kickoff_time": event.get("startDate") or "",
        "teams": teams,
        "markets": markets,
    }


def _altenar_market(market: dict, odd_by_id, teams):
    name = str(market.get("name") or "")
    folded = name.casefold()
    if any(skip in folded for skip in ("ημίχρονο", "1st half", "first half", "quarter", "period")):
        return None
    rows = []
    for odd_id in market.get("oddIds") or []:
        odd = odd_by_id.get(odd_id)
        if not odd:
            continue
        status = odd.get("oddStatus")
        if status not in (0, "0", None, "active"):
            continue
        price = format_price(odd.get("price"))
        if price is None:
            continue
        rows.append(odd | {"_price": price})
    line = _to_float(market.get("sv"))
    if folded in {"1x2", "winner", "match result", "νικητής", "νικητής αγώνα"} or folded.startswith("1x2"):
        if len(rows) not in (2, 3):
            return None
        result = {}
        for odd in rows:
            type_id = odd.get("typeId")
            label = str(odd.get("name") or "")
            if type_id in (1, "1") or label == teams[0]:
                result[teams[0]] = odd["_price"]
            elif type_id in (3, "3") or label == teams[1]:
                result[teams[1]] = odd["_price"]
            elif type_id in (2, "2") or label in ("X", "Χ", "Draw"):
                result["Draw"] = odd["_price"]
        if len(result) == len(rows):
            return ("winner", result)
        return None
    if "total" in folded or "over" in folded or "συνολ" in folded:
        sides = {}
        for odd in rows:
            label = str(odd.get("name") or "").casefold()
            if label.startswith("over") or label in ("o", "πάνω"):
                sides["over"] = odd["_price"]
            elif label.startswith("under") or label in ("u", "κάτω"):
                sides["under"] = odd["_price"]
        if line is not None and "over" in sides and "under" in sides:
            return ("totals", {"line": line, "over": sides["over"], "under": sides["under"]})
        return None
    if "handicap" in folded or "χάντικαπ" in folded:
        signed = []
        for odd in rows:
            label = str(odd.get("name") or "")
            number = _signed_in(label)
            if number is None:
                return None
            signed.append((label.split("(")[0].strip() or teams[len(signed)], number, odd["_price"]))
        if len(signed) != 2:
            return None
        return (
            "handicap",
            {
                "line": abs(signed[0][1]),
                signed[0][0]: {"handicap": signed[0][1], "odds": signed[0][2]},
                signed[1][0]: {"handicap": signed[1][1], "odds": signed[1][2]},
            },
        )
    return None


def _signed_in(label: str):
    import re
    found = re.search(r"\(([+-]?\d+(?:[.,]\d+)?)\)", label or "")
    if not found:
        found = re.search(r"([+-]\d+(?:[.,]\d+)?)", label or "")
    if not found:
        return None
    try:
        return float(found.group(1).replace(",", "."))
    except ValueError:
        return None


def _to_float(value):
    if value is None or value == "":
        return None
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None
