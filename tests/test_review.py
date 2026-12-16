"""Defects that an independent review found before version 1.0. One test for each."""

import socket
import struct
import time
from dataclasses import replace

import pytest

from netlab.dns import Forwarder, Message, Question, RCode, Record, RType, Zone, ZoneServer, resolve
from netlab.http import HTTPError, HTTPServer, download
from netlab.impairment import Profile
from netlab.lab import Plan, Run
from netlab.lab.services import Services
from netlab.link import UDPLink
from netlab.rudp import Config, Reason, RUDPServer, TransferFailed, fetch
from netlab.rudp.packet import Accept, Packet, Type
from netlab.trace import Trace
from netlab.web.server import Lab

from .conftest import kinds

FAST = Config(linger=0.05, initial_rto=0.2, min_rto=0.05)


@pytest.fixture
def zone():
    www = Record("www.lab.test", RType.A, 60, "10.0.0.1")
    return Zone("lab.test", [www, Record("a.b.lab.test", RType.A, 60, "10.0.0.2")])


@pytest.fixture
def services(shared):
    services = Services(shared)
    services.start_all()
    yield services
    services.stop_all()


def wait_until(condition, seconds=3.0):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.003)
    assert condition()


def test_a_dot_inside_a_label_does_not_stop_a_dns_server(zone, udp):
    query = struct.pack("!HHHHHH", 1, 0x100, 1, 0, 0, 0) + b"\x04a..b\x00\x00\x01\x00\x01"
    with ZoneServer(zone) as upstream, Forwarder(upstream.address) as forwarder:
        for server in (upstream, forwarder):
            sock = udp()
            sock.sendto(query, server.address)
            assert Message.decode(sock.recv(600)).rcode == RCode.FORMERR
            assert resolve(server.address, "www.lab.test").answers


def test_thousands_of_questions_get_a_small_answer(zone, udp):
    query = struct.pack("!HHHHHH", 1, 0x100, 8_000, 0, 0, 0)
    query += b"\x01a\x00\x00\x01\x00\x01" + b"\xc0\x0c\x00\x01\x00\x01" * 7_999
    with ZoneServer(zone) as server:
        sock = udp()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 100_000)
        try:
            sock.sendto(query, server.address)
        except OSError:
            pytest.skip("this system does not send datagrams of 48 KB")
        answer = sock.recv(65_535)
        assert len(answer) == 12
        assert Message.decode(answer).rcode == RCode.FORMERR
        assert resolve(server.address, "www.lab.test").answers


def test_a_link_serves_more_clients_than_it_can_remember(zone):
    with ZoneServer(zone) as server, UDPLink(server.address, Profile()) as link:
        for _ in range(150):
            assert resolve(link.address, "www.lab.test", tries=1).answers


def test_server_does_not_call_a_transfer_done_if_the_file_could_not_be_saved(shared, inbox):
    (shared / "file").write_bytes(bytes(60_000))
    trace = Trace()

    def take_the_name(event):
        if event.kind == "deliver" and event.source == "client" and event.data["index"] == 5:
            (inbox / "file").write_bytes(b"mine")

    trace.listen(take_the_name)
    with RUDPServer(shared, trace=trace) as server:
        with pytest.raises(FileExistsError):
            fetch(server.address, "file", inbox, config=FAST, trace=trace)
        wait_until(lambda: not server.sessions)
    assert [d["state"] for d in kinds(trace, "closed")] == ["failed"]
    assert kinds(trace, "send_finack") == []
    assert (inbox / "file").read_bytes() == b"mine"


def test_a_client_that_refuses_the_offer_frees_the_session(shared, inbox):
    (shared / "file").write_bytes(bytes(1000))
    with RUDPServer(shared, max_sessions=2) as server:
        for _ in range(6):
            with pytest.raises(TransferFailed) as failure:
                fetch(server.address, "file", inbox, config=replace(FAST, max_file=10))
            assert failure.value.reason is Reason.TOO_LARGE
            wait_until(lambda: not server.sessions, 1)
        assert fetch(server.address, "file", inbox, config=FAST).size == 1000


def test_a_rolling_trace_keeps_the_newest_events():
    trace = Trace(limit=10, rolling=True)
    for i in range(25):
        trace.emit("lab", "lab", "tick", n=i)
    assert [event.data["n"] for event in trace.events()] == list(range(15, 25))


