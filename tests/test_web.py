"""The local API, as the page and as a hostile website would use it."""

import http.client
import json
import threading
import time

import pytest

from netlab.lab.experiment import workspace
from netlab.web.server import Lab, LabServer


class Client:
    def __init__(self, server):
        self.server = server
        self.host = f"127.0.0.1:{server.server_address[1]}"

    def __call__(self, method, path, body=None, *, headers=None, raw=False):
        peer = http.client.HTTPConnection(self.host, timeout=20)
        data = body if isinstance(body, bytes) else json.dumps(body or {}).encode()
        sent = {"Origin": f"http://{self.host}", **(headers or {})}
        peer.request(method, path, data if method == "POST" else None, sent)
        answer = peer.getresponse()
        content = answer.read()
        peer.close()
        return answer.status, content if raw else json.loads(content), answer

    def finish(self, run):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            item = self("GET", f"/api/runs/{run}")[1]
            if item["status"] != "running":
                return item
            time.sleep(0.02)
        raise AssertionError("the run did not end")


@pytest.fixture(scope="module")
def lab_server(tmp_path_factory):
    lab = Lab(home=tmp_path_factory.mktemp("home"))
    server = LabServer(0, lab)
    lab.services.start_all()
    thread = threading.Thread(target=server.serve_forever, args=(0.05,))
    thread.start()
    yield server
    server.stopping.set()
    server.shutdown()
    server.server_close()
    thread.join(5)
    lab.close()


@pytest.fixture
def ask(lab_server):
    return Client(lab_server)


@pytest.fixture
def nothing_left_behind():
    """The shared server keeps its threads between tests."""


FAST = {"profile": "perfect", "window": 16}


def test_run_through_the_api(ask):
    status, brief, _ = ask("POST", "/api/runs", FAST)
    assert (status, brief["status"]) == (200, "running")
    item = ask.finish(brief["id"])
    assert item["status"] == "done"
    assert item["summary"]["verified"]
    kinds = {event["kind"] for event in item["events"]}
    assert {"send_data", "packet", "deliver", "verified", "complete"} <= kinds
    assert any("bytes" in event for event in item["events"])


def test_packet_is_explained_from_its_real_bytes(ask):
    item = ask.finish(ask("POST", "/api/runs", FAST)[1]["id"])
    seen = set()
    for event in item["events"]:
        if event["packet"] and event["data"]["type"] not in seen:
            seen.add(event["data"]["type"])
            detail = ask("GET", f"/api/runs/{item['id']}/packets/{event['id']}")[1]
            assert detail["error"] == ""
            assert detail["size"] == event["data"]["size"]
            assert detail["fields"][2]["value"].startswith(event["data"]["type"])
            covered = sum(field["length"] for field in detail["fields"])
            assert covered == detail["size"]  # every byte belongs to one field
    assert seen == {"OPEN", "ACCEPT", "DATA", "ACK", "FIN", "FINACK"}


def test_save_open_export_and_delete(ask):
    run = ask.finish(ask("POST", "/api/runs", FAST)[1]["id"])
    name = ask("POST", f"/api/runs/{run['id']}/save")[1]["name"]
    assert name in [item["name"] for item in ask("GET", "/api/saved")[1]]
    copy = ask("POST", f"/api/saved/{name}")[1]
    assert copy["recorded"]
    assert copy["summary"] == run["summary"]
    for suffix, start in (("json", b"{"), ("csv", b"id,"), ("pcapng", b"\x0a\x0d\x0d\x0a")):
        status, data, _ = ask("GET", f"/api/runs/{run['id']}/export?as={suffix}", raw=True)
        assert status == 200
        assert data.startswith(start)
    again = ask("POST", "/api/import", ask("GET", f"/api/runs/{run['id']}/export", raw=True)[1])
    assert again[1]["summary"] == run["summary"]
    assert ask("DELETE", f"/api/saved/{name}")[0] == 200
    assert ask("POST", f"/api/saved/{name}")[0] == 404
    assert ask("DELETE", f"/api/runs/{copy['id']}")[0] == 200


def test_cancel(ask):
    run = ask("POST", "/api/runs", {"profile": "latency"})[1]
    time.sleep(0.3)
    ask("POST", f"/api/runs/{run['id']}/cancel")
    assert ask.finish(run["id"])["status"] == "cancelled"


def test_upload_and_send_a_file(ask):
    assert ask("POST", "/api/files/%D7%A7%D7%95%D7%91%D7%A5.txt", b"hello")[0] == 200
    run = ask("POST", "/api/runs", {**FAST, "file": "קובץ.txt"})[1]
    assert ask.finish(run["id"])["summary"]["bytes"] == 5


