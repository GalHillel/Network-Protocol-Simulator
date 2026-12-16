"""The ``netlab`` command."""

from __future__ import annotations

import argparse
import csv
import io
import json
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import __version__
from .impairment import PROFILES
from .lab import SCENARIOS, Plan, Run, perform
from .lab.benchmark import benchmark, markdown
from .lab.experiment import workspace
from .pcap import write_pcapng
from .trace import Event


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = _parser().parse_args(argv)
    try:
        return int(args.function(args) or 0)
    except KeyboardInterrupt:
        print()
        return 130
    except (OSError, ValueError, RuntimeError) as error:
        print(f"netlab: {error}", file=sys.stderr)
        return 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="netlab",
        description="A network protocol lab. Without a command it opens the visual lab.",
    )
    parser.add_argument("--version", action="version", version=f"netlab {__version__}")
    parser.set_defaults(function=_ui, port=8600, no_browser=False)
    commands = parser.add_subparsers(title="commands", metavar="")

    ui = commands.add_parser("ui", help="open the visual lab in the browser")
    ui.add_argument("--port", type=int, default=8600, help="default: 8600; 0 takes any free port")
    ui.add_argument("--no-browser", action="store_true", help="only print the address")
    ui.set_defaults(function=_ui)

    demo = commands.add_parser("demo", help="run the five demo experiments in the terminal")
    demo.add_argument("--packets", action="store_true", help="print what happens to each packet")
    demo.set_defaults(function=_demo)

    run = commands.add_parser("run", help="run one experiment")
    run.add_argument("--profile", choices=sorted(PROFILES), default="lossy")
    run.add_argument("--protocol", choices=("rudp", "http"), default="rudp")
    run.add_argument("--window", type=int, default=1, help="1 is Stop-and-Wait (default)")
    run.add_argument("--chunk", type=int, default=1200, help="bytes of file in each packet")
    run.add_argument("--seed", type=int, default=1, help="the same seed loses the same packets")
    run.add_argument("--file", type=Path, help="send this file instead of the sample picture")
    run.add_argument("--packets", action="store_true", help="print what happens to each packet")
    run.add_argument("--save", type=Path, metavar="RUN.json", help="keep the run for later")
    run.add_argument("--json", action="store_true", help="print the summary as JSON")
    run.set_defaults(function=_run)

    show = commands.add_parser("export", help="convert a saved run to pcapng or CSV")
    show.add_argument("run", type=Path)
    show.add_argument("output", type=Path, help="a name that ends in .pcapng or .csv")
    show.set_defaults(function=_export)

    bench = commands.add_parser("bench", help="measure every method on six links")
    bench.add_argument("--repeats", type=int, default=5)
    bench.add_argument("--json", type=Path, metavar="FILE", help="also write the full results")
    bench.set_defaults(function=_bench)

    serve = commands.add_parser("serve", help="share a folder over RUDP and HTTP on loopback")
    serve.add_argument("folder", type=Path)
    serve.add_argument("--rudp-port", type=int, default=7878)
    serve.add_argument("--http-port", type=int, default=8080)
    serve.set_defaults(function=_serve)

    get = commands.add_parser("get", help="download from 'netlab serve'")
    get.add_argument("url", help="rudp://127.0.0.1:7878/NAME or http://127.0.0.1:8080/NAME")
    get.add_argument("folder", type=Path, nargs="?", default=Path())
    get.add_argument("--window", type=int, default=32)
    get.set_defaults(function=_get)
    return parser


# -- commands -------------------------------------------------------------------


def _ui(args: argparse.Namespace) -> int:
    from .web.server import serve  # noqa: PLC0415  (only this command needs it)

    return serve(args.port, open_browser=not args.no_browser)


def _demo(args: argparse.Namespace) -> int:
    rows = []
    surprises = 0
    with workspace() as folder:
        for number, scenario in enumerate(SCENARIOS, 1):
            print(f"\n{number}. {scenario.plan.title} ({scenario.plan.method})")
            print(f"   {scenario.story}")
            run = Run(scenario.plan)
            if args.packets:
                run.trace.listen(_print_event)
            perform(run, Path(folder))
            surprises += run.status != scenario.expect
            print(f"   Result: {_outcome(run)}")
            rows.append(run)
    print("\n" + _table(rows))
    if surprises:
        print(f"\n{surprises} experiments did not end as expected.")
        return 1
    print("\nEvery experiment ended as expected: four verified files and one clean failure.")
    return 0


def _run(args: argparse.Namespace) -> int:
    with workspace() as folder:
        name = "landscape.bmp"
        if args.file:
            name = args.file.name
            (Path(folder) / name).write_bytes(args.file.read_bytes())
        plan = Plan(
            protocol=args.protocol,
            file=name,
            window=args.window,
            chunk=args.chunk,
            seed=args.seed,
            profile=PROFILES[args.profile],
        )
        run = Run(plan)
        if args.packets:
            run.trace.listen(_print_event)
        perform(run, Path(folder))
    if args.save:
        args.save.write_text(run.to_json(), encoding="utf-8")
    if args.json:
        print(json.dumps({"status": run.status, "error": run.error, **run.summary}, indent=2))
    else:
        print(f"{plan.method} on '{plan.profile.name}', seed {plan.seed}: {_outcome(run)}")
        print(_table([run]))
    return 0 if run.status == "done" else 1


