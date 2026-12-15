import asyncio
import contextlib
import importlib
import io
import json
import threading

from flask import Flask, jsonify, render_template, request

from arbitrage import scan_competitions, scan_all_jsons
from shared_storage import reset_competition_file
from teams_config import TEAM_ALIASES, save_team_aliases, get_sorted_team_aliases

app = Flask(__name__)

KNOWN_SCRAPERS = ["stoiximan", "superbet", "novibet", "elabet"]

# Tracks the currently running scrape job (if any) so /api/cancel can reach
# into it from a different request thread. Guarded by a lock since Flask's
# dev server handles requests concurrently when threaded=True.
_job_lock = threading.Lock()
_current_job = {"loop": None, "task": None}


def load_scraper_module(name: str):
    module_name = f"{name.lower()}_scraper"
    try:
        return importlib.import_module(module_name)
    except ImportError:
        return None


def get_all_competitions():
    raw_keys = sorted(TEAM_ALIASES.keys())
    return [(key, key.replace("_", " ")) for key in raw_keys]


def get_scraper_competition_map():
    mapping = {}
    for name in KNOWN_SCRAPERS:
        mod = load_scraper_module(name)
        if mod is not None and hasattr(mod, "COMPETITION_URLS"):
            mapping[name] = sorted(mod.COMPETITION_URLS.keys())
        else:
            mapping[name] = []
    return mapping


def get_bookmaker_module_map():
    mapping = {}
    for name in KNOWN_SCRAPERS:
        mod = load_scraper_module(name)
        if mod is not None and hasattr(mod, "BOOKMAKER_NAME"):
            mapping[mod.BOOKMAKER_NAME] = mod
    return mapping


def attach_competition_urls(opportunities):
    bookmaker_modules = get_bookmaker_module_map()

    for opp in opportunities:
        category = opp.get("category")
        bet_lists = []
        if "bets" in opp:
            bet_lists.append(opp["bets"])
        else:
            bet_lists.append([opp.get("option1_bet"), opp.get("option2_bet")])

        for bets in bet_lists:
            for bet in bets:
                if not bet:
                    continue
                mod = bookmaker_modules.get(bet.get("bookmaker"))
                url = None
                if mod is not None and hasattr(mod, "COMPETITION_URLS"):
                    url = mod.COMPETITION_URLS.get(category)
                bet["competition_url"] = url

    return opportunities


@app.route("/")
def index():
    return render_template(
        "index.html",
        scrapers=KNOWN_SCRAPERS,
        competitions=get_all_competitions(),
        scraper_competitions_json=json.dumps(get_scraper_competition_map()),
        remote=False,
    )


@app.route("/api/scrape", methods=["POST"])
def api_scrape():
    payload = request.get_json(force=True)
    scraper_names = payload.get("scrapers", [])
    competitions = payload.get("competitions", [])
    min_delay = float(payload.get("min_delay", 8.0))
    max_delay = float(payload.get("max_delay", 20.0))

    if not scraper_names or not competitions:
        return jsonify({"error": "Select at least one scraper and one competition."}), 400

    log_buffer = io.StringIO()

    for competition in competitions:
        reset_competition_file(competition)

    async def run_all():
        modules = []
        for name in scraper_names:
            mod = load_scraper_module(name)
            if mod is None or not hasattr(mod, "run"):
                log_buffer.write(f"[app] Could not load scraper '{name}'\n")
                continue
            modules.append(mod)

        tasks = [mod.run(competitions, min_delay=min_delay, max_delay=max_delay) for mod in modules]
        await asyncio.gather(*tasks, return_exceptions=True)

    # Manually create and own the event loop (instead of asyncio.run) so we
    # can hand a reference to the running task to /api/cancel.
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    task = loop.create_task(run_all())

    with _job_lock:
        _current_job["loop"] = loop
        _current_job["task"] = task

    cancelled = False
    try:
        with contextlib.redirect_stdout(log_buffer):
            loop.run_until_complete(task)
    except asyncio.CancelledError:
        cancelled = True
        log_buffer.write("\n[app] Scrape cancelled by user.\n")
    finally:
        with _job_lock:
            _current_job["loop"] = None
            _current_job["task"] = None
        loop.close()

    return jsonify({"log": log_buffer.getvalue(), "cancelled": cancelled})


@app.route("/api/cancel", methods=["POST"])
def api_cancel():
    with _job_lock:
        loop = _current_job["loop"]
        task = _current_job["task"]

    if loop is None or task is None or task.done():
        return jsonify({"cancelled": False, "message": "No scrape is currently running."})

    # task.cancel() must be scheduled on the loop's own thread, not called
    # directly from this request's thread, since the loop is running elsewhere.
    loop.call_soon_threadsafe(task.cancel)
    return jsonify({"cancelled": True, "message": "Cancellation requested."})


