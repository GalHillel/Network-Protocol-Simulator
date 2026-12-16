"""Whole transfers over real loopback sockets."""

import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256

import pytest

from netlab.impairment import PROFILES, Profile, Rule
from netlab.link import UDPLink
from netlab.rudp import Config, Reason, RUDPServer, TransferFailed, fetch
from netlab.rudp.observe import classifier
from netlab.rudp.packet import Open, Packet, Type
from netlab.trace import Trace

from .conftest import kinds

FAST = Config(linger=0.05, initial_rto=0.2, min_rto=0.05)


def put(folder, name, data):
    (folder / name).write_bytes(data)
    return data


def link_to(server, profile, trace=None, seed=0):
    extra = {"trace": trace} if trace else {}
    return UDPLink(server.address, profile, seed=seed, classify=classifier(), **extra)


@pytest.mark.parametrize("window", [1, 64])
@pytest.mark.parametrize("size", [0, 1, 1199, 1200, 1201, 300_000])
def test_file_arrives_byte_for_byte(shared, inbox, window, size):
    data = put(shared, "file.bin", os.urandom(size))
    with RUDPServer(shared) as server:
        result = fetch(server.address, "file.bin", inbox, config=replace(FAST, window=window))
    assert result.path.read_bytes() == data
    assert result.sha256 == sha256(data).hexdigest()
    assert [p.name for p in inbox.iterdir()] == ["file.bin"]


@pytest.mark.parametrize(
    "name", ["שלום עולם.txt", "naïve café.txt", "日本語.bin", "a space & (x).md"]
)
def test_unicode_names(shared, inbox, name):
    put(shared, name, b"content")
    with RUDPServer(shared) as server:
        assert fetch(server.address, name, inbox, config=FAST).path.name == name


def test_large_file_with_a_big_window(shared, inbox):
    data = put(shared, "large.bin", os.urandom(8_000_000))
    with RUDPServer(shared) as server:
        result = fetch(server.address, "large.bin", inbox, config=replace(FAST, window=128))
    assert result.path.read_bytes() == data


@pytest.mark.parametrize("window", [1, 32])
@pytest.mark.parametrize("profile", ["lossy", "unstable", "narrow", "outage"])
def test_file_survives_every_recoverable_profile(shared, inbox, trace, profile, window):
    data = put(shared, "file.bin", os.urandom(90_000))
    with (
        RUDPServer(shared, first_seq=lambda: 65_500, trace=trace) as server,
        link_to(server, PROFILES[profile], trace, seed=3) as link,
    ):
        config = replace(FAST, window=window)
        result = fetch(link.address, "file.bin", inbox, config=config, session=9)
    assert result.path.read_bytes() == data
    if (profile, window) != ("narrow", 1):  # one packet at a time never fills the queue
        assert kinds(trace, "drop")
        assert [d for d in kinds(trace, "send_data") if d["cause"] != "new"]


def test_chosen_losses_cause_exactly_the_expected_recovery(shared, inbox, trace):
    data = put(shared, "file.bin", os.urandom(1200 * 10))
    profile = Profile(
        rules=(Rule("drop", "DATA", 3), Rule("drop", "ACK", 7), Rule("duplicate", "DATA", 8))
    )
    with RUDPServer(shared, trace=trace) as server, link_to(server, profile, trace) as link:
        result = fetch(link.address, "file.bin", inbox, config=FAST, trace=trace)
        assert result.path.read_bytes() == data
    assert [d["index"] for d in kinds(trace, "timeout")] == [3, 6]
    # DATA 6 again because its ACK was lost, DATA 8 because the link copied it.
    assert [d["index"] for d in kinds(trace, "duplicate")] == [6, 8]


def test_the_same_seed_gives_every_packet_the_same_fate(shared, tmp_path):
    put(shared, "file.bin", os.urandom(60_000))
    runs = []
    for run in range(2):
        trace = Trace()
        with (
            RUDPServer(shared, first_seq=lambda: 5, trace=trace) as server,
            link_to(server, PROFILES["lossy"], trace, seed=11) as link,
        ):
            fetch(link.address, "file.bin", tmp_path / str(run), config=FAST, session=1)
        fate = {}
        for event in trace.events():
            if event.source == "link" and event.kind in ("packet", "drop"):
                d = event.data
                fate[d["dir"], d["type"], d["index"], d["copy"]] = event.kind
        runs.append(fate)
    # A slow computer can time out early and send a copy that the other run did not
    # need. So compare all packets that exist in both runs.
    both = runs[0].keys() & runs[1].keys()
    assert {key: runs[0][key] for key in both} == {key: runs[1][key] for key in both}
    first_copies = {("down", "DATA", index, 1) for index in range(50)}
    assert first_copies <= both
    assert any(runs[0][key] == "drop" for key in first_copies)


