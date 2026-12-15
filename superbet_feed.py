"""Superbet prematch odds from the public offer feed.

The Greek site loads this host itself:
  https://production-superbet-offer-gr.freetls.fastly.net/v3/el-GR/events
  https://production-superbet-offer-gr.freetls.fastly.net/v2/el-GR/events/{id}

Tournament ids come from superbet.gr/static/offerMappings/sportTournamentMap_el-GR.json.
ATP and WTA stops change every week, so those competitions stay on the page scrape.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

from feed_common import format_price, http_get_json, pick_balanced

OFFER_HOST = "https://production-superbet-offer-gr.freetls.fastly.net"
LOCALE = "el-GR"

# (tournament ids, league label, region)
# Ids are the football / basketball / baseball / volleyball competitions the
# scrapers already target. China is the north division (league-2-borras), not the south.
TOURNAMENTS = {
    "Scottish_Premiership": ([4], "Σκωτία - Premiership", "Σκωτία"),
    "NBA": ([164], "ΗΠΑ - NBA", "ΗΠΑ"),
    "WNBA": ([2174], "ΗΠΑ - WNBA", "ΗΠΑ"),
    "Euroleague": ([19114], "Euroleague", None),
    "Bundesliga_Austria": ([413], "Αυστρία - Bundesliga", "Αυστρία"),
    "Copa_do_Brasil": ([1690], "Βραζιλία - Copa do Brasil", "Βραζιλία"),
    "Brasileirao_Serie_A": ([1698], "Βραζιλία - Brasileiro Serie A", "Βραζιλία"),
    "Champions_League": ([80794], "UEFA - Champions League", "Διεθνή"),
    "Nations_League": (
        [32375, 32376, 32377, 32378, 32379, 32380, 32381, 32382, 32374, 32383, 32384, 32385, 32386, 32387],
        "UEFA - Nations League",
        "Διεθνή",
    ),
    "Nicaragua": ([31225], "Νικαράγουα - Primera Division", "Νικαράγουα"),
    "League_2_China_North": ([22216], "Κίνα - League 2 Βορράς", "Κίνα"),
    "nbl": ([40688, 38095], "Νέα Ζηλανδία - NBL", "Νέα Ζηλανδία"),
    "MLB": ([2453], "ΗΠΑ - MLB", "ΗΠΑ"),
    "FIVB": ([32017, 30117], "FIVB - Nations League", None),
}

WINNER_PRIORITY = (
    "Τελικό Αποτέλεσμα",
    "Νικητής Αγώνα (Συμπ. Παράταση)",
    "Νικητής Αγώνα",
)
TOTALS_MARKETS = (
    "Συνολικά Γκολ",
    "Συνολικοί Πόντοι (Συμπ. Παράταση)",
    "Συνολικοί Πόντοι",
)
HANDICAP_MARKETS = (
    "Χάντικαπ",
    "Πόντοι Χάντικαπ (Συμπ. Παράταση)",
    "Πόντοι Χάντικαπ",
)

# Play-off and regular season share one competition key. Keep the phase that
# currently has fixtures. Nations League is several groups, so every id is used.
FIRST_LISTED_PHASE = {"nbl", "FIVB"}


def _window():
    now = datetime.now(timezone.utc)
    start = now.strftime("%Y-%m-%dT00:00:00.000Z")
    end = (now + timedelta(days=150)).strftime("%Y-%m-%dT00:00:00.000Z")
    return start, end


def _list_events(tournament_ids: list[int]) -> list[dict]:
    start, end = _window()
    ids = ",".join(str(tid) for tid in tournament_ids)
    url = (
        f"{OFFER_HOST}/v3/{LOCALE}/events"
        f"?startDate={start}&endDate={end}&index=active-prematch&tournaments={ids}"
    )
    payload = http_get_json(url, timeout=40)
    return list(payload.get("events") or [])


def _full_event(event_id) -> dict | None:
    payload = http_get_json(f"{OFFER_HOST}/v2/{LOCALE}/events/{event_id}", timeout=40)
    rows = payload.get("data") or []
    return rows[0] if rows else None


def _active(odd: dict) -> bool:
    status = odd.get("status")
    return status in (1, "1", "active", "ACTIVE")


def _split_teams(name: str) -> list[str] | None:
    parts = [part.strip() for part in (name or "").split("·")]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None
    return parts


def _coded(rows: list[dict]) -> dict:
    return {str(odd.get("name") or "").strip(): odd for odd in rows}


def _winner_from(grouped: dict, teams: list[str]) -> dict | None:
    """Football uses 1X2. Basketball and tennis use the 2-way moneyline, including overtime.

    A regulation "Τελικό Αποτέλεσμα" can still show a draw on basketball, so a
    Νικητής market is taken first whenever it is on the event.
    """
    for market_name in WINNER_PRIORITY:
        if market_name == "Τελικό Αποτέλεσμα":
            continue
        rows = [odd for odd in grouped.get(market_name, []) if _active(odd)]
        by_code = _coded(rows)
        if "1" in by_code and "2" in by_code and "X" not in by_code:
            return {
                teams[0]: format_price(by_code["1"].get("price")),
                teams[1]: format_price(by_code["2"].get("price")),
            }

    rows = [odd for odd in grouped.get("Τελικό Αποτέλεσμα", []) if _active(odd)]
    by_code = _coded(rows)
    if "1" in by_code and "X" in by_code and "2" in by_code:
        return {
            teams[0]: format_price(by_code["1"].get("price")),
            "Draw": format_price(by_code["X"].get("price")),
            teams[1]: format_price(by_code["2"].get("price")),
        }
    if "1" in by_code and "2" in by_code and "X" not in by_code:
        return {
            teams[0]: format_price(by_code["1"].get("price")),
            teams[1]: format_price(by_code["2"].get("price")),
        }
    return None


def _line_from_label(label: str):
    import re
    found = re.search(r"(\d+(?:\.\d+)?)", label or "")
    return float(found.group(1)) if found else None


def _signed_from_label(label: str):
    import re
    found = re.search(r"\(([+-]?\d+(?:\.\d+)?)\)", label or "")
    return float(found.group(1)) if found else None


def _totals_from(grouped: dict) -> dict | None:
    pairs = []
    for market_name in TOTALS_MARKETS:
        rows = [odd for odd in grouped.get(market_name, []) if _active(odd)]
        by_line = {}
        for odd in rows:
            label = str(odd.get("name") or "")
            side = "over" if label.lower().startswith("over") else "under" if label.lower().startswith("under") else None
            line = _line_from_label(label)
            price = odd.get("price")
            if side is None or line is None or price is None:
                continue
            by_line.setdefault(line, {})[side] = float(price)
        for line, sides in by_line.items():
            if "over" in sides and "under" in sides:
                pairs.append((line, sides["over"], sides["under"], sides))
        if pairs:
            break
    chosen = pick_balanced(pairs)
    if not chosen:
        return None
    line, over, under, _sides = chosen
    return {"line": line, "over": format_price(over), "under": format_price(under)}


def _handicap_from(grouped: dict, teams: list[str]) -> dict | None:
    pairs = []
    for market_name in HANDICAP_MARKETS:
        rows = [odd for odd in grouped.get(market_name, []) if _active(odd)]
        parsed = []
        for odd in rows:
            label = str(odd.get("name") or "")
            signed = _signed_from_label(label)
            price = odd.get("price")
            if signed is None or price is None:
                continue
            parsed.append((label.split("(")[0].strip(), signed, float(price)))
        # Both directions share an absolute line (home -0.5 and home +0.5).
        # Pair a selection only with the opposite sign on the other team.
        for index, (name_a, sign_a, price_a) in enumerate(parsed):
            for name_b, sign_b, price_b in parsed[index + 1:]:
                if name_a == name_b or abs(sign_a + sign_b) > 0.001:
                    continue
                pairs.append((
                    abs(sign_a),
                    price_a,
                    price_b,
                    (name_a, sign_a, price_a, name_b, sign_b, price_b),
                ))
        if pairs:
            break
    chosen = pick_balanced(pairs)
    if not chosen:
        return None
    line, _a, _b, payload = chosen
    name_a, sign_a, price_a, name_b, sign_b, price_b = payload
    # Keep home/away order from the fixture when the labels match those teams.
    ordered = [(name_a, sign_a, price_a), (name_b, sign_b, price_b)]
    by_name = {name: (sign, price) for name, sign, price in ordered}
    if teams[0] in by_name and teams[1] in by_name:
        sign_a, price_a = by_name[teams[0]]
        sign_b, price_b = by_name[teams[1]]
        name_a, name_b = teams
    return {
        "line": line,
        name_a: {"handicap": sign_a, "odds": format_price(price_a)},
        name_b: {"handicap": sign_b, "odds": format_price(price_b)},
    }


def _match_from_full(event: dict, league: str, region: str | None) -> dict | None:
    teams = _split_teams(event.get("matchName") or "")
    if not teams:
        return None
    grouped = {}
    for odd in event.get("odds") or []:
        grouped.setdefault(odd.get("marketName") or "", []).append(odd)
    winner = _winner_from(grouped, teams)
    if not winner or any(value is None for value in winner.values()):
        return None
    markets = {"winner": winner}
    totals = _totals_from(grouped)
    if totals and totals.get("over") and totals.get("under"):
        markets["totals"] = totals
    handicap = _handicap_from(grouped, teams)
    if handicap:
        markets["handicap"] = handicap
    return {
        "event_id": str(event.get("eventId") or ""),
        "event_url": None,
        "region": region,
        "league": league,
        "kickoff_time": event.get("utcDate") or "",
        "teams": teams,
        "markets": markets,
    }


def _match_from_list(event: dict, league: str, region: str | None) -> dict | None:
    """Winner-only row from the list feed, used when the full event call fails."""
    fixture = event.get("fixture") or {}
    teams = _split_teams(fixture.get("event_name") or "")
    if not teams:
        return None
    markets = {}
    for market in event.get("markets") or []:
        if market.get("name") != "Τελικό Αποτέλεσμα":
            continue
        rows = [odd for odd in market.get("odds") or [] if _active(odd)]
        by_code = {(odd.get("metadata") or {}).get("name"): odd for odd in rows}
        if "1" in by_code and "X" in by_code and "2" in by_code:
            markets["winner"] = {
                teams[0]: format_price(by_code["1"].get("price")),
                "Draw": format_price(by_code["X"].get("price")),
                teams[1]: format_price(by_code["2"].get("price")),
            }
        elif "1" in by_code and "2" in by_code:
            markets["winner"] = {
                teams[0]: format_price(by_code["1"].get("price")),
                teams[1]: format_price(by_code["2"].get("price")),
            }
    winner = markets.get("winner")
    if not winner or any(value is None for value in winner.values()):
        return None
    return {
        "event_id": str(event.get("event_id") or ""),
        "event_url": None,
        "region": region,
        "league": league,
        "kickoff_time": fixture.get("utc_date") or "",
        "teams": teams,
        "markets": markets,
    }


def fetch_competition(competition: str) -> list[dict]:
    """Prematch matches for one competition. Raises on transport errors. [] means nothing listed."""
    spec = TOURNAMENTS.get(competition)
    if spec is None:
        return []
    tournament_ids, league, region = spec
    listed = []
    seen = set()
    for tournament_id in tournament_ids:
        rows = _list_events([tournament_id])
        if not rows:
            continue
        if competition in FIRST_LISTED_PHASE:
            listed = rows
            break
        for row in rows:
            event_id = row.get("event_id")
            if event_id in seen:
                continue
            seen.add(event_id)
            listed.append(row)
    if not listed:
        return []

    matches = []
    failures = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(_full_event, event["event_id"]): event for event in listed}
        for future in as_completed(futures):
            summary = futures[future]
            try:
                full = future.result()
            except Exception:
                full = None
                failures += 1
            parsed = _match_from_full(full, league, region) if full else None
            if parsed is None:
                parsed = _match_from_list(summary, league, region)
            if parsed is not None:
                matches.append(parsed)
    if failures:
        print(f"[Superbet] Full-event feed failed for {failures} match(es); used the list price where needed")
    return matches
