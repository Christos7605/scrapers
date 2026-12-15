import argparse
import asyncio
import importlib

from arbitrage import scan_competitions
from shared_storage import reset_competition_file

def parse_args():
    parser = argparse.ArgumentParser(description="Odds scraping + arbitrage daemon")
    parser.add_argument(
        "-s", "--scrapers",
        nargs="+",
        required=True,
        help="Bookmaker scrapers to run, e.g. -s stoiximan superbet"
    )
    parser.add_argument(
        "-o", "--competitions",
        nargs="+",
        required=True,
        help="Competitions to scrape and check, e.g. -o wnba ucl"
    )
    parser.add_argument(
        "--skip-arbitrage",
        action="store_true",
        help="Only scrape, don't run arbitrage check afterwards"
    )
    parser.add_argument(
        "--min-delay",
        type=float,
        default=4.0,
        help="Minimum seconds to wait between competitions per bookmaker (default: 8)"
    )
    parser.add_argument(
        "--max-delay",
        type=float,
        default=10.0,
        help="Maximum seconds to wait between competitions per bookmaker (default: 20)"
    )
    return parser.parse_args()


def load_scraper_module(name: str):
    """
    Dynamically imports e.g. 'stoiximan' -> stoiximan_scraper.py
    Requires the module to expose an async run(competitions: list[str]) function.
    """
    module_name = f"{name.lower()}_scraper"
    try:
        return importlib.import_module(module_name)
    except ImportError as e:
        print(f"[daemon] Could not import '{module_name}': {e}")
        return None


async def run_scrapers(scraper_names: list[str], competitions: list[str], min_delay: float, max_delay: float):
    for competition in competitions:
        reset_competition_file(competition)
        
    modules = []
    for name in scraper_names:
        mod = load_scraper_module(name)
        if mod is None:
            continue
        if not hasattr(mod, "run"):
            print(f"[daemon] '{name}_scraper.py' has no run() function, skipping.")
            continue
        modules.append((name, mod))

    if not modules:
        print("[daemon] No valid scrapers loaded, aborting.")
        return

    # Run all bookmaker scrapers concurrently — each opens its own browser.
    tasks = [mod.run(competitions, min_delay=min_delay, max_delay=max_delay) for _, mod in modules]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    for (name, _), result in zip(modules, results):
        if isinstance(result, Exception):
            print(f"[daemon] Scraper '{name}' raised an exception: {result}")


def main():
    args = parse_args()

    print(f"[daemon] Scrapers: {args.scrapers}")
    print(f"[daemon] Competitions: {args.competitions}")

    asyncio.run(run_scrapers(args.scrapers, args.competitions, args.min_delay, args.max_delay))

    if not args.skip_arbitrage:
        print("\n[daemon] Running arbitrage check...")
        scan_competitions(args.competitions)
    else:
        print("[daemon] Skipping arbitrage check (--skip-arbitrage set).")


if __name__ == "__main__":
    main()