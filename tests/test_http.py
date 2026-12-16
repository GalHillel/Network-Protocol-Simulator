import http.client
import os
import socket
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from netlab.http import HTTPError, HTTPServer, download
from netlab.impairment import Profile
from netlab.link import TCPLink


@pytest.fixture
def server(shared):
    (shared / "a.txt").write_bytes(b"alpha")
    (shared / "b.bin").write_bytes(os.urandom(3_000_000))
    with HTTPServer(shared, head_timeout=0.5, max_connections=8) as server:
        yield server


def connect(server):
    return socket.create_connection(server.address, timeout=5)


def read_all(sock):
    data = b""
    while piece := sock.recv(65536):
        data += piece
    return data


def ask(server, request):
    with connect(server) as sock:
        sock.sendall(request)
        return read_all(sock)


def test_download_is_exact(server, shared, inbox):
    result = download(server.address, "b.bin", inbox)
    assert result.path.read_bytes() == (shared / "b.bin").read_bytes()


def test_a_client_we_did_not_write_understands_the_server(server, shared):
    """Python's own http.client, with two requests on one connection."""
    peer = http.client.HTTPConnection(*server.address, timeout=5)
    for name in ("b.bin", "a.txt"):
        peer.request("GET", f"/{name}")
        answer = peer.getresponse()
        assert answer.status == 200
        assert answer.read() == (shared / name).read_bytes()
        assert not answer.will_close
    peer.request("HEAD", "/b.bin")
    answer = peer.getresponse()
    assert (answer.status, answer.getheader("Content-Length")) == (200, "3000000")
    assert answer.read() == b""
    peer.close()


def test_empty_file_and_head_of_a_missing_file_keep_the_connection_in_step(server, shared, inbox):
    (shared / "empty").write_bytes(b"")
    assert download(server.address, "empty", inbox).size == 0
    peer = http.client.HTTPConnection(*server.address, timeout=5)
    for method, name, body in (
        ("GET", "empty", b""),
        ("HEAD", "gone", b""),
        ("GET", "a.txt", b"alpha"),
    ):
        peer.request(method, f"/{name}")
        assert peer.getresponse().read() == body
    peer.close()


def test_request_split_into_single_bytes(server):
    with connect(server) as sock:
        for byte in b"GET /a.txt HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n":
            sock.sendall(bytes([byte]))
        answer = read_all(sock)
    assert answer.startswith(b"HTTP/1.1 200 OK\r\n")
    assert answer.endswith(b"\r\n\r\nalpha")


def test_two_requests_in_one_segment(server):
    one = b"GET /a.txt HTTP/1.1\r\nHost: x\r\n\r\n"
    two = b"GET /a.txt HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"
    assert ask(server, one + two).count(b"\r\n\r\nalpha") == 2


@pytest.mark.parametrize(
    "request_bytes,status",
    [
        (b"nonsense\r\n\r\n", 400),
        (b"GET /a.txt HTTP/1.1\r\n\r\n", 400),
        (b"GET /a.txt HTTP/1.1\r\nHost: x\r\nHost: y\r\n\r\n", 400),
        (b"GET /a.txt HTTP/1.1\r\nHost : x\r\n\r\n", 400),
        (b"GET /a.txt HTTP/1.1\r\nHost: \xff\r\n\r\n", 400),
        (b"GET a.txt HTTP/1.1\r\nHost: x\r\n\r\n", 400),
        (b"GET /%ff HTTP/1.1\r\nHost: x\r\n\r\n", 400),
        (b"POST /a.txt HTTP/1.1\r\nHost: x\r\n\r\n", 405),
        (b"GET /a.txt HTTP/1.1\r\nHost: x\r\nContent-Length: 5\r\n\r\nhello", 413),
        (b"GET /a.txt HTTP/1.1\r\nHost: x\r\nContent-Length: -1\r\n\r\n", 400),
        (b"GET /a.txt HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n", 413),
        (b"GET /a.txt HTTP/2.0\r\nHost: x\r\n\r\n", 505),
        (b"GET / HTTP/1.1\r\nHost: x\r\n" + b"A: b\r\n" * 100 + b"\r\n", 431),
        (b"GET / HTTP/1.1\r\nHost: x\r\nA: " + b"b" * 20_000 + b"\r\n\r\n", 431),
    ],
)
def test_bad_requests_get_an_error_and_a_closed_connection(server, request_bytes, status):
    assert ask(server, request_bytes).startswith(f"HTTP/1.1 {status} ".encode())
    assert server.error is None


