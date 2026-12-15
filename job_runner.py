"""Entry point for the GitHub Actions job. Reads the dispatch payload from the environment."""

import asyncio
import contextlib
import io
import json
import os
import sys

from app import KNOWN_SCRAPERS, attach_competition_urls, load_scraper_module
from arbitrage import scan_all_jsons, scan_competitions
from shared_storage import reset_competition_file

MODES = {"both", "scrape", "score"}


def _split(value: str) -> list[str]:
    return [part.strip() for part in (value or "").split(",") if part.strip()]


def _run() -> dict:
    mode = os.environ.get("MODE", "").strip()
    if mode not in MODES:
        raise ValueError(f"Unknown mode '{mode}'")

    scrapers = [name for name in _split(os.environ.get("SCRAPERS", "")) if name in KNOWN_SCRAPERS]
    competitions = _split(os.environ.get("COMPETITIONS", ""))
    min_delay = float(os.environ.get("MIN_DELAY") or 4)
    max_delay = float(os.environ.get("MAX_DELAY") or 10)

    log_buffer = io.StringIO()
    opportunities = None

    with contextlib.redirect_stdout(log_buffer):
        if mode in ("scrape", "both"):
            if not scrapers or not competitions:
                raise ValueError("Pick at least one bookmaker and one competition to scrape.")
            for competition in competitions:
                reset_competition_file(competition)

            async def run_all():
                modules = []
                for name in scrapers:
                    mod = load_scraper_module(name)
                    if mod is None or not hasattr(mod, "run"):
                        print(f"[job] Could not load scraper '{name}'")
                        continue
                    modules.append(mod)
                tasks = [
                    mod.run(competitions, min_delay=min_delay, max_delay=max_delay)
                    for mod in modules
                ]
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for mod, result in zip(modules, results):
                    if isinstance(result, Exception):
                        print(f"[job] {mod.BOOKMAKER_NAME} failed: {result}")

            asyncio.run(run_all())

        if mode in ("score", "both"):
            if competitions:
                opportunities = scan_competitions(competitions)
            else:
                opportunities = scan_all_jsons()
            opportunities = attach_competition_urls(opportunities or [])

    return {
        "log": log_buffer.getvalue(),
        "opportunities": opportunities,
        "cancelled": False,
        "mode": mode,
    }


def main():
    os.makedirs("output", exist_ok=True)
    try:
        result = _run()
    except Exception as exc:
        result = {"log": f"[job] {exc}\n", "opportunities": None, "cancelled": False, "mode": os.environ.get("MODE", "")}
        print(result["log"], file=sys.stderr)
    with open(os.path.join("output", "result.json"), "w", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