def test_dns_and_dhcp_over_the_api(ask):
    first = ask("POST", "/api/dns", {"name": "files.lab.test", "type": "A"})[1]
    assert [a["data"] for a in first["answers"]] == ["www.lab.test", "10.77.0.20"]
    assert ask("POST", "/api/dns", {"name": "nope.lab.test"})[1]["rcode"] == "NXDOMAIN"
    lease = ask("POST", "/api/dhcp", {"action": "acquire", "client": 7})[1]
    assert lease["address"].startswith("10.77.0.")
    assert (
        ask("POST", "/api/dhcp", {"action": "renew", "client": 7})[1]["address"] == lease["address"]
    )
    assert ask("POST", "/api/dhcp", {"action": "release", "client": 7})[1]["ok"]
    events = ask("GET", "/api/services/events")[1]
    packet = next(e for e in events if e["proto"] == "dhcp" and e["kind"] == "send")
    detail = ask("GET", f"/api/services/packet/{packet['id']}")[1]
    assert detail["fields"][5]["value"] == "63825363"


def test_services_stop_and_start_and_the_cache_survives_the_zone(ask):
    question = {"name": "www.lab.test", "type": "A"}
    assert ask("POST", "/api/dns", question)[1]["ok"]
    state = ask("POST", "/api/services/dns-zone/stop")[1]
    assert not next(s for s in state["services"] if s["name"] == "dns-zone")["running"]
    assert ask("POST", "/api/dns", question)[1]["answers"]  # from the cache
    other = {"name": "mail.lab.test", "type": "AAAA"}
    assert ask("POST", "/api/dns", other)[1].get("rcode") in ("SERVFAIL", None)
    ask("POST", "/api/services/dns-zone/start")
    assert ask("POST", "/api/dns", other)[1]["rcode"] == "NOERROR"
    ask("POST", "/api/services/dns/stop")
    status, item, _ = ask("POST", "/api/dns", question)
    assert (status, item["error"]) == (400, "the DNS forwarder is stopped")
    ask("POST", "/api/services/dns/start")


def test_events_are_streamed(ask):
    peer = http.client.HTTPConnection(ask.host, timeout=10)
    peer.request("GET", "/api/stream")
    stream = peer.getresponse()
    assert stream.getheader("Content-Type") == "text/event-stream"
    run = ask("POST", "/api/runs", FAST)[1]["id"]
    ids, ended = [], False
    while not ended:
        line = stream.readline()
        if line.startswith(b"data: "):
            for message in json.loads(line[6:]):
                if message["type"] == "event" and message["run"] == run:
                    ids.append(message["event"]["id"])
                ended |= message["type"] == "run" and message["run"]["status"] == "done"
    peer.close()
    assert ids == list(range(len(ids)))  # all of them, in order


# -- what must not work ---------------------------------------------------------------


def test_another_website_cannot_use_the_lab(ask):
    for origin in ("http://evil.example", "null", ""):
        assert ask("POST", "/api/runs", FAST, headers={"Origin": origin})[0] == 403
    for host in ("evil.example", f"evil.example:{ask.server.server_address[1]}"):
        assert ask("GET", "/api/state", headers={"Host": host})[0] == 403


def test_pages_have_a_strict_policy(ask):
    _, _, answer = ask("GET", "/", raw=True)
    policy = answer.getheader("Content-Security-Policy")
    assert "default-src 'none'" in policy
    assert "unsafe" not in policy


@pytest.mark.parametrize(
    "path", ["/../server.py", "/..%2fserver.py", "/%2e%2e/server.py", "/C:%5cx", "/api", "/nothing"]
)
def test_files_outside_the_page_are_not_served(ask, path):
    assert ask("GET", path)[0] == 404


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b'{"window": 0}',
        b'{"window": "many"}',
        b'{"profile": "nope"}',
        b'{"profile": {"loss": 7}}',
        b'{"file": "../secret"}',
        b'{"unknown": 1}',
    ],
)
def test_bad_experiments_are_refused(ask, body):
    status, item, _ = ask("POST", "/api/runs", body)
    assert status in (400, 404)
    assert item["error"]


def test_bad_names_and_sizes_are_refused(ask):
    for path in ("/api/files/..%5Cx", "/api/files/a%3Ab", "/api/files/nul"):
        assert ask("POST", path, b"x")[0] == 400
    assert ask("POST", "/api/files/landscape.bmp", b"x")[0] == 409
    huge = {"Content-Length": str(10**9)}
    assert ask("POST", "/api/files/big", b"x", headers=huge)[0] == 413
    for path in ("/api/saved/..%5C..%5Cx", "/api/saved/x"):
        assert ask("POST", path)[0] in (400, 404)


def test_sample_is_private_to_the_process(tmp_path):
    with workspace() as one, workspace() as two:
        assert one != two
