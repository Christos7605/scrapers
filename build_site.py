"""Renders the dashboard into public/index.html for Vercel. Does not import the scrapers."""

import ast
import os

from jinja2 import Environment, FileSystemLoader

from teams_config import TEAM_ALIASES

SCRAPERS = ["stoiximan", "superbet", "novibet", "elabet"]


def _competition_keys(path):
    tree = ast.parse(open(path, encoding="utf-8").read())
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == "COMPETITION_URLS":
                return sorted(
                    key.value for key in node.value.keys
                    if isinstance(key, ast.Constant) and isinstance(key.value, str)
                )
    return []


def main():
    root = os.path.dirname(os.path.abspath(__file__))
    mapping = {}
    for name in SCRAPERS:
        path = os.path.join(root, f"{name}_scraper.py")
        mapping[name] = _competition_keys(path) if os.path.exists(path) else []

    competitions = [(key, key.replace("_", " ")) for key in sorted(TEAM_ALIASES)]
    env = Environment(loader=FileSystemLoader(os.path.join(root, "templates")), autoescape=False)
    html = env.get_template("index.html").render(
        scrapers=SCRAPERS,
        competitions=competitions,
        scraper_competitions_json=__import__("json").dumps(mapping),
        remote=True,
    )
    out_dir = os.path.join(root, "public")
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "index.html"), "w", encoding="utf-8") as handle:
        handle.write(html)
    print(f"Wrote {os.path.join(out_dir, 'index.html')}")


if __name__ == "__main__":
    main()