def test_an_unanswered_renewal_does_not_lose_the_lease(services):
    address = services.dhcp("acquire", 1)["address"]
    services.set_profile(Profile(loss=1.0))
    assert not services.dhcp("renew", 1)["ok"]
    services.set_profile(Profile())
    assert services.dhcp("renew", 1) == {"ok": True, "address": address}


def test_a_crashed_service_is_shown_as_stopped_and_can_start_again(services):
    crashed = services._running["dns"]
    crashed._tick = lambda now: 1 / 0
    crashed._wake()
    crashed._thread.join(3)
    shown = {item["name"]: item["running"] for item in services.state()["services"]}
    assert shown["dns"] is False
    services.start("dns")
    assert services.ask_dns("www.lab.test", "A")["ok"]


@pytest.mark.parametrize("kind", [Type.ACCEPT, Type.RESET])
def test_nonsense_in_a_valid_control_packet_is_ignored(inbox, udp, kind):
    server, trace = udp(), Trace()

    def answer(event):  # runs between two attempts of the client
        if event.kind == "timeout":
            _, address = server.recvfrom(2000)
            server.sendto(Packet(kind, 7, 0, b"").encode(), address)

    trace.listen(answer)
    config = Config(initial_rto=0.05, min_rto=0.05, max_rto=0.05, max_retries=2)
    with pytest.raises(TransferFailed, match="does not answer"):
        fetch(server.getsockname(), "x", inbox, config=config, session=7, trace=trace)


def test_nonsense_in_a_fin_is_ignored(inbox, udp):
    server, trace, peer = udp(), Trace(), []

    def answer(event):
        if event.kind == "timeout" and not peer:
            peer.append(server.recvfrom(2000)[1])
            offer = Accept(1, 1200, 5).encode()
            server.sendto(Packet(Type.ACCEPT, 7, 0, offer).encode(), peer[0])
        elif event.kind == "send_ack":
            server.sendto(Packet(Type.FIN, 7, 0, b"short").encode(), peer[0])

    trace.listen(answer)
    config = Config(initial_rto=0.05, min_rto=0.05, idle_timeout=0.3)
    with pytest.raises(TransferFailed, match="nothing arrived"):
        fetch(server.getsockname(), "x", inbox, config=config, session=7, trace=trace)


def test_dns_names_classes_and_the_soa(zone):
    with ZoneServer(zone) as server:
        assert resolve(server.address, "www.lab.test.").answers  # the final dot is optional
        assert resolve(server.address, "lab.test", RType.SOA).answers
        middle = resolve(server.address, "b.lab.test")  # nothing here, but a.b exists
        assert (middle.rcode, middle.answers) == (RCode.NOERROR, ())
    chaos = Message(1, (Question("www.lab.test", RType.A, 3),))
    assert Message.decode(chaos.encode()).questions[0].cls == 3


def test_a_slow_reader_still_gets_the_error_answer(shared):
    head = b"POST /x HTTP/1.1\r\nHost: x\r\nContent-Length: 20000\r\n\r\n"
    with HTTPServer(shared) as server:
        for _ in range(3):
            with socket.create_connection(server.address, timeout=3) as sock:
                sock.sendall(head + bytes(20_000))
                time.sleep(0.2)
                assert sock.recv(1000).startswith(b"HTTP/1.1 413 ")


def test_a_full_server_is_able_to_say_so(shared, inbox):
    (shared / "a").write_bytes(b"a")
    with HTTPServer(shared, max_connections=1) as server, socket.create_connection(server.address):
        wait_until(lambda: server.connections == 1)
        for _ in range(30):
            with pytest.raises(HTTPError) as failure:
                download(server.address, "a", inbox)
            assert failure.value.status == 503
            wait_until(lambda: server.connections == 1)


def test_a_saved_run_with_broken_text_or_numbers_is_refused():
    text = Run(Plan(title="TITLE"), status="done", started_at=1234.5).to_json()
    Run.from_json(text)
    for bad in (text.replace("TITLE", "\\ud800"), text.replace("1234.5", "NaN")):
        with pytest.raises(ValueError):
            Run.from_json(bad)


def test_the_sample_picture_cannot_be_replaced_in_capitals(tmp_path):
    lab = Lab(home=tmp_path)
    try:
        with pytest.raises(Exception, match="sample picture"):
            lab.upload("LANDSCAPE.BMP", b"evil")
    finally:
        lab.close()