@app.route("/api/arbitrage", methods=["POST"])
def api_arbitrage():
    payload = request.get_json(force=True)
    competitions = payload.get("competitions", [])

    log_buffer = io.StringIO()
    with contextlib.redirect_stdout(log_buffer):
        if competitions:
            opportunities = scan_competitions(competitions)
        else:
            opportunities = scan_all_jsons()

    opportunities = attach_competition_urls(opportunities or [])

    return jsonify({"log": log_buffer.getvalue(), "opportunities": opportunities})

@app.route("/api/teams_config", methods=["GET"])
def api_get_teams_config():
    return jsonify(get_sorted_team_aliases(TEAM_ALIASES))


@app.route("/api/teams_config/competition", methods=["POST", "DELETE"])
def api_competition_handler():
    payload = request.get_json(force=True) or {}
    comp_name = payload.get("competition", "").strip()

    if not comp_name:
        return jsonify({"error": "Competition name is required."}), 400

    if request.method == "POST":
        if comp_name in TEAM_ALIASES:
            return jsonify({"error": f"Competition '{comp_name}' already exists."}), 400
        TEAM_ALIASES[comp_name] = {}
        msg = f"Competition '{comp_name}' created successfully."

    elif request.method == "DELETE":
        if comp_name not in TEAM_ALIASES:
            return jsonify({"error": f"Competition '{comp_name}' not found."}), 400
        del TEAM_ALIASES[comp_name]
        msg = f"Competition '{comp_name}' and all its keys were deleted."

    save_team_aliases()
    return jsonify({"message": msg, "config": get_sorted_team_aliases(TEAM_ALIASES)})


@app.route("/api/teams_config/key", methods=["POST", "DELETE"])
def api_key_handler():
    payload = request.get_json(force=True) or {}
    comp_name = payload.get("competition", "").strip()
    key_name = payload.get("key", "").strip()
    new_key_name = payload.get("new_key", "").strip()

    if not comp_name or comp_name not in TEAM_ALIASES:
        return jsonify({"error": "Invalid or missing competition."}), 400

    if not key_name:
        return jsonify({"error": "Key name is required."}), 400

    if request.method == "POST":
        if new_key_name and new_key_name != key_name:
            if new_key_name in TEAM_ALIASES[comp_name]:
                return jsonify({"error": f"Key '{new_key_name}' already exists in '{comp_name}'."}), 400
            existing_aliases = TEAM_ALIASES[comp_name].pop(key_name, [])
            TEAM_ALIASES[comp_name][new_key_name] = existing_aliases
            msg = f"Key '{key_name}' renamed to '{new_key_name}'."
        else:
            if key_name not in TEAM_ALIASES[comp_name]:
                TEAM_ALIASES[comp_name][key_name] = [key_name]
                msg = f"Key '{key_name}' added to '{comp_name}'."
            else:
                msg = f"Key '{key_name}' updated."

    elif request.method == "DELETE":
        if key_name not in TEAM_ALIASES[comp_name]:
            return jsonify({"error": f"Key '{key_name}' not found in '{comp_name}'."}), 400
        del TEAM_ALIASES[comp_name][key_name]
        msg = f"Key '{key_name}' and all its values were deleted from '{comp_name}'."

    save_team_aliases()
    return jsonify({"message": msg, "config": get_sorted_team_aliases(TEAM_ALIASES)})


@app.route("/api/teams_config/values", methods=["POST"])
def api_add_values():
    payload = request.get_json(force=True) or {}
    comp_name = payload.get("competition", "").strip()
    key_name = payload.get("key", "").strip()
    new_values = payload.get("values", [])

    if isinstance(new_values, str):
        new_values = [v.strip() for v in new_values.split(",") if v.strip()]

    if not comp_name or comp_name not in TEAM_ALIASES:
        return jsonify({"error": "Invalid or missing competition."}), 400

    if not key_name or key_name not in TEAM_ALIASES[comp_name]:
        return jsonify({"error": f"Key '{key_name}' not found in competition '{comp_name}'."}), 400

    current_aliases = TEAM_ALIASES[comp_name][key_name]
    added = []
    duplicates = []

    for val in new_values:
        val_clean = val.strip()
        if val_clean:
            if val_clean in current_aliases:
                duplicates.append(val_clean)
            else:
                current_aliases.append(val_clean)
                added.append(val_clean)

    if not added and duplicates:
        return jsonify({"error": f"Value(s) already exist: {', '.join(duplicates)}"}), 400

    save_team_aliases()
    msg = f"Added {len(added)} new alias(es) to '{key_name}'."
    if duplicates:
        msg += f" (Skipped existing duplicates: {', '.join(duplicates)})"

    return jsonify({
        "message": msg,
        "added": added,
        "config": get_sorted_team_aliases(TEAM_ALIASES)
    })


if __name__ == "__main__":
    # threaded=True is required so /api/cancel can be handled while
    # /api/scrape is still blocking its own request thread.
    app.run(debug=True, port=5000, threaded=True)