"""The long-running servers of the lab, with a trace of what they do."""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..dhcp import DHCPError, DHCPServer, Lease, LeasePool, acquire, release, renew
from ..dns import DNSError, Forwarder, RCode, Record, RType, Zone, ZoneServer, resolve
from ..http import HTTPServer
from ..impairment import PROFILES, Profile
from ..link import UDPLink
from ..rudp import RUDPServer
from ..service import Service
from ..trace import Trace

LAB_ZONE = (
    Record("www.lab.test", RType.A, 60, "10.77.0.20"),
    Record("www.lab.test", RType.AAAA, 60, "2001:db8::20"),
    Record("files.lab.test", RType.CNAME, 30, "www.lab.test"),
    Record("api.lab.test", RType.A, 8, "10.77.0.31"),
    Record("mail.lab.test", RType.A, 20, "10.77.0.25"),
    Record("lab.test", RType.TXT, 45, "served from memory, not from the internet"),
)
_TITLES = {
    "rudp": "RUDP file server",
    "http": "HTTP file server",
    "dns": "DNS forwarder",
    "dns-zone": "DNS zone server",
    "dhcp": "DHCP server",
}


class Services:
    """Starts and stops the servers, and acts as their client.

    The clients reach DNS and DHCP through a link, so those exchanges can be slowed
    down and broken like the file transfers.
    """

    def __init__(self, shared: Path) -> None:
        self.trace = Trace(limit=5_000, rolling=True)
        self.zone = Zone("lab.test", LAB_ZONE, negative_ttl=15)
        self.pool = LeasePool("10.77.0.100", "10.77.0.109", lease_time=60)
        self.profile = PROFILES["perfect"]
        self._lock = threading.RLock()
        self._leases: dict[bytes, Lease] = {}
        zone = ZoneServer(self.zone, trace=self.trace)
        self._make: dict[str, Callable[[], Service]] = {
            "rudp": lambda: RUDPServer(shared, trace=self.trace),
            "http": lambda: HTTPServer(shared, trace=self.trace),
            "dns-zone": lambda: zone,
            "dns": lambda: Forwarder(self._zone_address, timeout=0.3, trace=self.trace),
            "dhcp": lambda: DHCPServer(self.pool, trace=self.trace),
        }
        self._zone_address = ("127.0.0.1", 0)
        self._running: dict[str, Service] = {}
        self._links: dict[str, UDPLink] = {}

    # -- lifecycle -----------------------------------------------------------

    def start_all(self) -> None:
        for name in self._make:
            self.start(name)

    def stop_all(self) -> None:
        for name in list(self._running):
            self.stop(name)

    def start(self, name: str) -> None:
        with self._lock:
            if name not in self._make:
                raise ValueError(f"there is no service called {name}")
            if name in self._running:
                if self._running[name].running:
                    return
                self.stop(name)  # it ended because of an error: clean up and start again
            service = self._make[name]()
            # The forwarder already knows the port of the zone server.
            service.start(same_address=name == "dns-zone")
            if name == "dns-zone":
                self._zone_address = service.address
            self._running[name] = service
            self._connect(name)
            self.trace.emit("lab", "lab", "service", name=name, running=True)

    def stop(self, name: str) -> None:
        with self._lock:
            if name not in self._make:
                raise ValueError(f"there is no service called {name}")
            link = self._links.pop(name, None)
            if link is not None:
                link.stop()
            service = self._running.pop(name, None)
            if service is not None:
                service.stop()
                self.trace.emit("lab", "lab", "service", name=name, running=False)

    def set_profile(self, profile: Profile) -> None:
        with self._lock:
            self.profile = profile
            for link in self._links.values():
                link.set_profile(profile)

    def _connect(self, name: str) -> None:
        if name not in ("dns", "dhcp"):
            return
        old = self._links.pop(name, None)
        if old is not None:
            old.stop()
        link = UDPLink(self._running[name].address, self.profile, trace=self.trace, proto=name)
        link.start()
        self._links[name] = link

    def _address(self, name: str) -> tuple[str, int]:
        with self._lock:
            link = self._links.get(name)
            if link is None or not self._running[name].running:
                raise ValueError(f"the {_TITLES[name]} is stopped")
            return link.address

    # -- clients ---------------------------------------------------------------

    def ask_dns(self, name: str, kind: str) -> dict[str, Any]:
        if kind not in RType.__members__:
            raise ValueError(f"unknown record type {kind}")
        address = self._address("dns")
        try:
            answer = resolve(address, name, RType[kind], timeout=1.2, trace=self.trace)
        except DNSError as error:
            return {"ok": False, "error": str(error)}
        return {
            "ok": True,
            "rcode": RCode(answer.rcode).name,
            "answers": [record.to_dict() for record in answer.answers],
        }

    def dhcp(self, action: str, number: int) -> dict[str, Any]:
        """Let client ``number`` acquire, renew or release an address."""
        if not 1 <= number <= 99:
            raise ValueError("the client number must be from 1 to 99")
        mac = bytes([0x02, 0, 0, 0, 0, number])  # a locally administered address
        address = self._address("dhcp")
        with self._lock:
            lease = self._leases.get(mac)
        try:
            if action == "acquire":
                lease = acquire(address, mac, timeout=0.6, trace=self.trace)
            elif lease is None:
                raise ValueError(f"client {number} has no address yet")
            elif action == "renew":
                lease = renew(address, mac, lease, timeout=0.6, trace=self.trace)
            elif action == "release":
                release(address, mac, lease, trace=self.trace)
                lease = None
            else:
                raise ValueError(f"unknown action {action}")
        except DHCPError as error:
            if error.refused:  # silence says nothing about a lease that we already have
                with self._lock:
                    self._leases.pop(mac, None)
            return {"ok": False, "error": str(error)}
        with self._lock:
            if lease is None:
                self._leases.pop(mac, None)
            else:
                self._leases[mac] = lease
        return {"ok": True, "address": lease.address if lease else None}

    # -- what the page shows ------------------------------------------------------

    def state(self) -> dict[str, Any]:
        with self._lock:
            running = dict(self._running)
            profile = self.profile
        dns = running.get("dns")
        cache = dns.cache if isinstance(dns, Forwarder) else None
        return {
            "services": [
                {
                    "name": name,
                    "title": _TITLES[name],
                    "running": name in running and running[name].running,
                    "port": running[name].address[1] if name in running else None,
                }
                for name in self._make
            ],
            "profile": profile.to_dict(),
            "cache": cache.snapshot() if cache else [],
            "cache_hits": cache.hits if cache else 0,
            "cache_misses": cache.misses if cache else 0,
            "zone": [record.to_dict() for record in self.zone.records()],
            "leases": self.pool.snapshot(),
            "pool_size": self.pool.size,
            "lease_time": self.pool.lease_time,
        }
