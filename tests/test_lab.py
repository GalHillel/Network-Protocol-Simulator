import csv
import io
import json
import struct
import threading
from pathlib import Path

import pytest

from netlab import cli
from netlab.lab import SCENARIOS, Plan, Run, perform, summarize
from netlab.lab.experiment import workspace
from netlab.lab.export import export
from netlab.lab.samples import PICTURE, noise, picture
from netlab.trace import Trace

from .conftest import kinds


@pytest.fixture(scope="module")
def runs():
    """Every demo experiment, performed once."""
    with workspace() as folder:
        yield {s.key: perform(Run(s.plan), Path(folder)) for s in SCENARIOS}


def test_every_scenario_ends_as_it_says(runs):
    assert {s.key: runs[s.key].status for s in SCENARIOS} == {s.key: s.expect for s in SCENARIOS}


def test_clean_scenario(runs):
    s = runs["clean"].summary
    assert (s["retransmissions"], s["dropped"], s["duplicates"], s["efficiency"]) == (0, 0, 0, 1.0)
    assert s["bytes"] == len(picture())
    assert s["data_packets"] == 91  # the number in the story


def test_chosen_losses_scenario_tells_the_truth(runs):
    run = runs["losses"]
    lost = [(d["type"], d["index"], d["copy"]) for d in kinds(run.trace, "drop")]
    assert lost == [("DATA", 12, 1), ("ACK", 31, 1), ("DATA", 66, 1), ("DATA", 66, 2)]
    # Each loss costs a timeout. A busy computer can add others, but not remove these.
    timeouts = [d["index"] for d in kinds(run.trace, "timeout")]
    assert [index for index in timeouts if index in (12, 30, 66)] == [12, 30, 66, 66]
    assert run.summary["dropped_by_cause"] == {"rule": 4}
    assert {30, 48} <= {d["index"] for d in kinds(run.trace, "duplicate")}
    first, second = kinds(run.trace, "timeout", index=66)
    assert second["waited_ms"] > 1.8 * first["waited_ms"]


def test_a_window_is_faster_on_the_same_bad_link(runs):
    slow, fast = runs["random"].summary, runs["window"].summary
    assert fast["seconds"] < slow["seconds"] / 3
    assert fast["sha256"] == slow["sha256"]


def test_failed_scenario_has_no_speed_and_no_hash(runs):
    s = runs["dead"].summary
    assert not s["verified"]
    assert s["seconds"] is s["goodput_kbps"] is s["throughput_kbps"] is None
    assert s["dropped_by_cause"].keys() == {"outage"}


def test_summary_agrees_with_the_events(runs):
    for run in runs.values():
        s, trace = run.summary, run.trace
        assert s["timeouts"] == len(kinds(trace, "timeout"))
        assert s["data_packets"] == len(kinds(trace, "send_data"))
        seen = [e for e in trace.events() if e.source == "link" and e.kind in ("packet", "drop")]
        assert s["packets"] == len(seen)
        assert s["wire_bytes"] == sum(len(e.raw) for e in seen)
        if s["verified"]:
            assert s["goodput_kbps"] == pytest.approx(s["bytes"] * 8 / s["seconds"] / 1000, abs=0.1)
            assert s["throughput_kbps"] > s["goodput_kbps"]


def test_delivered_pieces_make_the_file(runs):
    trace = runs["window"].trace
    pieces = [e.raw for e in trace.events() if e.source == "client" and e.kind == "deliver"]
    assert b"".join(pieces) == picture()


def test_http_run():
    with workspace() as folder:
        run = perform(Run(Plan(protocol="http")), Path(folder))
    assert run.status == "done"
    assert run.summary["bytes"] == len(picture())
    assert "retransmissions" not in run.summary  # TCP hides them, so we do not claim a number


def test_cancel(tmp_path):
    (tmp_path / "big").write_bytes(noise(400_000))
    cancel = threading.Event()
    run = Run(Plan(file="big", profile=SCENARIOS[0].plan.profile))
    threading.Timer(0.2, cancel.set).start()
    perform(run, tmp_path, cancel=cancel)
    assert (run.status, run.summary["verified"]) == ("cancelled", False)


def test_missing_file_is_a_failed_run(tmp_path):
    run = perform(Run(Plan(file="nope")), tmp_path)
    assert (run.status, run.error) == ("failed", "there is no such file")


