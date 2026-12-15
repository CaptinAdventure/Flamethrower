"""Call the local Flamethrower API with curl for one explicitly selected project."""

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

METHODS = ("GET", "POST", "PATCH", "DELETE")


def read_record(project):
    storage = project / ".flamethrower"
    connection_file = os.environ.get("FLAMETHROWER_API_CONNECTION")
    path = Path(connection_file) if connection_file else storage / "server.json"
    if connection_file and not path.is_absolute():
        raise ValueError("Worker connection file must be an absolute path.")
    if storage.is_symlink() or path.is_symlink():
        raise ValueError("Refusing symlinked project storage or runtime record.")
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ValueError("No runtime record for this project; start Flamethrower for it.") from error
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("Invalid runtime record.") from error
    if (
            not isinstance(record, dict)
            or set(record) != {"application", "pid", "port", "token"}
            or record["application"] != "flamethrower"
            or type(record["pid"]) is not int or record["pid"] <= 0
            or type(record["port"]) is not int or not 1 <= record["port"] <= 65535
            or not isinstance(record["token"], str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{32,}", record["token"])
    ):
        raise ValueError("Invalid runtime record; start or restart Flamethrower for this project.")
    return record


def curl_json(port, method, endpoint, payload=None, token=None, *, max_response_bytes=4_000_000):
    config = [
        f"url = {json.dumps(f'http://127.0.0.1:{port}{endpoint}')}",
        f"request = {json.dumps(method)}",
        'header = "Content-Type: application/json"',
    ]
    if payload is not None:
        config.append(f"data-binary = {json.dumps(json.dumps(payload, ensure_ascii=True, separators=(',', ':')))}")
    if token is not None:
        config.append(f"header = {json.dumps('Authorization: Bearer ' + token)}")
    try:
        result = subprocess.run(
            ["curl", "-q", "--noproxy", "*", "--silent", "--show-error", "--max-time", "10",
             "--config", "-", "--write-out", "\n%{http_code}"],
            input=("\n".join(config) + "\n").encode("ascii"), capture_output=True, timeout=15, check=False,
        )
    except FileNotFoundError as error:
        raise ValueError("curl is not installed or is not on PATH.") from error
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError("Cannot reach Flamethrower; the request outcome may be unknown.") from error
    if result.returncode:
        raise ValueError("curl could not reach Flamethrower; the request outcome may be unknown.")
    body, separator, status = result.stdout.rpartition(b"\n")
    if not separator or len(body) > max_response_bytes or not re.fullmatch(rb"[0-9]{3}", status):
        raise ValueError("Invalid or oversized response; the request outcome may be unknown.")
    try:
        response = json.loads(body)
    except (ValueError, UnicodeError) as error:
        raise ValueError("Invalid JSON response; the request outcome may be unknown.") from error
    code = int(status)
    if not 200 <= code < 300:
        message = response.get("error", "Request failed.") if isinstance(response, dict) else "Request failed."
        details = response.get("fields") if isinstance(response, dict) else None
        if details:
            message += f" Details: {json.dumps(details, ensure_ascii=False)}"
        if code >= 500:
            message += " The request outcome may be unknown."
        raise ValueError(f"Flamethrower HTTP {code}: {message}")
    return response


def call(project, method, endpoint, payload=None):
    project = Path(project).expanduser().resolve()
    if not project.is_dir():
        raise ValueError(f"Project directory does not exist: {project}")
    if method not in METHODS or not endpoint.startswith("/api/") or any(ord(char) < 32 or ord(char) == 127 for char in endpoint):
        raise ValueError("Expected a supported method and a relative /api/ path.")
    parts = urlsplit(endpoint)
    decoded_path = unquote(parts.path)
    if (
            parts.scheme or parts.netloc or parts.fragment or not decoded_path.startswith("/api/")
            or any(segment in (".", "..") for segment in decoded_path.split("/"))
    ):
        raise ValueError("Expected a relative /api/ path without a fragment or traversal.")
    endpoint = quote(parts.path, safe="/%:@-._~")
    if parts.query:
        endpoint += "?" + quote(parts.query, safe="=&%+;:@,-._~")
    if method in ("POST", "PATCH") and not isinstance(payload, dict):
        raise ValueError("POST and PATCH require a JSON object.")
    if method in ("GET", "DELETE") and payload is not None:
        raise ValueError("GET and DELETE do not accept a request body.")
    if payload is not None and len(json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")) > 65536:
        raise ValueError("Request body is too large.")
    record = read_record(project)
    challenge = secrets.token_urlsafe(24)
    health = curl_json(record["port"], "POST", "/api/health/", {"challenge": challenge})
    expected = hmac.new(
        record["token"].encode("ascii"),
        f"{record['pid']}:{challenge}:{os.path.normcase(str(project))}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if (
            not isinstance(health, dict) or health.get("pid") != record["pid"]
            or not isinstance(health.get("project_proof"), str)
            or not hmac.compare_digest(health["project_proof"].encode("utf-8"), expected.encode("ascii"))
    ):
        raise ValueError("The server does not match this project and runtime record; restart Flamethrower for this project.")
    max_response_bytes = (
        8 * 1024 * 1024
        if method == "GET" and re.fullmatch(r"/api/tasks/[1-9][0-9]*/attachments/[1-9][0-9]*/", parts.path)
        else 4_000_000
    )
    return curl_json(
        record["port"], method, endpoint, payload, record["token"],
        max_response_bytes=max_response_bytes,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True, help="Exact project directory opened in Flamethrower")
    parser.add_argument("method", choices=METHODS)
    parser.add_argument("endpoint", help="Relative /api/ path, optionally with a URL-encoded query")
    args = parser.parse_args()
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8-sig")) if args.method in ("POST", "PATCH") else None
        project = Path(args.project).expanduser().resolve()
        print(f"Flamethrower project: {project}", file=sys.stderr)
        result = call(project, args.method, args.endpoint, payload)
    except (OSError, ValueError, RecursionError) as error:
        parser.exit(1, f"Flamethrower API error: {error}\n")
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