def test_dead_link_ends_in_a_clear_failure_and_no_file(shared, inbox, trace):
    put(shared, "file.bin", os.urandom(50_000))
    config = replace(FAST, max_rto=0.2, max_retries=3, idle_timeout=1.5)
    profile = Profile(latency_ms=1, outage_after=40)
    with (
        RUDPServer(shared, config=config, trace=trace) as server,
        link_to(server, profile, trace) as link,
        pytest.raises(TransferFailed) as failure,
    ):
        fetch(link.address, "file.bin", inbox, config=config, trace=trace)
    assert failure.value.reason is Reason.GAVE_UP
    assert list(inbox.iterdir()) == []
    assert kinds(trace, "complete") == []


def test_no_server(inbox, udp):
    config = Config(initial_rto=0.02, min_rto=0.02, max_rto=0.05, max_retries=3)
    silent = udp()
    with pytest.raises(TransferFailed, match="does not answer"):
        fetch(silent.getsockname(), "x", inbox, config=config)
    assert list(inbox.iterdir()) == []


@pytest.mark.parametrize(
    "name", ["../secret", "..\\secret", "C:secret", "/etc/x", "a\0b", "nul", "x:y"]
)
def test_names_that_leave_the_folder_are_refused(shared, inbox, name):
    put(shared.parent, "secret", b"secret")
    with RUDPServer(shared) as server, pytest.raises(TransferFailed) as failure:
        fetch(server.address, name, inbox, config=FAST, save_as="x")
    assert failure.value.reason is Reason.REFUSED
    assert list(inbox.iterdir()) == []


def test_a_link_out_of_the_folder_is_refused(shared, inbox):
    put(shared.parent, "secret", b"secret")
    try:
        (shared / "innocent").symlink_to(shared.parent / "secret")
    except OSError:
        pytest.skip("this account cannot create symbolic links")
    with RUDPServer(shared) as server, pytest.raises(TransferFailed) as failure:
        fetch(server.address, "innocent", inbox, config=FAST)
    assert failure.value.reason is Reason.REFUSED


def test_missing_file_and_size_limit(shared, inbox):
    put(shared, "big", bytes(1000))
    with RUDPServer(shared, config=Config(max_file=999)) as server:
        with pytest.raises(TransferFailed) as failure:
            fetch(server.address, "missing", inbox, config=FAST)
        assert failure.value.reason is Reason.NOT_FOUND
        with pytest.raises(TransferFailed) as failure:
            fetch(server.address, "big", inbox, config=FAST)
        assert failure.value.reason is Reason.TOO_LARGE


def test_an_existing_file_is_not_overwritten_unless_asked(shared, inbox):
    put(shared, "file", b"new")
    inbox.mkdir()
    put(inbox, "file", b"mine")
    with RUDPServer(shared) as server:
        with pytest.raises(FileExistsError):
            fetch(server.address, "file", inbox, config=FAST)
        assert (inbox / "file").read_bytes() == b"mine"
        fetch(server.address, "file", inbox, config=FAST, replace=True)
    assert (inbox / "file").read_bytes() == b"new"


def test_many_clients_get_their_own_file(shared, inbox):
    files = {f"f{i}": put(shared, f"f{i}", os.urandom(40_000 + i)) for i in range(16)}
    config = replace(FAST, window=8)
    with RUDPServer(shared) as server, ThreadPoolExecutor(16) as pool:
        results = list(pool.map(lambda n: fetch(server.address, n, inbox, config=config), files))
    assert {r.path.name: r.path.read_bytes() for r in results} == files


def open_packet(session, window=1, chunk=100):
    return Packet(Type.OPEN, session, 0, Open(window, chunk, "file").encode()).encode()