def _export(args: argparse.Namespace) -> int:
    run = Run.from_json(args.run.read_text(encoding="utf-8"))
    args.output.write_bytes(export(run, args.output.suffix))
    print(f"Wrote {args.output}")
    return 0


def export(run: Run, suffix: str) -> bytes:
    """A run as ``.json``, ``.csv`` or ``.pcapng``."""
    events = run.trace.events()
    if suffix == ".json":
        return run.to_json().encode("utf-8")
    if suffix == ".pcapng":
        return write_pcapng(events, run.started_at)
    if suffix == ".csv":
        out = io.StringIO(newline="")
        writer = csv.writer(out)
        writer.writerow(["id", "seconds", "source", "protocol", "event", "details"])
        for e in events:
            details = json.dumps(e.data, ensure_ascii=False)
            writer.writerow([e.id, f"{e.t:.6f}", e.source, e.proto, e.kind, details])
        return out.getvalue().encode("utf-8")
    raise ValueError("the output name must end in .pcapng, .csv or .json")


def _bench(args: argparse.Namespace) -> int:
    report = benchmark(args.repeats, lambda text: print(text, file=sys.stderr))
    if args.json:
        args.json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(
        f"Median goodput in Mbit/s for a {report['bytes'] // 1024} KiB file, "
        f"{report['repeats']} runs. {report['system']}, Python {report['python']}, "
        f"{report['date']}.\n"
    )
    print(markdown(report))
    return 0


def _serve(args: argparse.Namespace) -> int:
    from .http import HTTPServer  # noqa: PLC0415
    from .rudp import RUDPServer  # noqa: PLC0415

    if not args.folder.is_dir():
        raise ValueError(f"{args.folder} is not a folder")
    rudp = RUDPServer(args.folder, ("127.0.0.1", args.rudp_port))
    http = HTTPServer(args.folder, ("127.0.0.1", args.http_port))
    with rudp, http:
        print(f"Sharing {args.folder.resolve()} with this computer only. Stop with Ctrl+C.")
        print(f"  rudp://127.0.0.1:{rudp.address[1]}/NAME")
        print(f"  http://127.0.0.1:{http.address[1]}/NAME", flush=True)
        while rudp.running and http.running:
            time.sleep(0.2)
    raise RuntimeError("a server stopped because of an error")


def _get(args: argparse.Namespace) -> int:
    from .http import HTTPError, download  # noqa: PLC0415
    from .rudp import Config, TransferFailed, fetch  # noqa: PLC0415

    url = urlsplit(args.url)
    if url.scheme not in ("rudp", "http") or not url.hostname or not url.port:
        raise ValueError("the address looks like rudp://127.0.0.1:7878/NAME")
    server, name = (url.hostname, url.port), unquote(url.path[1:])
    cancel = threading.Event()
    try:
        if url.scheme == "rudp":
            got = fetch(server, name, args.folder, config=Config(window=args.window), cancel=cancel)
            path, size, digest, seconds = got.path, got.size, got.sha256, got.seconds
        else:
            answer = download(server, name, args.folder, cancel=cancel)
            path, size, digest, seconds = answer.path, answer.size, answer.sha256, answer.seconds
    except (TransferFailed, HTTPError) as error:
        raise RuntimeError(f"nothing was saved: {error}") from error
    print(f"{path}: {size:,} bytes in {seconds:.2f} s, SHA-256 {digest}")
    return 0


# -- output ----------------------------------------------------------------------


def _outcome(run: Run) -> str:
    if run.status != "done":
        return f"{run.status}: {run.error}. No file was left behind."
    summary = run.summary
    return (
        f"verified, {summary['bytes']:,} bytes in {summary['seconds']:.2f} s, "
        f"SHA-256 {summary['sha256'][:16]}..."
    )


def _table(runs: list[Run]) -> str:
    head = (
        "experiment",
        "method",
        "result",
        "s",
        "kbit/s",
        "lost",
        "timeouts",
        "resent",
        "dup",
        "RTT ms",
    )
    rows: list[tuple[str, ...]] = [head]
    for run in runs:
        s = run.summary
        rows.append(
            (
                run.plan.title or run.plan.profile.name,
                run.plan.method,
                "verified" if run.status == "done" else run.status,
                *(
                    "-" if s.get(key) is None else f"{s[key]:{form}}"
                    for key, form in (
                        ("seconds", ".2f"),
                        ("goodput_kbps", ",.0f"),
                        ("dropped", "d"),
                        ("timeouts", "d"),
                        ("retransmissions", "d"),
                        ("duplicates", "d"),
                        ("rtt_ms", ".1f"),
                    )
                ),
            )
        )
    widths = [max(len(row[i]) for row in rows) for i in range(len(head))]
    lines = [
        "  ".join(
            cell.ljust(w) if i < 3 else cell.rjust(w)
            for i, (cell, w) in enumerate(zip(row, widths, strict=True))
        )
        for row in rows
    ]
    lines.insert(1, "  ".join("-" * width for width in widths))
    return "\n".join(line.rstrip() for line in lines)


_QUIET = {"rtt", "send_ack", "start", "end", "packet", "state"}


def _print_event(event: Event) -> None:
    if event.kind in _QUIET or (event.source == "link" and event.kind == "deliver"):
        return
    data = {
        k: v
        for k, v in event.data.items()
        if k not in ("session", "sha256") and v not in (None, "")
    }
    details = " ".join(f"{key}={value}" for key, value in data.items())
    print(f"   {event.t * 1000:9.1f} ms  {event.source:<8} {event.kind:<12} {details}"[:160])
