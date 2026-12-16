import random
import struct
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from netlab.dhcp import (
    DHCPError,
    DHCPMessage,
    DHCPServer,
    LeasePool,
    MessageType,
    acquire,
    release,
    renew,
)
from netlab.dhcp.codec import DHCPFormatError, Option, pack_address
from netlab.impairment import Profile, Rule
from netlab.link import UDPLink

from .conftest import kinds

A, B, C = (bytes([2, 0, 0, 0, 0, n]) for n in (1, 2, 3))


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def pool(clock):
    return LeasePool("10.0.0.1", "10.0.0.3", lease_time=100, offer_time=5, clock=clock)


@pytest.fixture
def server(pool, trace):
    with DHCPServer(pool, trace=trace) as server:
        yield server


# -- wire format --------------------------------------------------------------------


def test_layout_matches_rfc_2131():
    """The old server had the cookie four bytes late, so no real client could use it."""
    wire = DHCPMessage(MessageType.DISCOVER, 0x01020304, A).encode()
    assert wire[:8] == bytes.fromhex("01010600 01020304")
    assert wire[28:34] == A
    assert wire[236:240] == bytes.fromhex("63825363")
    assert wire[240:243] == bytes([53, 1, 1])
    assert len(wire) == 300


def test_round_trip():
    message = DHCPMessage(
        MessageType.ACK,
        7,
        B,
        False,
        "1.2.3.4",
        "5.6.7.8",
        {51: struct.pack("!I", 60), 3: b"\1\2\3\4"},
    )
    assert DHCPMessage.decode(message.encode()) == message


def test_options_split_in_two_are_joined_and_padding_is_skipped():
    wire = DHCPMessage(MessageType.DISCOVER, 1, A).encode()[:243] + bytes([0, 12, 2]) + b"ab"
    wire += bytes([0, 0, 12, 1]) + b"c" + b"\xff"
    assert DHCPMessage.decode(wire).options == {12: b"abc"}


def test_damaged_messages_only_raise_a_format_error():
    good = DHCPMessage(MessageType.REQUEST, 1, A, options={50: b"\1\2\3\4"}).encode()
    rng = random.Random(3)
    for _ in range(3000):
        damaged = bytearray(good[: rng.randrange(len(good) + 1)])
        for _ in range(rng.randrange(5)):
            if damaged:
                damaged[rng.choice((0, 1, 2, 236, *range(240, 256))) % len(damaged)] = (
                    rng.randrange(256)
                )
        try:
            DHCPMessage.decode(bytes(damaged))
        except DHCPFormatError:
            pass


# -- pool ----------------------------------------------------------------------------


def test_an_offer_is_reserved_and_then_expires(pool, clock):
    assert pool.offer(A) == "10.0.0.1"
    assert pool.offer(A) == "10.0.0.1"
    assert pool.offer(B) == "10.0.0.2"
    clock.now += 5
    assert pool.offer(C) == "10.0.0.1"


def test_a_lease_expires_and_the_address_returns(pool, clock):
    assert [pool.offer(mac) for mac in (A, B, C)] == ["10.0.0.1", "10.0.0.2", "10.0.0.3"]
    assert all(pool.confirm(m, f"10.0.0.{i}") for i, m in enumerate((A, B, C), 1))
    assert pool.offer(b"\2\0\0\0\0\4") is None
    clock.now += 60
    assert pool.confirm(A, "10.0.0.1")  # renewed
    clock.now += 40
    assert [e["address"] for e in pool.snapshot()] == ["10.0.0.1"]
    assert pool.offer(b"\2\0\0\0\0\4") == "10.0.0.2"


def test_a_returning_client_gets_its_old_address_if_it_is_free(pool, clock):
    pool.offer(A)
    pool.offer(B)
    assert pool.confirm(B, "10.0.0.2")
    assert pool.release(B, "10.0.0.2")
    clock.now += 5
    assert pool.offer(B) == "10.0.0.2"
    assert pool.offer(C, wanted="10.0.0.3") == "10.0.0.3"


def test_nobody_can_take_or_release_the_address_of_another(pool):
    pool.offer(A)
    assert pool.confirm(A, "10.0.0.1")
    assert not pool.confirm(B, "10.0.0.1")
    assert not pool.confirm(B, "10.0.0.2")  # never offered
    assert not pool.confirm(A, "8.8.8.8")
    assert not pool.release(B, "10.0.0.1")
    assert len(pool.snapshot()) == 1


def test_a_declined_address_is_set_aside(pool, clock):
    pool.offer(A)
    assert pool.decline(A, "10.0.0.1")
    assert pool.offer(A) == "10.0.0.2"
    clock.now += 101
    assert pool.offer(B, wanted="10.0.0.1") == "10.0.0.1"


