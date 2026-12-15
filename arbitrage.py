import glob
import json
import os
import itertools

DB_FOLDER = "./Databases"
MAX_VALID_ODDS = 10000.0  # Filters out corrupted data (e.g., scores parsed as odds)


def to_float(odds_str):
    try:
        val = float(odds_str)
        return val if 1.0 < val <= MAX_VALID_ODDS else None
    except (TypeError, ValueError):
        return None


def calculate_2way_arb(bk1, oa, label1, bk2, ob, label2, match_key, market):
    """Calculates stake distribution and profit percentage between two distinct bookmakers."""
    implied_prob = (1 / oa) + (1 / ob)
    if implied_prob >= 1.0:
        return None

    total_stake = 100.0
    stake_1 = (1 / oa) / implied_prob * total_stake
    stake_2 = (1 / ob) / implied_prob * total_stake
    profit_pct = (1 / implied_prob - 1) * 100

    return {
        "match": match_key,
        "market": market,
        "option1_bet": {
            "label": label1,
            "bookmaker": bk1,
            "odds": oa,
            "stake": round(stake_1, 2),
        },
        "option2_bet": {
            "label": label2,
            "bookmaker": bk2,
            "odds": ob,
            "stake": round(stake_2, 2),
        },
        "profit_pct": round(profit_pct, 2),
    }

def calculate_3way_arb(bets):
    """bets: list of exactly 3 dicts {'bookmaker', 'odds', 'label'} — one per outcome,
    each potentially from a different bookmaker (best-odds-per-outcome combo)."""
    implied_prob = sum(1 / b["odds"] for b in bets)
    if implied_prob >= 1.0:
        return None

    total_stake = 100.0
    profit_pct = (1 / implied_prob - 1) * 100

    result_bets = [
        {
            "label": b["label"],
            "bookmaker": b["bookmaker"],
            "odds": b["odds"],
            "stake": round((1 / b["odds"]) / implied_prob * total_stake, 2),
        }
        for b in bets
    ]

    return {"bets": result_bets, "profit_pct": round(profit_pct, 2)}


