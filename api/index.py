"""Starts a job, reads its result, or cancels it. The password and the GitHub token stay here."""

import hashlib
import hmac
import io
import json
import os
import re
import sys
import time
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.github_fetch import API, github_bytes, github_json
from lib.odds_crypto import decrypt, read_named

RUN_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
SCRAPERS = {"stoiximan", "superbet", "novibet", "elabet"}
MODES = {"both", "scrape", "score"}
COMPETITION = re.compile(r"^[A-Za-z0-9_]+$")
COOKIE_NAME = "odds_session"
COOKIE_MAX_AGE = 30 * 24 * 60 * 60


def _password_ok(given):
    expected = os.environ.get("SITE_PASSWORD") or ""
    if not expected or not isinstance(given, str) or not given:
        return False
    return hmac.compare_digest(given, expected)


def _sign(expiry):
    secret = os.environ.get("SITE_PASSWORD") or ""
    return hmac.new(secret.encode("utf-8"), expiry.encode("utf-8"), hashlib.sha256).hexdigest()


def _make_cookie_value():
    expiry = str(int(time.time()) + COOKIE_MAX_AGE)
    return f"{expiry}.{_sign(expiry)}"


def _cookie_token(header):
    if not isinstance(header, str):
        return ""
    for part in header.split(";"):
        name, _, value = part.strip().partition("=")
        if name == COOKIE_NAME:
            return value
    return ""


def _cookie_ok(header):
    if not (os.environ.get("SITE_PASSWORD") or ""):
        return False
    token = _cookie_token(header)
    expiry, dot, signature = token.partition(".")
    if not dot or not expiry.isdigit() or not signature:
        return False
    if int(expiry) < time.time():
        return False
    expected = _sign(expiry)
    if len(signature) != len(expected):
        return False
    return hmac.compare_digest(signature, expected)


def _cookie_header(value, max_age):
    return (
        f"{COOKIE_NAME}={value}; HttpOnly; Secure; SameSite=Lax; Path=/; Max-Age={max_age}"
    )


def _config():
    token = os.environ.get("GITHUB_DISPATCH_TOKEN") or ""
    repo = os.environ.get("GITHUB_REPOSITORY") or ""
    if "/" not in repo or not token:
        raise RuntimeError("GITHUB_REPOSITORY or GITHUB_DISPATCH_TOKEN is not set")
    return token, repo


def _clean_list(values, pattern, allowed=None):
    if not isinstance(values, list):
        return []
    cleaned = []
    for value in values:
        if not isinstance(value, str):
            continue
        item = value.strip()
        if not pattern.fullmatch(item):
            continue
        if allowed is not None and item not in allowed:
            continue
        if item not in cleaned:
            cleaned.append(item)
    return cleaned


def _delay(value, fallback):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    return min(120.0, max(1.0, number))


def _find_run(token, repo, run_id):
    listing = github_json(
        f"{API}/repos/{repo}/actions/workflows/odds.yml/runs?per_page=50",
        token,
    )
    for run in listing.get("workflow_runs", []):
        if run.get("name") == run_id:
            return run
    return None


def _read_result(token, repo, run):
    listing = github_json(f"{API}/repos/{repo}/actions/runs/{run['id']}/artifacts", token)
    match = next(
        (item for item in listing.get("artifacts", []) if item.get("name") == f"result-{run['name']}"),
        None,
    )
    if match is None or match.get("expired"):
        return None
    outer = zipfile.ZipFile(io.BytesIO(github_bytes(match["archive_download_url"], token)))
    return json.loads(decrypt(read_named(outer, "result.bin")).decode("utf-8"))


