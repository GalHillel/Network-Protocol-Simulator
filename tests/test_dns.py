import random
import socket
import struct
import threading
from concurrent.futures import ThreadPoolExecutor

import dns.flags
import dns.message
import dns.query
import dns.rrset
import pytest

from netlab.dns import (
    Cache,
    DNSError,
    Forwarder,
    Message,
    Question,
    RCode,
    Record,
    RType,
    Zone,
    ZoneServer,
    resolve,
)
from netlab.dns.codec import SOA, DNSFormatError

from .conftest import kinds


def make_zone():
    return Zone(
        "lab.test",
        [
            Record("www.lab.test", RType.A, 60, "10.1.0.10"),
            Record("www.lab.test", RType.A, 60, "10.1.0.11"),
            Record("www.lab.test", RType.AAAA, 60, "2001:db8::10"),
            Record("alias.lab.test", RType.CNAME, 60, "www.lab.test"),
            Record("txt.lab.test", RType.TXT, 60, "hello world"),
            Record("brief.lab.test", RType.A, 1, "10.1.0.12"),
            *(Record("many.lab.test", RType.AAAA, 60, f"2001:db8::{i:x}") for i in range(40)),
        ],
    )


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def upstream(trace):
    with ZoneServer(make_zone(), trace=trace) as server:
        yield server


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def forwarder(upstream, clock, trace):
    cache = Cache(clock=clock)
    with Forwarder(upstream.address, cache=cache, timeout=0.1, trace=trace) as server:
        yield server


# -- wire format, checked against dnspython, which we did not write --------------


def test_our_queries_and_answers_are_read_by_dnspython():
    message = Message(
        7,
        (Question("www.lab.test", RType.A),),
        (
            Record("www.lab.test", RType.CNAME, 5, "host.lab.test"),
            Record("host.lab.test", RType.A, 5, "10.0.0.1"),
            Record("host.lab.test", RType.AAAA, 5, "2001:db8::1"),
            Record("host.lab.test", RType.TXT, 5, "x" * 300),
        ),
        (Record("lab.test", RType.SOA, 5, SOA("ns.lab.test", "a.lab.test", 1, 2, 3, 4, 5)),),
        response=True,
        rcode=RCode.NXDOMAIN,
    )
    theirs = dns.message.from_wire(message.encode())
    assert theirs.id == 7
    assert theirs.rcode() == 3
    texts = [rrset.to_text() for rrset in theirs.answer]
    assert texts[0] == "www.lab.test. 5 IN CNAME host.lab.test."
    assert texts[1] == "host.lab.test. 5 IN A 10.0.0.1"
    assert "ns.lab.test. a.lab.test. 1 2 3 4 5" in theirs.authority[0].to_text()


def test_we_read_what_dnspython_writes_with_its_compression():
    theirs = dns.message.make_response(dns.message.make_query("a.b.lab.test", "A"))
    theirs.answer.append(dns.rrset.from_text("a.b.lab.test.", 9, "IN", "CNAME", "c.b.lab.test."))
    theirs.answer.append(dns.rrset.from_text("c.b.lab.test.", 9, "IN", "A", "1.2.3.4", "5.6.7.8"))
    ours = Message.decode(theirs.to_wire())
    # dnspython shuffles the records of one name on purpose.
    assert sorted((r.name, r.data) for r in ours.answers) == [
        ("a.b.lab.test", "c.b.lab.test"),
        ("c.b.lab.test", "1.2.3.4"),
        ("c.b.lab.test", "5.6.7.8"),
    ]
    assert Message.decode(ours.encode()) == ours


def test_names_are_compressed():
    records = tuple(Record("long-name.lab.test", RType.A, 1, "1.1.1.1") for _ in range(10))
    wire = Message(1, answers=records).encode()
    assert wire.count(b"long-name") == 1


@pytest.mark.parametrize(
    "name_bytes",
    [
        b"\xc0\x0c",  # points to itself
        b"\x01a\xc0\x0c",  # a loop through a label
        b"\xc0\xff",  # forwards, beyond the end
        b"\x3fshort",
        b"\x80",
        b"\x01a" * 128 + b"\x00",  # 257 bytes
    ],
)
def test_hostile_names_end_in_an_error_and_not_in_a_loop(name_bytes):
    wire = struct.pack("!HHHHHH", 1, 0, 1, 0, 0, 0) + name_bytes + b"\0\x01\0\x01"
    with pytest.raises(DNSFormatError):
        Message.decode(wire)