def find_arbitrage(match_key, match_data):
    """Scans all pairwise bookmaker combinations for every market in a match."""
    bookmakers = match_data.get("bookmakers", {})
    if not bookmakers:
        return []

    teams = match_data.get("teams", [])
    if len(teams) != 2:
        return []

    team_a, team_b = teams[0], teams[1]
    opportunities = []
    bk_names = list(bookmakers.keys())

    # -------------------------------------------------------------
    # 1. WINNER MARKET SCAN
    # -------------------------------------------------------------
    has_draw = any(
        "Draw" in bookmakers[bk].get("markets", {}).get("winner", {})
        for bk in bk_names
    )
    if has_draw:
        # 3-way (1X2) market: check EVERY combination of bookmakers
        # (one bookmaker per outcome) and report each one that is an arb,
        # not only the best-odds combo -- so alternatives stay visible
        # (e.g. Draw @ Stoiximan 4.19 AND Draw @ Novibet 4.15).
        outcomes = [team_a, "Draw", team_b]
        offers = {o: [] for o in outcomes}  # outcome -> [(bookmaker, odds), ...]
        for bk_name in bk_names:
            m = bookmakers[bk_name].get("markets", {}).get("winner", {})
            for o in outcomes:
                odds = to_float(m.get(o))
                if odds is not None:
                    offers[o].append((bk_name, odds))

        if all(offers[o] for o in outcomes):
            found = []
            for combo in itertools.product(*(offers[o] for o in outcomes)):
                bets = [
                    {"bookmaker": bk, "odds": odds, "label": label}
                    for label, (bk, odds) in zip(outcomes, combo)
                ]
                arb = calculate_3way_arb(bets)
                if arb:
                    arb["match"] = match_key
                    arb["market"] = "1X2 Winner"
                    arb["cross_bookmaker"] = len({b["bookmaker"] for b in bets}) >= 2
                    found.append(arb)
            # Best first within the match
            found.sort(key=lambda x: x["profit_pct"], reverse=True)
            opportunities.extend(found)
    elif len(bk_names) >= 2:
        for i in range(len(bk_names)):
            for j in range(len(bk_names)):
                if i == j:
                    continue  # Skip same bookmaker comparison

                bk1, bk2 = bk_names[i], bk_names[j]
                m1 = bookmakers[bk1].get("markets", {}).get("winner", {})
                m2 = bookmakers[bk2].get("markets", {}).get("winner", {})

                oa = to_float(m1.get(team_a))
                ob = to_float(m2.get(team_b))

                if oa and ob:
                    arb = calculate_2way_arb(
                        bk1,
                        oa,
                        team_a,
                        bk2,
                        ob,
                        team_b,
                        match_key,
                        "Moneyline Winner",
                    )
                    if arb:
                        opportunities.append(arb)

    # -------------------------------------------------------------
    # 2. HANDICAP MARKET SCAN
    # -------------------------------------------------------------
    if len(bk_names) >= 2:
        handicaps_by_line = {}
        for bk_name, bk_data in bookmakers.items():
            h_market = bk_data.get("markets", {}).get("handicap", {})
            line = h_market.get("line")
            if line is None:
                continue

            if line not in handicaps_by_line:
                handicaps_by_line[line] = {}

            t_a_data = h_market.get(team_a, {})
            t_b_data = h_market.get(team_b, {})

            oa = to_float(
                t_a_data.get("odds")
                if isinstance(t_a_data, dict)
                else t_a_data
            )
            ob = to_float(
                t_b_data.get("odds")
                if isinstance(t_b_data, dict)
                else t_b_data
            )
            lbl_a = (
                f"{team_a} ({t_a_data.get('handicap', '')})"
                if isinstance(t_a_data, dict)
                else team_a
            )
            lbl_b = (
                f"{team_b} ({t_b_data.get('handicap', '')})"
                if isinstance(t_b_data, dict)
                else team_b
            )

            handicaps_by_line[line][bk_name] = (oa, lbl_a, ob, lbl_b)

        for line, bks in handicaps_by_line.items():
            line_bks = list(bks.keys())
            for i in range(len(line_bks)):
                for j in range(len(line_bks)):
                    if i == j:
                        continue
                    bk1, bk2 = line_bks[i], line_bks[j]
                    oa, lbl_a, _, _ = bks[bk1]
                    _, _, ob, lbl_b = bks[bk2]

                    if oa and ob:
                        arb = calculate_2way_arb(
                            bk1,
                            oa,
                            lbl_a,
                            bk2,
                            ob,
                            lbl_b,
                            match_key,
                            f"Handicap ({line})",
                        )
                        if arb:
                            opportunities.append(arb)

        # -------------------------------------------------------------
        # 3. TOTALS MARKET SCAN (Over / Under)
        # -------------------------------------------------------------
        totals_by_line = {}
        for bk_name, bk_data in bookmakers.items():
            t_market = bk_data.get("markets", {}).get("totals", {})
            line = t_market.get("line")
            if line is None:
                continue

            if line not in totals_by_line:
                totals_by_line[line] = {}

            o_odds = to_float(t_market.get("over"))
            u_odds = to_float(t_market.get("under"))
            totals_by_line[line][bk_name] = (o_odds, u_odds)

        for line, bks in totals_by_line.items():
            line_bks = list(bks.keys())
            for i in range(len(line_bks)):
                for j in range(len(line_bks)):
                    if i == j:
                        continue
                    bk1, bk2 = line_bks[i], line_bks[j]
                    oa, _ = bks[bk1]
                    _, ob = bks[bk2]

                    if oa and ob:
                        arb = calculate_2way_arb(
                            bk1,
                            oa,
                            f"Over {line}",
                            bk2,
                            ob,
                            f"Under {line}",
                            match_key,
                            f"Totals ({line})",
                        )
                        if arb:
                            opportunities.append(arb)

    return opportunities


