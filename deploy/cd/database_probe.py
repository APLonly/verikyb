"""Read a dedicated synthetic account through the private API, without logging its data."""

import argparse
import http.client
import json
import re
from pathlib import Path
from urllib.parse import urlsplit


def require(condition, message):
    if not condition:
        raise ValueError(message)


def endpoint(target, domain, local):
    parsed = urlsplit(target)
    require(not parsed.username and not parsed.password and not parsed.query and not parsed.fragment and parsed.path in ("", "/health"), "Unexpected probe URL.")
    if local:
        require(parsed.scheme == "http" and parsed.netloc == "api:8000", "Local probe must use the isolated Compose API.")
        return http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    require(
        re.fullmatch(r"[a-z0-9-]+\.centralindia\.azurecontainerapps\.io", domain or "") and parsed.scheme == "https" and parsed.netloc == parsed.hostname and re.fullmatch(r"verikyb-(?:dev|qa)--[a-z0-9-]+\.(?:internal\.)?" + re.escape(domain), parsed.hostname or ""),
        "Private revision FQDN or environment domain differs.",
    )
    return http.client.HTTPSConnection(parsed.hostname, timeout=5)


def request(target, domain, local, path, token=None, expected=200):
    connection = endpoint(target, domain, local)
    try:
        headers = {"Accept": "application/json"}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        require(response.status == expected, "Unexpected private API status.")
        body = response.read(64 * 1024 + 1)
        require(len(body) <= 64 * 1024, "Private API response exceeded bound.")
        return json.loads(body) if expected == 200 else None
    finally:
        connection.close()


def verify(target, domain, username, token, *, local=False):
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", username), "Unexpected synthetic account identifier.")
    require(isinstance(token, str) and 16 <= len(token) <= 512 and token.isascii() and not any(c.isspace() for c in token), "Invalid mounted authentication reference.")
    health = request(target, domain, local, "/health")
    require(isinstance(health, dict) and health.get("status") == "ok", "Private API health failed.")
    path = "/auth/accounts/" + username
    request(target, domain, local, path, expected=401)
    account = request(target, domain, local, path, token)
    require(isinstance(account, dict) and account.get("username") == username and account.get("active") is True, "Expected active synthetic database account was not read.")
    return {"status": "succeeded", "scope": "local-synthetic" if local else "private-revision", "healthVerified": True, "authenticationRequired": True, "databaseReadVerified": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True)
    parser.add_argument("--environment-domain")
    parser.add_argument("--synthetic-account", required=True)
    parser.add_argument("--token-file", required=True, type=Path)
    parser.add_argument("--local-compose", action="store_true")
    args = parser.parse_args()
    require(args.token_file.is_file() and args.token_file.stat().st_size <= 1024, "Mounted API authentication reference is unavailable.")
    print(json.dumps(verify(args.target, args.environment_domain, args.synthetic_account, args.token_file.read_text().strip(), local=args.local_compose)))


if __name__ == "__main__":
    try:
        main()
    except OSError, http.client.HTTPException, ValueError, TypeError, KeyError:
        raise SystemExit("Private database-backed read failed; no success evidence produced.") from None
