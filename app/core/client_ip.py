"""Client IP resolution that trusts X-Forwarded-For only from known proxies."""

import ipaddress
from functools import lru_cache

from starlette.requests import Request

from app.core.config import settings

Network = ipaddress.IPv4Network | ipaddress.IPv6Network


@lru_cache(maxsize=8)
def _networks(entries: tuple[str, ...]) -> tuple[Network, ...]:
    return tuple(ipaddress.ip_network(entry.strip(), strict=False) for entry in entries if entry.strip())


def _parse(value: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not value:
        return None
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def client_ip(request: Request, trusted_proxies: list[str] | None = None) -> str | None:
    """The address that connected to the first proxy we trust.

    Walks X-Forwarded-For from the right, skipping trusted proxies, and stops
    at the first untrusted hop. Without a trusted peer the header is ignored,
    so clients cannot spoof their address.
    """
    trusted = _networks(tuple(settings.TRUSTED_PROXIES if trusted_proxies is None else trusted_proxies))
    peer = _parse(request.client.host if request.client else None)
    if peer is None:
        return None

    def is_trusted(address) -> bool:
        return any(address in network for network in trusted)

    if not trusted or not is_trusted(peer):
        return str(peer)
    hops = [part for part in request.headers.get("x-forwarded-for", "").split(",") if part.strip()]
    for hop in reversed(hops):
        address = _parse(hop)
        if address is None:
            break
        if not is_trusted(address):
            return str(address)
    return str(peer)