# -- saving and exporting ------------------------------------------------------------


def test_saved_run_is_the_same_run(runs):
    run = runs["window"]
    copy = Run.from_json(run.to_json())
    assert copy.recorded
    assert copy.summary == run.summary
    assert [e.to_dict(with_raw=True) for e in copy.trace.events()] == [
        e.to_dict(with_raw=True) for e in Run.from_json(copy.to_json()).trace.events()
    ]


def test_numbers_in_a_saved_file_are_not_believed(runs):
    item = json.loads(runs["clean"].to_json())
    item["summary"]["goodput_kbps"] = 999_999
    assert Run.from_json(json.dumps(item)).summary == runs["clean"].summary


@pytest.mark.parametrize(
    "text", ["", "[]", "{}", '{"format":"netlab-run/1"}', '{"format":"x"}', "null"]
)
def test_other_files_are_refused(text):
    with pytest.raises(ValueError):
        Run.from_json(text)


def test_pcapng_is_well_formed_and_marks_what_was_lost(runs):
    run = runs["losses"]
    data = export(run, ".pcapng")
    position, packets, comments = 0, 0, 0
    while position < len(data):
        kind, size = struct.unpack_from("<II", data, position)
        assert size % 4 == 0
        assert struct.unpack_from("<I", data, position + size - 4) == (size,)
        if kind == 6:
            packets += 1
            _, _, _, captured, original = struct.unpack_from("<IIIII", data, position + 8)
            assert captured == original
            ip = data[position + 28 : position + 28 + captured]
            assert ip[0] == 0x45
            assert struct.unpack_from("!H", ip, 2) == (captured,)
            assert sum(struct.unpack("!10H", ip[:20])) % 0xFFFF == 0  # header checksum
            comments += b"Lost on the link: rule" in data[position : position + size]
        position += size
    assert packets == run.summary["packets"]
    assert comments == 4
    assert b"reconstructed, not captured" in data


def test_csv(runs):
    rows = list(csv.DictReader(io.StringIO(export(runs["clean"], ".csv").decode())))
    assert len(rows) == len(runs["clean"].trace.events())
    assert json.loads(rows[0]["details"])["method"] == "Stop-and-Wait"


# -- command line --------------------------------------------------------------------


def test_run_command_saves_and_exports(tmp_path, capsys):
    source = tmp_path / "דוגמה.txt"
    source.write_bytes(noise(5000))
    saved = tmp_path / "run.json"
    assert (
        cli.main(["run", "--profile", "perfect", "--file", str(source), "--save", str(saved)]) == 0
    )
    assert "verified, 5,000 bytes" in capsys.readouterr().out
    assert cli.main(["export", str(saved), str(tmp_path / "run.pcapng")]) == 0
    assert (tmp_path / "run.pcapng").stat().st_size > 5000
    assert cli.main(["export", str(saved), str(tmp_path / "run.txt")]) == 1


def test_run_command_as_json(capsys):
    assert cli.main(["run", "--profile", "perfect", "--json", "--window", "8"]) == 0
    assert json.loads(capsys.readouterr().out)["verified"] is True


def test_mistakes_on_the_command_line_are_explained(tmp_path, capsys):
    assert cli.main(["run", "--window", "999"]) == 1
    assert "window must be" in capsys.readouterr().err
    assert cli.main(["get", "ftp://x/y"]) == 1
    assert cli.main(["serve", str(tmp_path / "missing")]) == 1


def test_trace_is_bounded_and_ordered():
    trace = Trace(limit=10)
    seen = []
    stop = trace.listen(seen.append)
    for i in range(25):
        trace.emit("lab", "lab", "tick", n=i)
    stop()
    trace.emit("lab", "lab", "tick", n=99)
    assert [e.id for e in seen] == list(range(25))
    assert len(trace.events()) == 10
    assert trace.overflow == 16


def test_summary_of_nothing():
    assert summarize([], Plan())["verified"] is False


def test_picture_is_a_bitmap_and_never_changes():
    data = picture()
    assert data[:2] == b"BM"
    assert struct.unpack_from("<I", data, 2) == (len(data),)
    assert data == picture()
    assert PICTURE.endswith(".bmp")
