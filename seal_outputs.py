"""Encrypts the job result and the odds files before they are uploaded."""

import io
import os
import sys
import zipfile

from lib.odds_crypto import encrypt


def _seal_result():
    path = os.path.join("output", "result.json")
    if not os.path.exists(path):
        print("[seal] No result file to encrypt.")
        return
    with open(path, "rb") as handle:
        sealed = encrypt(handle.read())
    with open(os.path.join("output", "result.bin"), "wb") as handle:
        handle.write(sealed)
    os.remove(path)


def _seal_odds():
    folder = "Databases"
    names = [
        name for name in os.listdir(folder)
        if name.endswith(".json")
    ] if os.path.isdir(folder) else []
    if not names:
        print("[seal] No odds files to encrypt.")
        return
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in names:
            archive.write(os.path.join(folder, name), arcname=name)
    os.makedirs("output", exist_ok=True)
    with open(os.path.join("output", "odds.bin"), "wb") as handle:
        handle.write(encrypt(buffer.getvalue()))
    print(f"[seal] Encrypted {len(names)} odds file(s).")


def main():
    _seal_result()
    _seal_odds()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"[seal] {exc}", file=sys.stderr)
        sys.exit(1)
