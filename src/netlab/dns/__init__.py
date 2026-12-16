"""DNS over UDP: a caching forwarder, and a small authoritative zone to forward to."""

from .client import DNSError, resolve
from .codec import Message, Question, RCode, Record, RType
from .server import Cache, Forwarder, Zone, ZoneServer

__all__ = [
    "Cache",
    "DNSError",
    "Forwarder",
    "Message",
    "Question",
    "RCode",
    "RType",
    "Record",
    "Zone",
    "ZoneServer",
    "resolve",
]
