import ipaddress
import re
from urllib.parse import urlsplit


def reported_fetch_domain(tool_call):
    if tool_call.get("kind") != "fetch":
        return None
    raw = tool_call.get("rawInput")
    origin = tool_call.get("originToolCall")
    if (
            not isinstance(raw, dict) or not isinstance(origin, dict)
            or origin.get("kind") != "fetch" or "nonReadKind" in origin
            or not isinstance(origin.get("rawInput"), dict)
    ):
        return None
    url = raw.get("url")
    if (
            not isinstance(url, str) or not url
            or origin["rawInput"].get("url") != url
            or "\\" in url or any(character.isspace() or ord(character) < 32 for character in url)
    ):
        return None
    try:
        parsed = urlsplit(url)
        if (
                parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or (parsed.port is not None and parsed.port == 0)
        ):
            return None
        host = parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower()
        try:
            return str(ipaddress.ip_address(host))
        except ValueError:
            if len(host) > 253 or not all(
                    re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                    for label in host.split(".")
            ):
                return None
        return host
    except (ValueError, UnicodeError):
        return None


def matching_fetch_domain(tool_call, domains):
    domain = reported_fetch_domain(tool_call)
    return domain if isinstance(domains, list) and domain in domains else None
