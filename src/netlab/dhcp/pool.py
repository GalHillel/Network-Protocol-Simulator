"""Who has which address, and until when."""

from __future__ import annotations

import ipaddress
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(slots=True)
class _Hold:
    mac: bytes
    state: str  # "offered", "bound" or "declined"
    expires: float


class LeasePool:
    """A range of addresses.

    Every method takes one lock for its whole decision, so two clients can never be
    given one address. Expired holds are collected when the pool is used, and no
    timer thread is needed.
    """

    def __init__(
        self,
        first: str = "10.77.0.100",
        last: str = "10.77.0.199",
        *,
        lease_time: int = 600,
        offer_time: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        start, end = ipaddress.IPv4Address(first), ipaddress.IPv4Address(last)
        if not 0 <= int(end) - int(start) < 65_536:
            raise ValueError("the address range is empty or too large")
        self._addresses = [str(start + i) for i in range(int(end) - int(start) + 1)]
        self._known = set(self._addresses)
        self.lease_time = lease_time
        self.offer_time = offer_time
        self._clock = clock
        self._lock = threading.Lock()
        self._holds: dict[str, _Hold] = {}
        self._by_mac: dict[bytes, str] = {}
        self._previous: dict[bytes, str] = {}

    @property
    def size(self) -> int:
        return len(self._addresses)

    def offer(self, mac: bytes, wanted: str | None = None) -> str | None:
        """Reserve an address for a short time, or None when all are taken.

        Prefers what the client has, then what it had, then what it asks for.
        """
        with self._lock:
            now = self._collect()
            address = self._by_mac.get(mac)
            if address is not None:
                hold = self._holds[address]
                if hold.state == "offered":
                    hold.expires = now + self.offer_time
                return address
            for candidate in (self._previous.get(mac), wanted, *self._addresses):
                if candidate in self._known and candidate not in self._holds:
                    assert candidate is not None
                    self._hold(candidate, mac, "offered", now + self.offer_time)
                    return candidate
            return None

    def confirm(self, mac: bytes, address: str) -> bool:
        """Start or extend the lease. False if this address is not for this client."""
        with self._lock:
            now = self._collect()
            hold = self._holds.get(address)
            if address not in self._known or (hold is not None and hold.mac != mac):
                return False
            if hold is None and self._previous.get(mac) != address:
                return False
            if self._by_mac.get(mac) not in (None, address):
                return False
            self._hold(address, mac, "bound", now + self.lease_time)
            if mac not in self._previous and len(self._previous) >= 4 * self.size:
                self._previous.pop(next(iter(self._previous)))  # forget the oldest client
            self._previous[mac] = address
            return True

    def withdraw(self, mac: bytes) -> None:
        """The client chose another server: take the offer back."""
        with self._lock:
            self._collect()
            address = self._by_mac.get(mac)
            if address is not None and self._holds[address].state == "offered":
                self._free(address)

    def release(self, mac: bytes, address: str) -> bool:
        with self._lock:
            self._collect()
            if self._by_mac.get(mac) != address:
                return False
            self._free(address)
            return True

    def decline(self, mac: bytes, address: str) -> bool:
        """The client found someone else using it. Keep it aside for a lease time."""
        with self._lock:
            now = self._collect()
            if self._by_mac.get(mac) != address:
                return False
            self._free(address)
            self._previous.pop(mac, None)
            self._holds[address] = _Hold(b"", "declined", now + self.lease_time)
            return True

    def snapshot(self) -> list[dict[str, object]]:
        with self._lock:
            now = self._collect()
            holds = sorted(self._holds.items(), key=lambda i: int(ipaddress.IPv4Address(i[0])))
            return [
                {
                    "address": address,
                    "mac": hold.mac.hex(":"),
                    "state": hold.state,
                    "left": round(hold.expires - now, 1),
                }
                for address, hold in holds
            ]

    def _hold(self, address: str, mac: bytes, state: str, expires: float) -> None:
        self._holds[address] = _Hold(mac, state, expires)
        self._by_mac[mac] = address

    def _free(self, address: str) -> None:
        hold = self._holds.pop(address)
        self._by_mac.pop(hold.mac, None)

    def _collect(self) -> float:
        now = self._clock()
        for address in [a for a, hold in self._holds.items() if hold.expires <= now]:
            self._free(address)
        return now
