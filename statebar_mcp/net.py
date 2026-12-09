"""Stdlib-only outbound HTTP transport helpers.

Internal, loopback, RFC1918, link-local, and single-label container hosts
bypass host ``HTTP_PROXY`` / ``HTTPS_PROXY`` so local webhooks and local model
gateways are not hijacked by a system proxy. HTTP redirects are blocked by
default to prevent Bearer tokens from leaking on 301/302/307/308 responses.
"""

from __future__ import annotations

import ipaddress
import urllib.error
import urllib.parse
import urllib.request
from typing import Tuple, Union

_RFC1918_NETWORKS: Tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)
_IPV6_ULA_NETWORK = ipaddress.IPv6Network("fc00::/7")


def is_internal_bypass_host(hostname: str) -> bool:
    """Return True if *hostname* should bypass system HTTP(S)_PROXY settings."""
    if not isinstance(hostname, str):
        return False
    host = hostname.strip()
    if not host:
        return False
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1].strip()
    zone_stripped = host.split("%", 1)[0]
    lowered = zone_stripped.rstrip(".").lower()
    if not lowered:
        return False

    ip: Union[ipaddress.IPv4Address, ipaddress.IPv6Address, None] = None
    try:
        ip = ipaddress.ip_address(lowered)
    except ValueError:
        ip = None

    if ip is not None:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if isinstance(ip, ipaddress.IPv4Address):
            return (
                ip.is_loopback
                or ip.is_link_local
                or any(ip in net for net in _RFC1918_NETWORKS)
            )
        return ip.is_loopback or ip.is_link_local or ip in _IPV6_ULA_NETWORK

    if lowered in ("localhost", "host.docker.internal"):
        return True
    if lowered.endswith(".localhost") or lowered.endswith(".local"):
        return True
    if "." not in lowered:
        return True
    return False


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject HTTP 3xx redirects so Bearer credentials cannot leak."""

    def http_error_302(self, req, fp, code, msg, headers):
        location = headers.get("Location", "") if headers else ""
        detail = f"HTTP redirect ({code}) blocked"
        if location:
            detail += f" -> {location}"
        raise urllib.error.HTTPError(req.full_url, code, detail, headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def build_url_opener(
    url: str, *, allow_redirects: bool = False
) -> urllib.request.OpenerDirector:
    """Build a urllib opener with internal proxy bypass and optional redirect blocking."""
    parsed = urllib.parse.urlparse(url or "")
    hostname = parsed.hostname or ""
    handlers = []
    if is_internal_bypass_host(hostname):
        handlers.append(urllib.request.ProxyHandler({}))
    if not allow_redirects:
        handlers.append(_NoRedirectHandler())
    return urllib.request.build_opener(*handlers)
