"""Links come from forum posts, so treat them as hostile: public web addresses only."""

import ipaddress
import socket
from urllib.parse import urljoin, urlparse

from automation.core.base import DownloadError


def is_public(url: str) -> bool:
    parts = urlparse(url)
    if parts.scheme in ("blob", "data"):  # generated inside the page, no network request
        return True
    if parts.scheme not in ("http", "https", "ws", "wss") or not parts.hostname:
        return False
    try:
        found = socket.getaddrinfo(parts.hostname, None)
        return bool(found) and all(ipaddress.ip_address(f[4][0].split("%")[0]).is_global for f in found)
    except (OSError, ValueError):
        return False


def require_public(url: str) -> str:
    if not is_public(url):
        raise DownloadError(f"blocked non-public address: {url}")
    return url


def guard(context) -> None:
    """Abort browser requests to local or private addresses."""
    context.route("**/*", lambda route: route.continue_() if is_public(route.request.url) else route.abort())


def follow(get, url: str, status_of, max_hops: int = 5):
    """GET with redirects followed by hand so every hop is checked. `get` must not follow them."""
    for _ in range(max_hops + 1):
        response = get(require_public(url))
        if status_of(response) not in (301, 302, 303, 307, 308):
            return response
        headers = {k.lower(): v for k, v in response.headers.items()}
        url = urljoin(url, headers.get("location", ""))
    raise DownloadError("too many redirects")
