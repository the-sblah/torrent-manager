"""Announce-host helpers.

Announce URLs contain the tracker passkey, so only the host ever leaves
:func:`host_from_announce` — nothing here returns a whole URL.
"""

from __future__ import annotations

import ipaddress
from functools import lru_cache
from urllib.parse import urlsplit

from publicsuffixlist import PublicSuffixList

__all__ = [
    "host_from_announce",
    "is_unregistered",
    "normalise_host",
    "registrable_domain",
]


@lru_cache(maxsize=1)
def _psl() -> PublicSuffixList:
    """The bundled Public Suffix List.

    Loaded once and cached: it parses a few thousand rules, and attribution
    calls this per announce entry.
    """
    return PublicSuffixList()


def normalise_host(host: str) -> str:
    """Lowercase a hostname and strip any port."""
    host = host.strip().lower()
    if not host:
        return ""
    # An IPv6 literal keeps its colons inside brackets, so only a colon
    # after the closing bracket (or in a bare host) is a port separator.
    index = host.rfind(":")
    if index > 0 and "]" not in host[index:]:
        host = host[:index]
    return host.strip("[]")


def host_from_announce(announce: str) -> str:
    """Extract the host from an announce URL."""
    try:
        parts = urlsplit(announce.strip())
    except ValueError:
        return ""
    if not parts.hostname:
        return ""
    return normalise_host(parts.hostname)


def registrable_domain(host: str) -> str:
    """The eTLD+1 of a host.

    This is what lets ``announce.example.org`` match a tracker Prowlarr
    knows as ``example.org``.

    An IP address has no registrable domain and returns "". The list would
    otherwise happily reduce ``192.168.1.5`` to ``1.5``, which would make
    every tracker on that subnet look like the same site.
    """
    host = normalise_host(host)
    if not host:
        return ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return ""
    return _psl().privatesuffix(host) or ""


#: The usual ways tracker software says a torrent is gone. The matched
#: message is always shown verbatim next to the flag, because this
#: heuristic can be wrong.
UNREGISTERED_PHRASES = (
    "unregistered torrent",
    "torrent not registered",
    "not registered with this tracker",
    "torrent not found",
    "unknown torrent",
    "info hash not found",
    "torrent has been deleted",
    "torrent removed",
    "torrent is not authorized",
    "torrent not authorized for use on this tracker",
)


def is_unregistered(message: str) -> bool:
    """Whether a tracker message means the torrent is dead on that tracker."""
    text = message.strip().lower()
    if not text:
        return False
    return any(phrase in text for phrase in UNREGISTERED_PHRASES)