def test_damaged_messages_only_ever_raise_a_format_error():
    good = make_zone().answer(Message(1, (Question("alias.lab.test", RType.A),))).encode()
    rng = random.Random(5)
    for _ in range(5000):
        damaged = bytearray(good[: rng.randrange(len(good) + 1)])
        for _ in range(rng.randrange(4)):
            if damaged:
                damaged[rng.randrange(len(damaged))] = rng.randrange(256)
        try:
            Message.decode(bytes(damaged))
        except DNSFormatError:
            pass


# -- zone -------------------------------------------------------------------------


def ask(zone, name, kind=RType.A):
    return zone.answer(Message(1, (Question(name, kind),)))


def test_zone_answers():
    zone = make_zone()
    assert [r.data for r in ask(zone, "WWW.Lab.Test").answers] == ["10.1.0.10", "10.1.0.11"]
    chain = ask(zone, "alias.lab.test").answers
    assert [r.type for r in chain] == [RType.CNAME, RType.A, RType.A]


def test_no_such_name_is_not_the_same_as_no_such_type():
    zone = make_zone()
    missing, no_type = ask(zone, "nope.lab.test"), ask(zone, "txt.lab.test", RType.AAAA)
    assert (missing.rcode, missing.answers) == (RCode.NXDOMAIN, ())
    assert (no_type.rcode, no_type.answers) == (RCode.NOERROR, ())
    assert missing.authority[0].type == no_type.authority[0].type == RType.SOA
    assert ask(zone, "example.com").rcode == RCode.REFUSED


# -- cache ------------------------------------------------------------------------


def test_cache_counts_down_and_forgets(clock):
    cache, question = Cache(clock=clock), Question("www.lab.test", RType.A)
    assert cache.put(question, ask(make_zone(), "www.lab.test")) == 60
    clock.now += 45
    assert {r.ttl for r in cache.get(Question("WWW.lab.TEST", RType.A)).answers} == {15}
    clock.now += 15
    assert cache.get(question) is None
    assert cache.snapshot() == []
    assert (cache.hits, cache.misses) == (1, 1)


def test_cache_keeps_negative_answers_for_the_soa_minimum_and_no_failures(clock):
    cache, zone = Cache(clock=clock), make_zone()
    assert cache.put(Question("nope.lab.test", 1), ask(zone, "nope.lab.test")) == 30
    assert cache.get(Question("nope.lab.test", 1)).rcode == RCode.NXDOMAIN
    assert cache.put(Question("x", 1), Message(1, rcode=RCode.SERVFAIL)) == 0


def test_cache_types_do_not_mix_and_size_is_bounded(clock):
    cache, zone = Cache(size=3, clock=clock), make_zone()
    cache.put(Question("www.lab.test", RType.A), ask(zone, "www.lab.test"))
    assert cache.get(Question("www.lab.test", RType.AAAA)) is None
    for i in range(10):
        cache.put(Question(f"n{i}.lab.test", RType.A), ask(zone, "www.lab.test"))
    assert [e["name"] for e in cache.snapshot()] == ["n7.lab.test", "n8.lab.test", "n9.lab.test"]


def test_cache_from_many_threads(clock):
    cache, answer = Cache(size=50, clock=clock), ask(make_zone(), "www.lab.test")

    def work(worker):
        rng = random.Random(worker)
        for _ in range(2000):
            question = Question(f"n{rng.randrange(80)}", 1)
            cache.put(question, answer)
            cache.get(question)
            cache.snapshot() if rng.random() < 0.01 else None

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(work, range(8)))
    assert len(cache.snapshot()) <= 50


# -- forwarder over sockets ---------------------------------------------------------


def test_miss_then_hit_then_expiry(forwarder, upstream, clock, trace):
    for _ in range(3):
        answer = resolve(forwarder.address, "www.lab.test")
        assert [r.data for r in answer.answers] == ["10.1.0.10", "10.1.0.11"]
    assert upstream.queries == 1
    assert (len(kinds(trace, "cache_miss")), len(kinds(trace, "cache_hit"))) == (1, 2)
    clock.now += 61
    resolve(forwarder.address, "www.lab.test")
    assert upstream.queries == 2