def _dispatch(body):
    mode = body.get("mode")
    if mode not in MODES:
        return 400, {"error": "Unknown job."}
    scrapers = _clean_list(body.get("scrapers"), re.compile(r"^[a-z]+$"), SCRAPERS)
    competitions = _clean_list(body.get("competitions"), COMPETITION)
    if mode in ("scrape", "both") and (not scrapers or not competitions):
        return 400, {"error": "Pick at least one bookmaker and one competition."}

    token, repo = _config()
    run_id = str(uuid.uuid4())
    github_bytes(
        f"{API}/repos/{repo}/dispatches",
        token,
        json.dumps({
            "event_type": "odds",
            "client_payload": {
                "run_id": run_id,
                "mode": mode,
                "scrapers": ",".join(scrapers),
                "competitions": ",".join(competitions),
                "min_delay": _delay(body.get("min_delay"), 4),
                "max_delay": _delay(body.get("max_delay"), 10),
            },
        }).encode("utf-8"),
        "POST",
    )
    return 200, {"run_id": run_id}


def _result(body):
    run_id = body.get("run_id") if isinstance(body.get("run_id"), str) else ""
    if not RUN_ID.fullmatch(run_id):
        return 400, {"error": "Unknown job."}
    token, repo = _config()
    run = _find_run(token, repo, run_id)
    if run is None:
        return 200, {"status": "queued", "message": "Waiting for GitHub to start the job."}

    status = run.get("status") or "queued"
    if status != "completed":
        message = "Scrape is running." if status == "in_progress" else "Waiting for the current job to finish."
        return 200, {"status": status, "message": message}

    conclusion = run.get("conclusion") or ""
    if conclusion == "cancelled":
        return 200, {"status": "cancelled", "log": "The job was cancelled.", "opportunities": None}

    try:
        saved = _read_result(token, repo, run)
    except Exception:
        saved = None
    if saved is None:
        if conclusion in ("failure", "timed_out"):
            return 200, {
                "status": "failure",
                "log": "The job failed before it could save a result.",
                "opportunities": None,
            }
        return 200, {"status": "in_progress", "message": "Saving the result..."}

    return 200, {
        "status": "completed",
        "log": saved.get("log") or "",
        "opportunities": saved.get("opportunities"),
        "mode": saved.get("mode"),
    }


def _cancel(body):
    run_id = body.get("run_id") if isinstance(body.get("run_id"), str) else ""
    if not RUN_ID.fullmatch(run_id):
        return 400, {"error": "Unknown job."}
    token, repo = _config()
    run = _find_run(token, repo, run_id)
    if run is None or run.get("status") == "completed":
        return 200, {"cancelled": False, "message": "No job is currently running."}
    github_bytes(
        f"{API}/repos/{repo}/actions/runs/{run['id']}/cancel",
        token,
        None,
        "POST",
    )
    return 200, {"cancelled": True, "message": "Cancellation requested."}


class handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except json.JSONDecodeError:
            body = {}
        if not isinstance(body, dict):
            self._send(400, {"error": "Unknown request."})
            return
        action = body.get("action")
        cookie_header = self.headers.get("Cookie")
        if action == "logout":
            self._send(200, {"signed_in": False}, "clear")
            return
        by_password = _password_ok(body.get("password"))
        by_cookie = _cookie_ok(cookie_header)
        if action == "session":
            self._send(200 if by_cookie else 401, {"signed_in": by_cookie}, "set" if by_cookie else None)
            return
        if not by_password and not by_cookie:
            self._send(401, {"error": "Wrong password."})
            return
        try:
            if action == "dispatch":
                status, payload = _dispatch(body)
            elif action == "result":
                status, payload = _result(body)
            elif action == "cancel":
                status, payload = _cancel(body)
            else:
                status, payload = 400, {"error": "Unknown request."}
        except Exception as exc:
            status, payload = 500, {"error": str(exc)}
        self._send(status, payload, "set")

    def _send(self, status, payload, cookie=None):
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        if cookie == "set":
            self.send_header("Set-Cookie", _cookie_header(_make_cookie_value(), COOKIE_MAX_AGE))
        elif cookie == "clear":
            self.send_header("Set-Cookie", _cookie_header("", 0))
        self.end_headers()
        self.wfile.write(raw)