def test_session_limit_answers_busy(shared, inbox, udp):
    put(shared, "file", bytes(10))
    with RUDPServer(shared, max_sessions=1) as server:
        holder = udp()
        holder.sendto(open_packet(1), server.address)
        assert Packet.decode(holder.recv(2000)).type is Type.ACCEPT
        with pytest.raises(TransferFailed) as failure:
            fetch(server.address, "file", inbox, config=FAST)
    assert failure.value.reason is Reason.BUSY


def test_no_data_goes_to_an_address_that_has_not_answered(shared, udp):
    """Otherwise one small forged OPEN would aim a whole file at someone else."""
    put(shared, "file", bytes(100_000))
    config = Config(window=64, initial_rto=0.05, min_rto=0.05, max_rto=0.05, max_retries=3)
    with RUDPServer(shared, config=config) as server:
        sock = udp()
        sock.settimeout(0.5)
        sock.sendto(open_packet(1, 64, 1200), server.address)
        received = []
        with pytest.raises(TimeoutError):
            while True:
                received.append(Packet.decode(sock.recv(2000)).type)
        assert set(received) == {Type.ACCEPT}
        assert len(received) == config.max_retries + 1
        assert server.sessions == 0


def test_packets_from_a_stranger_change_nothing(shared, inbox, udp, trace):
    """The attacker even knows the session id."""
    data = put(shared, "file", os.urandom(30_000))
    attacker, stop = udp(), threading.Event()
    with RUDPServer(shared, trace=trace) as server, link_to(server, Profile(latency_ms=2)) as link:

        def attack():
            while not stop.is_set():
                for kind in (Type.ACK, Type.RESET, Type.FINACK, Type.DATA):
                    attacker.sendto(Packet(kind, 77, 3, b"\x05no").encode(), server.address)
                attacker.sendto(b"RU\x02garbage", server.address)
                attacker.sendto(b"", server.address)
                time.sleep(0.001)

        thread = threading.Thread(target=attack)
        thread.start()
        try:
            result = fetch(link.address, "file", inbox, config=FAST, session=77)
        finally:
            stop.set()
            thread.join()
        assert server.error is None
    assert result.path.read_bytes() == data
    assert kinds(trace, "rejected")


def test_cancel_stops_both_sides_and_leaves_nothing(shared, inbox):
    put(shared, "file", os.urandom(500_000))
    cancel = threading.Event()
    with RUDPServer(shared) as server, link_to(server, Profile(latency_ms=20)) as link:
        threading.Timer(0.3, cancel.set).start()
        with pytest.raises(TransferFailed) as failure:
            fetch(link.address, "file", inbox, config=FAST, cancel=cancel)
        deadline = time.monotonic() + 3
        while server.sessions and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.sessions == 0
    assert failure.value.reason is Reason.CANCELLED
    assert list(inbox.iterdir()) == []


def test_server_shutdown_in_the_middle_is_reported_at_once(shared, inbox):
    put(shared, "file", os.urandom(500_000))
    server = RUDPServer(shared).start()
    with link_to(server, Profile(latency_ms=10)) as link:
        timer = threading.Timer(0.3, server.stop)
        timer.start()
        started = time.monotonic()
        with pytest.raises(TransferFailed, match="stopping"):
            fetch(link.address, "file", inbox, config=FAST)
        assert time.monotonic() - started < 2
        timer.join()
    assert list(inbox.iterdir()) == []


def test_start_and_stop_many_times_on_one_port(shared, inbox):
    put(shared, "file", b"again")
    server = RUDPServer(shared).start()
    port = server.address[1]
    server.stop()
    server = RUDPServer(shared, ("127.0.0.1", port))
    config = replace(FAST, linger=0)
    for _ in range(20):
        server.start()
        assert fetch(server.address, "file", inbox, config=config, replace=True).size == 5
        server.stop()
        server.stop()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", port))


def test_a_taken_port_is_an_error_at_start(shared):
    with RUDPServer(shared) as first:
        second = RUDPServer(shared, first.address)
        with pytest.raises(OSError):
            second.start()
        assert not second.running


@pytest.mark.parametrize("host", ["0.0.0.0", "8.8.8.8", "192.168.1.5"])
def test_only_loopback(shared, host):
    with pytest.raises(ValueError, match="loopback"):
        RUDPServer(shared, (host, 0))