def test_dnspython_client_accepts_our_server(forwarder):
    """It checks the id, the question and the flags. The old server failed this."""
    for _ in range(2):  # a miss and a hit
        query = dns.message.make_query("WwW.lab.test", "AAAA")
        answer = dns.query.udp(query, *forwarder.address[:1], port=forwarder.address[1], timeout=2)
        assert answer.answer[0][0].address == "2001:db8::10"
        assert answer.flags & dns.flags.RA
        assert not answer.flags & dns.flags.AA


def test_negative_answers_are_cached(forwarder, upstream):
    for _ in range(3):
        assert resolve(forwarder.address, "nope.lab.test").rcode == RCode.NXDOMAIN
    assert upstream.queries == 1


def test_answer_over_512_bytes_is_truncated_and_not_cached(forwarder, upstream):
    for _ in range(2):
        answer = resolve(forwarder.address, "many.lab.test", RType.AAAA)
        assert answer.truncated
        assert answer.answers == ()
    assert upstream.queries == 2


def test_many_clients_with_one_question_cause_one_upstream_query(udp, trace):
    silent = udp()
    with (
        Forwarder(silent.getsockname(), timeout=2, trace=trace) as server,
        ThreadPoolExecutor(10) as pool,
    ):
        jobs = [pool.submit(resolve, server.address, "www.lab.test", timeout=3) for _ in range(10)]
        data, address = silent.recvfrom(512)
        while len(kinds(trace, "cache_miss")) < 10:
            threading.Event().wait(0.005)
        silent.sendto(make_zone().answer(Message.decode(data)).encode(), address)
        assert all(len(job.result().answers) == 2 for job in jobs)
        silent.settimeout(0.05)
        with pytest.raises(TimeoutError):
            silent.recvfrom(512)


def test_forged_answers_are_ignored(udp, trace):
    real, forger = udp(), udp()
    with (
        Forwarder(real.getsockname(), timeout=2, trace=trace) as server,
        ThreadPoolExecutor(1) as pool,
    ):
        job = pool.submit(resolve, server.address, "www.lab.test", timeout=3)
        data, address = real.recvfrom(512)
        query = Message.decode(data)
        evil = Record("www.lab.test", RType.A, 9999, "6.6.6.6")
        # The right id from the wrong address, then the right address with a wrong
        # id and with a wrong question.
        forger.sendto(query.reply(answers=(evil,)).encode(), address)
        wrong_id = Message(query.id ^ 1, query.questions)
        real.sendto(wrong_id.reply(answers=(evil,)).encode(), address)
        other = Message(query.id, (Question("evil.test", 1),))
        real.sendto(other.reply(answers=(evil,)).encode(), address)
        real.sendto(make_zone().answer(query).encode(), address)
        assert job.result().answers[0].data == "10.1.0.10"


def test_dead_upstream_gives_servfail_after_the_retries(udp, trace):
    silent = udp()
    with Forwarder(silent.getsockname(), timeout=0.05, tries=3, trace=trace) as server:
        assert resolve(server.address, "www.lab.test", timeout=2).rcode == RCode.SERVFAIL
    assert len(kinds(trace, "forward")) == 3
    assert server.cache.snapshot() == []


def test_client_gives_up_when_nobody_answers(udp):
    silent = udp()
    with pytest.raises(DNSError):
        resolve(silent.getsockname(), "www.lab.test", timeout=0.03, tries=2)


def test_garbage_does_not_stop_the_server(forwarder, udp):
    sock, rng = udp(), random.Random(1)
    for _ in range(300):
        sock.sendto(rng.randbytes(rng.randrange(1, 60)), forwarder.address)
    for question_count in (0, 2):
        questions = tuple(Question("a.lab.test", 1) for _ in range(question_count))
        sock.sendto(Message(1, questions).encode(), forwarder.address)
    assert resolve(forwarder.address, "www.lab.test").answers
    assert forwarder.error is None


def test_start_stop_cycles_release_the_port(upstream):
    server = Forwarder(upstream.address).start()
    address = server.address
    server.stop()
    server = Forwarder(upstream.address, address)
    for _ in range(10):
        server.start()
        assert resolve(address, "txt.lab.test", RType.TXT).answers[0].data == "hello world"
        server.stop()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(address)
