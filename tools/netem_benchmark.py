"""TCP and RUDP under the same real packet loss. Linux only, needs root.

The lab's own link sits between two sockets, so it cannot lose a TCP segment. This
tool asks the Linux kernel to do it instead: ``tc netem`` on the loopback device of
a private network namespace. Nothing outside that namespace is touched, and it
disappears at the end.

    sudo python tools/netem_benchmark.py --repeats 5
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from statistics import median

NAME = "netlab-bench"
SIZE = 512 * 1024
LINKS = (("no loss", 0), ("1% loss", 1), ("5% loss", 5), ("10% loss", 10))
DELAY_MS = 10
METHODS = (("RUDP, window 1", 1), ("RUDP, window 64", 64), ("HTTP over TCP", 0))


def run(*command: str) -> None:
    subprocess.run(command, check=True)


def outside(arguments: list[str]) -> int:
    if sys.platform != "linux" or os.geteuid() != 0:
        print("This needs Linux and root, for a private network namespace.", file=sys.stderr)
        return 2
    run("ip", "netns", "add", NAME)
    try:
        inside = ["ip", "netns", "exec", NAME]
        run(*inside, "ip", "link", "set", "lo", "mtu", "1500", "up")
        # Otherwise the kernel hands netem one 64 KB "packet" for 45 segments, and a
        # loss would hit TCP far harder than RUDP.
        run(*inside, "ethtool", "-K", "lo", "tso", "off", "gso", "off", "gro", "off")
        return subprocess.run(
            [*inside, sys.executable, __file__, "--inside", *arguments], check=False
        ).returncode
    finally:
        run("ip", "netns", "delete", NAME)


def measure(repeats: int) -> None:
    from netlab.http import HTTPServer, download  # noqa: PLC0415
    from netlab.lab.samples import noise  # noqa: PLC0415
    from netlab.rudp import Config, RUDPServer, fetch  # noqa: PLC0415

    congestion = Path("/proc/sys/net/ipv4/tcp_congestion_control").read_text().strip()
    print(
        f"Median goodput in Mbit/s, {SIZE // 1024} KiB, RTT {2 * DELAY_MS} ms, {repeats} runs, "
        f"loss by tc netem in both directions. Linux {os.uname().release}, TCP {congestion}, "
        f"Python {sys.version.split()[0]}.\n"
    )
    print("| Link | " + " | ".join(name for name, _ in METHODS) + " |")
    print("| :--- |" + " ---: |" * len(METHODS))
    with tempfile.TemporaryDirectory() as folder:
        shared = Path(folder, "shared")
        shared.mkdir()
        (shared / "file").write_bytes(noise(SIZE))
        config = Config(window=64, max_retries=15)
        with RUDPServer(shared, config=config) as rudp, HTTPServer(shared) as http:
            for label, loss in LINKS:
                run(
                    *("tc", "qdisc", "replace", "dev", "lo", "root", "netem", "limit", "10000"),
                    *("delay", f"{DELAY_MS}ms", "loss", f"{loss}%"),
                )
                cells = []
                for _, window in METHODS:
                    speeds = []
                    for number in range(repeats):
                        inbox = Path(folder, f"{label}-{window}-{number}")
                        if window:
                            settings = Config(window=window, max_retries=15, linger=0)
                            result = fetch(rudp.address, "file", inbox, config=settings)
                        else:
                            result = download(http.address, "file", inbox, timeout=60)
                        speeds.append(result.size * 8 / result.seconds / 1e6)
                    cells.append(f"{median(speeds):.2f} ({min(speeds):.2f} to {max(speeds):.2f})")
                print(f"| {label} | " + " | ".join(cells) + " |", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.inside:
        return outside(sys.argv[1:])
    measure(args.repeats)
    return 0


if __name__ == "__main__":
    sys.exit(main())