def test_threads_never_share_an_address():
    pool = LeasePool("10.0.0.0", "10.0.0.49")

    def work(n):
        mac = n.to_bytes(6, "big")
        address = pool.offer(mac)
        return address if address and pool.confirm(mac, address) else None

    with ThreadPoolExecutor(16) as executor:
        got = [a for a in executor.map(work, range(200)) if a]
    assert len(got) == len(set(got)) == 50


# -- the exchange over sockets ---------------------------------------------------------


def test_dora_in_order(server, trace):
    lease = acquire(server.address, A, trace=trace)
    assert (lease.address, lease.seconds, lease.mask) == ("10.0.0.1", 100, "255.255.255.0")
    sent = kinds(trace, "send")
    assert [m["type"] for m in sent] == ["DISCOVER", "OFFER", "REQUEST", "ACK"]
    assert len({m["xid"] for m in sent}) == 1


def test_renew_and_release(server, pool, clock):
    lease = acquire(server.address, A)
    clock.now += 90
    assert renew(server.address, A, lease).address == lease.address
    clock.now += 90
    assert pool.snapshot()[0]["state"] == "bound"
    release(server.address, A, lease)
    deadline = time.monotonic() + 2
    while pool.snapshot() and time.monotonic() < deadline:
        time.sleep(0.005)
    assert pool.snapshot() == []


def test_renewing_an_address_that_now_belongs_to_another_is_refused(server, pool, clock):
    lease = acquire(server.address, A)
    clock.now += 101
    assert acquire(server.address, B).address == lease.address
    with pytest.raises(DHCPError, match="refused"):
        renew(server.address, A, lease)


def test_exhausted_pool_is_silent_and_the_client_says_so(server):
    for mac in (A, B, C):
        acquire(server.address, mac)
    with pytest.raises(DHCPError, match="no answer to DISCOVER"):
        acquire(server.address, b"\2\0\0\0\0\4", timeout=0.03, tries=2)


def test_many_clients_at_once_get_different_addresses(trace):
    with (
        DHCPServer(LeasePool("10.0.0.1", "10.0.0.40")) as server,
        ThreadPoolExecutor(20) as executor,
    ):
        leases = executor.map(lambda n: acquire(server.address, n.to_bytes(6, "big")), range(1, 41))
        assert len({lease.address for lease in leases}) == 40


def test_lost_messages_are_sent_again(server):
    rules = (Rule("drop", "DATAGRAM", 0), Rule("drop", "DATAGRAM", 2))
    with UDPLink(server.address, Profile(rules=rules), proto="dhcp") as link:
        assert acquire(link.address, A, timeout=0.05, tries=5).address == "10.0.0.1"


def test_client_that_chose_another_server_frees_the_offer(server, pool, udp):
    sock = udp()
    sock.sendto(DHCPMessage(MessageType.DISCOVER, 1, A).encode(), server.address)
    assert DHCPMessage.decode(sock.recv(999)).type is MessageType.OFFER
    other = {Option.SERVER_ID: pack_address("10.9.9.9"), 50: pack_address("10.0.0.1")}
    sock.sendto(DHCPMessage(MessageType.REQUEST, 1, A, options=other).encode(), server.address)
    sock.sendto(DHCPMessage(MessageType.DISCOVER, 2, B).encode(), server.address)
    answer = DHCPMessage.decode(sock.recv(999))
    assert (answer.xid, answer.yiaddr) == (2, "10.0.0.1")


def test_client_ignores_answers_to_someone_else(udp):
    server = udp()
    with ThreadPoolExecutor(1) as executor:
        job = executor.submit(acquire, server.getsockname(), A, timeout=1)
        data, address = server.recvfrom(999)
        query = DHCPMessage.decode(data)
        for xid, mac, offered in (
            (query.xid ^ 1, A, "6.6.6.6"),
            (query.xid, B, "6.6.6.6"),
            (query.xid, A, "10.0.0.9"),
        ):
            server.sendto(
                DHCPMessage(MessageType.OFFER, xid, mac, False, yiaddr=offered).encode(), address
            )
        request = DHCPMessage.decode(server.recvfrom(999)[0])
        assert request.address(Option.REQUESTED_ADDRESS) == "10.0.0.9"
        server.sendto(
            DHCPMessage(MessageType.ACK, query.xid, A, False, yiaddr="10.0.0.9").encode(), address
        )
        assert job.result().address == "10.0.0.9"


def test_garbage_does_not_stop_the_server(server, udp):
    sock, rng = udp(), random.Random(1)
    for _ in range(200):
        sock.sendto(rng.randbytes(rng.randrange(1, 400)), server.address)
    assert acquire(server.address, A).address == "10.0.0.1"
    assert server.error is None