@pytest.mark.parametrize(
    "target,status",
    [
        ("/missing", 404),
        ("/../secret", 403),
        ("/%2e%2e%2fsecret", 403),
        ("/..%5csecret", 403),
        ("/C:%5cWindows%5cwin.ini", 403),
        ("/", 403),
    ],
)
def test_paths_outside_the_folder(server, shared, target, status):
    (shared.parent / "secret").write_bytes(b"secret")
    request = f"GET {target} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode()
    with connect(server) as sock:
        sock.sendall(request)
        sock.shutdown(socket.SHUT_WR)
        answer = read_all(sock)
    assert answer.startswith(f"HTTP/1.1 {status} ".encode())
    assert b"\r\n\r\nsecret" not in answer


def test_a_peer_that_never_finishes_its_headers_is_cut_off(server):
    with connect(server) as sock:
        started = time.monotonic()
        try:
            while time.monotonic() - started < 3:
                sock.sendall(b"GET"[:1])
                time.sleep(0.05)
        except OSError:
            pass
        assert time.monotonic() - started < 2


def test_connection_limit(server):
    idle = [connect(server) for _ in range(8)]
    deadline = time.monotonic() + 2
    while server.connections < 8 and time.monotonic() < deadline:
        time.sleep(0.005)
    with connect(server) as extra:
        assert read_all(extra).startswith(b"HTTP/1.1 503 ")
    for sock in idle:
        sock.close()


def test_parallel_downloads(server, shared, inbox):
    with ThreadPoolExecutor(8) as pool:
        jobs = [
            pool.submit(download, server.address, "b.bin", inbox, save_as=f"{i}") for i in range(8)
        ]
        for job in jobs:
            assert job.result().path.read_bytes() == (shared / "b.bin").read_bytes()


def test_client_notices_a_connection_that_ends_early(inbox):
    with socket.create_server(("127.0.0.1", 0)) as listener, ThreadPoolExecutor(1) as pool:

        def half():
            sock, _ = listener.accept()
            with sock:
                sock.recv(1000)
                sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nonly this")

        pool.submit(half)
        with pytest.raises(HTTPError, match="too early"):
            download(listener.getsockname(), "x", inbox)
    assert list(inbox.iterdir()) == []


def test_client_rejects_a_wrong_hash_and_an_error_status(server, inbox):
    with pytest.raises(HTTPError) as failure:
        download(server.address, "missing", inbox)
    assert failure.value.status == 404
    with socket.create_server(("127.0.0.1", 0)) as listener, ThreadPoolExecutor(1) as pool:

        def wrong():
            sock, _ = listener.accept()
            with sock:
                sock.recv(1000)
                sock.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nRepr-Digest: sha-256=:AA:\r\n\r\nhi"
                )

        pool.submit(wrong)
        with pytest.raises(HTTPError, match="hash"):
            download(listener.getsockname(), "x", inbox)
    assert list(inbox.iterdir()) == []


def test_stop_ends_open_connections_at_once(shared):
    """On Windows a socket shut down by another thread does not wake its recv."""
    (shared / "a.txt").write_bytes(b"alpha")
    server = HTTPServer(shared, head_timeout=30)
    for part in (b"", b"GET /a.txt HT", b"GET /a.txt HTTP/1.1\r\nHost: x\r\n\r\n") * 3:
        server.start()
        with connect(server) as sock:
            sock.sendall(part)
            time.sleep(0.02)
            started = time.monotonic()
            server.stop()
            assert time.monotonic() - started < 0.5
        assert server.connections == 0


def test_stop_of_the_link_ends_its_connections(server):
    with (
        TCPLink(server.address, Profile(latency_ms=5)) as link,
        socket.create_connection(link.address),
    ):
        time.sleep(0.05)
        started = time.monotonic()
        link.stop()
        assert time.monotonic() - started < 0.5


def test_delay_and_bandwidth_of_the_tcp_link_are_real(server, shared, inbox):
    with TCPLink(server.address, Profile(latency_ms=60)) as link:
        assert download(link.address, "a.txt", inbox).seconds >= 0.12
    (shared / "c").write_bytes(bytes(100_000))
    with TCPLink(server.address, Profile(bandwidth_kbps=2_000)) as link:
        assert 0.35 < download(link.address, "c", inbox).seconds < 1.0
