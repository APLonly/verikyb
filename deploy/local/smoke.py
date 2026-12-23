"""Run inside the local UI service. Never print credentials or application responses."""

import argparse
import json
import re
from http.client import HTTPConnection
from pathlib import Path


def check(host: str, port: int, path: str, expected: int = 200, *, authenticated: bool = False) -> bytes:
    headers = {}
    if authenticated:
        headers["Authorization"] = "Bearer " + Path("/keys/api/value").read_text()
    connection = HTTPConnection(host, port, timeout=4)
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        if response.status != expected:
            raise SystemExit(f"Unexpected HTTP {response.status} at {path}.")
        limit = 2 * 1024 * 1024 if path == "/openapi.json" else 256 * 1024
        payload = response.read(limit + 1)
        if len(payload) > limit:
            raise SystemExit(f"Response too large at {path}.")
        return payload
    finally:
        connection.close()


def check_session(username: str) -> None:
    import httpx

    def csrf(page: httpx.Response) -> str:
        token = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
        if page.status_code != 200 or not token:
            raise SystemExit("CSRF form unavailable.")
        return token[1]

    with httpx.Client(base_url="http://127.0.0.1:5000", timeout=5, trust_env=False, follow_redirects=False) as browser:
        login = browser.get("/login")
        if browser.post("/login", data={"user_id": username}).status_code != 400:
            raise SystemExit("Login did not enforce CSRF protection.")
        signed_in = browser.post("/login", data={"user_id": username, "csrf_token": csrf(login)})
        home = browser.get("/")
        if signed_in.status_code != 302 or signed_in.headers.get("location") != "/" or 'action="/logout"' not in home.text:
            raise SystemExit("Demo login did not establish a session.")
        signed_out = browser.post("/logout", data={"csrf_token": csrf(home)})
        public = browser.get("/")
        if signed_out.status_code != 302 or public.status_code != 200 or 'action="/logout"' in public.text:
            raise SystemExit("Demo logout did not clear the session.")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ui-only", action="store_true")
    args = parser.parse_args()
    if json.loads(check("127.0.0.1", 5000, "/health")).get("status") != "ok":
        raise SystemExit("Unexpected UI readiness result.")
    if json.loads(check("api", 8000, "/health")).get("status") != "ok":
        raise SystemExit("Unexpected API readiness result.")
    check("127.0.0.1", 5000, "/")
    if b'name="user_id"' not in check("127.0.0.1", 5000, "/login"):
        raise SystemExit("The UI did not load the demo accounts through the authenticated API.")
    if args.ui_only:
        return
    if not check("127.0.0.1", 5000, "/static/verikyb.css").strip():
        raise SystemExit("The UI stylesheet is empty.")
    check("api", 8000, "/auth/demo-accounts", 401)
    check("api", 8000, "/docs", 401)
    check("api", 8000, "/openapi.json", 401)
    if b"swagger-ui" not in check("api", 8000, "/docs", authenticated=True):
        raise SystemExit("Authenticated Swagger check failed.")
    schema = json.loads(check("api", 8000, "/openapi.json", authenticated=True))
    if not schema.get("openapi") or "/health" not in schema.get("paths", {}):
        raise SystemExit("Authenticated OpenAPI check failed.")
    accounts = json.loads(check("api", 8000, "/auth/demo-accounts", authenticated=True))
    if not isinstance(accounts, list) or not accounts:
        raise SystemExit("Expected synthetic accounts from the migrated PostgreSQL database.")
    for account in accounts:
        if not (isinstance(account, dict) and account.get("active") is True and account.get("is_demo") is True):
            raise SystemExit("Expected active demo accounts only.")
        if not isinstance(account.get("username"), str) or not account["username"].strip():
            raise SystemExit("Expected a username for each demo account.")
    check_session(accounts[0]["username"])
    # Emit the existing CI contract only after all status, payload and access checks pass.
    print(json.dumps({"health": 200, "docs": 200, "openapi": 200}))


if __name__ == "__main__":
    main()
