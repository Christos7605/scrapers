"""Downloads the newest encrypted odds archive from a previous Actions run."""

import io
import os
import sys
import zipfile

from lib.github_fetch import API, github_bytes, github_json
from lib.odds_crypto import decrypt, read_named


def main():
    token = os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not token or not repo:
        print("[restore] No GitHub token, starting with an empty odds folder.")
        return 0

    listing = github_json(f"{API}/repos/{repo}/actions/artifacts?per_page=100", token)
    candidates = [
        item for item in listing.get("artifacts", [])
        if item.get("name") == "odds-db" and not item.get("expired")
    ]
    if not candidates:
        print("[restore] No previous odds archive. A score-only run has nothing to read yet.")
        return 0

    newest = max(candidates, key=lambda item: item.get("created_at") or "")
    outer = zipfile.ZipFile(io.BytesIO(github_bytes(newest["archive_download_url"], token)))
    sealed = read_named(outer, "odds.bin")
    inner = zipfile.ZipFile(io.BytesIO(decrypt(sealed)))
    os.makedirs("Databases", exist_ok=True)
    count = 0
    for name in inner.namelist():
        if name.endswith(".json") and "/" not in name and "\\" not in name:
            with open(os.path.join("Databases", name), "wb") as handle:
                handle.write(inner.read(name))
            count += 1
    print(f"[restore] Restored {count} odds file(s) from the previous run.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"[restore] Could not read the previous odds archive: {exc}")
        sys.exit(0)
