import os

from cryptography.fernet import Fernet, InvalidToken


def _fernet():
    key = os.environ.get("ODDS_KEY", "").strip().encode()
    if not key:
        raise RuntimeError("ODDS_KEY is not set")
    return Fernet(key)


def encrypt(data: bytes) -> bytes:
    return _fernet().encrypt(data)


def decrypt(data: bytes) -> bytes:
    try:
        return _fernet().decrypt(data)
    except InvalidToken as exc:
        raise RuntimeError("ODDS_KEY does not match the key that wrote this file") from exc


def read_named(archive, filename):
    names = archive.namelist()
    if filename in names:
        return archive.read(filename)
    tail = "/" + filename
    matches = [name for name in names if name.endswith(tail)]
    if len(matches) != 1:
        raise KeyError(filename)
    return archive.read(matches[0])
