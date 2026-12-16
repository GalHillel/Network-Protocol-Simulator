# Network Protocol Simulator

[![CI](https://github.com/GalHillel/Network-Protocol-Simulator/actions/workflows/ci.yml/badge.svg)](https://github.com/GalHillel/Network-Protocol-Simulator/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

UDP may lose a packet, deliver it twice or deliver it late. This project builds a reliable file transfer on top of it, breaks the network on purpose, and shows what each packet does about it.

![A real transfer, shown at one fifth of its speed. The link loses packets 12 and 66, a timer runs out, and they are sent again.](docs/images/demo.gif)

Every line above is a datagram that crossed a real socket. The picture on the right is drawn from the bytes that arrived.

## Try it

You need Python 3.10 or newer. Nothing else is installed.

```bash
git clone https://github.com/GalHillel/Network-Protocol-Simulator
cd Network-Protocol-Simulator
python -m pip install .
netlab
```

`netlab` opens the lab in your browser. **Interview demo** plays five experiments in about a minute. For the same experiments in a terminal:

```console
$ netlab demo
...
experiment                    method                       result       s  kbit/s  lost  timeouts  resent  dup  RTT ms
----------------------------  ---------------------------  --------  ----  ------  ----  --------  ------  ---  ------
A calm link                   Stop-and-Wait                verified  1.62     532     0         0       0    0    17.3
Chosen losses                 Stop-and-Wait                verified  2.13     405     4         4       4    2    17.4
Random losses, one at a time  Stop-and-Wait                verified  6.56     132    23        23      23    5    35.2
Random losses, 16 at a time   Selective Repeat, window 16  verified  0.65   1,337    23         2      18    0    37.5
The link dies                 Stop-and-Wait                failed       -       -     7         5       4    0    17.5
```

Everything runs on loopback, without administrator rights and without the internet.

## What is inside

| Part | What it does |
| --- | --- |
| [RUDP](src/netlab/rudp) | A transport over UDP with its own wire format: Stop-and-Wait and Selective Repeat, timeouts from measured round trips, fast retransmit, sessions, CRC-32 for packets and SHA-256 for files. |
| [The link](src/netlab/impairment.py) | Loses, delays, duplicates and reorders packets, limits bandwidth and goes down. A seed decides which packets are lost, so a run can be repeated. |
| [HTTP/1.1](src/netlab/http) | A file server and client on TCP sockets, for comparison. |
| [DNS](src/netlab/dns) | A caching forwarder and a small zone to ask, with TTLs, negative answers and a codec written here. |
| [DHCP](src/netlab/dhcp) | Discover, offer, request and acknowledge, with leases that expire. |
| [The lab](src/netlab/web) | A local page that replays the recorded events. |

```mermaid
flowchart LR
  C[Client] <-->|real datagrams| L[Link<br/>loss, delay, reordering]
  L <-->|real datagrams| S[Server]
  C -.-> T[(Trace)]
  L -.-> T
  S -.-> T
  T --> M[Metrics]
  T --> U[Visual lab]
  T --> W[Wireshark, CSV, JSON]
```

The link stands between the two with its own sockets. The client and the server do not know that it is there, so the protocol under test is the same code with and without faults. All numbers, charts and animations are computed from the trace.

## The reliable transport

The reliability logic has no sockets, threads or clock. It receives packets and the time, and returns the packets to send. That is why the tests can push it through 240 random networks, with up to 40% loss and heavy reordering, in seconds and with the same result each time.

Stop-and-Wait is this engine with a window of 1. With a larger window it becomes Selective Repeat: each packet has its own timer, and the receiver keeps what arrives early. On the same bad link, with the same seed, a window of 16 is about ten times faster in the table above.

[How RUDP works](docs/rudp.md) has the packet format, the state machines and the decisions behind them.

## Measurements

Median speed of a 256 KiB file in Mbit/s, five runs, Windows 11, Python 3.13. `netlab bench` measures your computer.

| Link | RUDP, window 1 | RUDP, window 8 | RUDP, window 64 | HTTP over TCP |
| :--- | ---: | ---: | ---: | ---: |
| No delay | 29.39 | 41.94 | 52.98 | 97.00 |
| RTT 20 ms | 0.44 | 3.06 | 14.66 | 59.69 |
| RTT 100 ms | 0.09 | 0.68 | 3.34 | 17.31 |
| RTT 20 ms, 2% loss | 0.36 | 2.58 | 11.03 | not comparable |
| RTT 20 ms, 10% loss | 0.17 | 1.26 | 8.84 | not comparable |
| RTT 20 ms, 4 Mbit/s | 0.39 | 2.74 | 2.94 | 3.75 |

TCP is faster here, as it should be: it runs in the kernel and has decades of work in it. The lab's link cannot lose a TCP segment, so those cells are empty instead of unfair.

In a separate test the Linux kernel drops packets of both. TCP wins up to 1% loss. At 10%, RUDP with a window of 64 reaches 9.6 Mbit/s and TCP 2.3, for a reason that is nothing to be proud of: TCP slows down to protect the network, and RUDP does not. [Performance](docs/performance.md) explains all of these numbers.

## The lab

| | |
| --- | --- |
| ![A window of 16 on a lossy link](docs/images/lab.png) | ![The fields and bytes of one packet](docs/images/packet.png) |
| Pause, step and slow down a run. The sliders change the link. | Click a packet to see its real bytes. |
| ![DNS cache and DHCP leases](docs/images/services.png) | ![The same file with four methods](docs/images/compare.png) |
| Ask DNS twice, then stop the zone server and ask again. | Compare methods on one link. |

## Commands

```bash
netlab run --profile unstable --window 32 --packets   # one experiment, packet by packet
netlab run --profile lossy --seed 7 --save run.json   # keep it and open it in the lab later
netlab export run.json run.pcapng                     # read it with Wireshark
netlab serve ./folder                                 # share a folder over RUDP and HTTP
netlab get rudp://127.0.0.1:7878/report.pdf           # fetch from another terminal
netlab bench                                          # measure this computer
```

`netlab COMMAND --help` explains the options. [Wireshark](docs/wireshark.md) covers live captures, the export and the included dissector.

## Limits

This is a lab for learning and testing, not a network stack for production.

- RUDP has no encryption, no authentication and no congestion control. Its window is fixed. Do not use it on a shared network.
- All services accept only loopback addresses.
- DNS is a forwarder for one built-in zone. It does not walk from the root servers, and it has no TCP fallback, EDNS or DNSSEC.
- DHCP sends its answers directly and not by broadcast, and it never configures a network interface.
- HTTP supports GET and HEAD.

## Development

```bash
python -m pip install -e ".[dev]"
python -m pytest
```

The tests run on Linux, Windows and macOS. They include real transfers through every kind of fault, damaged and hostile input, a browser test of the lab, and checks against tools that were not written here: dnspython, Python's `http.client` and tshark.

[Architecture](docs/architecture.md) · [RUDP](docs/rudp.md) · [HTTP, DNS and DHCP](docs/protocols.md) · [Performance](docs/performance.md) · [Wireshark](docs/wireshark.md) · [Changelog](CHANGELOG.md)

Built by Gal Hillel. It began as a university project in computer networks and was rebuilt for version 1.0. [MIT License](LICENSE). The lab uses the [Archivo](src/netlab/web/static/fonts/LICENSE-archivo.txt) typeface under the SIL Open Font License.