def _match_label(match_data: dict) -> str:
    """What the log and the dashboard show. The stored key keeps a date suffix."""
    teams = [team for team in (match_data.get("teams") or []) if team]
    name = f"{teams[0]} vs {teams[1]}" if len(teams) >= 2 else (teams[0] if teams else "")
    kickoff = str(match_data.get("kickoff_time") or "").strip()
    if name and kickoff:
        return f"{name}, {kickoff}"
    return name or kickoff


def _scan_files(filepaths_with_labels):
    all_opportunities = []

    for label, filepath in filepaths_with_labels:
        if not os.path.exists(filepath):
            print(f"-- No data file for '{label}' at {filepath}, skipping.")
            continue

        print(f"\n=== Scanning: {label} ({filepath}) ===")
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)

        matches = data.get("matches", {})
        print(f"Found {len(matches)} matches")

        for match_key_str, match_data in matches.items():
            results = find_arbitrage(match_key_str, match_data)
            label_text = _match_label(match_data)
            for res in results:
                res["category"] = label
                if label_text:
                    res["match"] = label_text
                all_opportunities.append(res)

    print(f"\n\n========== SUMMARY ==========")
    if not all_opportunities:
        print("No valid cross-bookmaker arbitrage opportunities found.")
        return all_opportunities

    print(f"Total arbitrage pairs found: {len(all_opportunities)}")
    for opp in all_opportunities:
        print(f"\n[{opp['category']}] {opp['match']}")
        print(f"  Market: {opp['market']}  Profit: {opp['profit_pct']}%")
        if "bets" in opp:
            for b in opp["bets"]:
                print(
                    f"   Bet {b['stake']} on \"{b['label']}\" "
                    f"@ {b['bookmaker']} (odds {b['odds']})"
                )
        else:
            print(
                f"   Bet {opp['option1_bet']['stake']} on \"{opp['option1_bet']['label']}\" "
                f"@ {opp['option1_bet']['bookmaker']} (odds {opp['option1_bet']['odds']})"
            )
            print(
                f"   Bet {opp['option2_bet']['stake']} on \"{opp['option2_bet']['label']}\" "
                f"@ {opp['option2_bet']['bookmaker']} (odds {opp['option2_bet']['odds']})"
            )

    return all_opportunities


def scan_competitions(competitions: list[str], db_folder: str = DB_FOLDER):
    """Scans specific competitions passed by daemon.py."""
    pairs = []
    for comp in competitions:
        clean_name = comp.lower().replace("_odds", "")
        path_odds = os.path.join(db_folder, f"{clean_name}_odds.json")
        path_simple = os.path.join(db_folder, f"{clean_name}.json")

        filepath = path_odds if os.path.exists(path_odds) else path_simple
        pairs.append((comp, filepath))

    return _scan_files(pairs)


def scan_all_jsons(db_folder: str = DB_FOLDER):
    """Scans all JSON files inside DB_FOLDER."""
    json_files = glob.glob(os.path.join(db_folder, "*.json"))
    if not json_files:
        print(f"No JSON files found in {db_folder}")
        return []

    pairs = []
    for fp in json_files:
        # Prefer the competition key stored inside the file itself --
        # filenames are always lowercased, so they don't reliably match
        # the original competition key's casing (e.g. "WNBA" vs "wnba_odds").
        try:
            with open(fp, "r", encoding="utf-8") as f:
                data = json.load(f)
            label = data.get("competition") or os.path.splitext(os.path.basename(fp))[0]
        except Exception:
            label = os.path.splitext(os.path.basename(fp))[0]

        pairs.append((label, fp))

    return _scan_files(pairs)


if __name__ == "__main__":
    scan_all_jsons()