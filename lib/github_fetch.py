import json
from urllib.request import HTTPRedirectHandler, Request, build_opener

API = "https://api.github.com"


class _DropAuthOnRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            redirected.remove_header("Authorization")
        return redirected


def github_bytes(url, token, data=None, method=None):
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "odds-dashboard",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method=method)
    opener = build_opener(_DropAuthOnRedirect)
    with opener.open(req, timeout=60) as response:
        return response.read()


def github_json(url, token, payload=None, method=None):
    raw = None if payload is None else json.dumps(payload).encode("utf-8")
    if method is None:
        method = "POST" if payload is not None else "GET"
    return json.loads(github_bytes(url, token, raw, method).decode("utf-8") or "null")
