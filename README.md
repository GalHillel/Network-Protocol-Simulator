<picture>
  <source media="(prefers-color-scheme: light)" srcset="docs/media/banner-light.png">
  <img src="docs/media/banner-dark.png" alt="Network Protocol Simulator. Reliable file transfer over UDP, a link that breaks on purpose, and a lab that shows what every packet did. The lines are packets of a recorded run: number 12 is lost and sent again.">
</picture>

<p align="center">
  <a href="https://github.com/GalHillel/Network-Protocol-Simulator/actions/workflows/ci.yml"><img src="https://github.com/GalHillel/Network-Protocol-Simulator/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
  <a href="https://github.com/GalHillel/Network-Protocol-Simulator/releases/latest"><img src="https://img.shields.io/github/v/release/GalHillel/Network-Protocol-Simulator?color=c78f2e" alt="Release"></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-4a9fe0" alt="Python 3.10 or newer">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-3fb58f" alt="MIT license"></a>
</p>

<p align="center">
  <a href="#try-it">Try it</a> &nbsp;&nbsp; <a href="#how-it-works">How it works</a> &nbsp;&nbsp; <a href="#the-lab">The lab</a> &nbsp;&nbsp; <a href="#measurements">Measurements</a> &nbsp;&nbsp; <a href="#documentation">Documentation</a>
</p>

UDP may lose a packet, repeat it or deliver it late, and it tells nobody. This project builds a reliable file transfer on top of it in Python, runs it across a network that fails in ways you choose, and records what happens to each packet. There is also HTTP, DNS and DHCP, all written from the RFCs up, with no dependencies.

![Two real transfers. Packet 12 is lost, a timer runs out and it is sent again. Then 16 packets travel at once over a link that loses 12% of them, and the picture still arrives complete.](docs/media/demo.gif)

<p align="center"><sub>Real packets, replayed slowly. The picture is drawn from the bytes that arrived. <a href="https://github.com/GalHillel/Network-Protocol-Simulator/raw/main/docs/media/demo.mp4">Download the full demo video</a> (44 seconds, 5 MB).</sub></p>

## The same bad link, two ways to use it

<picture>
  <source media="(prefers-color-scheme: light)" srcset="docs/media/methods-light.png">
  <img src="docs/media/methods-dark.png" alt="Stop-and-Wait and Selective Repeat on the same lossy link during the first 0.65 seconds. Stop-and-Wait has delivered 10 of 91 pieces. Selective Repeat with a window of 16 has delivered all 91.">
</picture>

Both sides are recordings of the same engine. Stop-and-Wait is simply a window of one packet. After a loss it stands still until a timer runs out. With a window of 16 the other packets keep moving, and their receipts show which one is missing.

## Try it

You need Python 3.10 or newer. Everything runs on your own computer, without administrator rights.

```bash
pip install https://github.com/GalHillel/Network-Protocol-Simulator/releases/download/v1.0.0/netlab_simulator-1.0.0-py3-none-any.whl
netlab
```

The lab opens in your browser. **Interview demo** plays five experiments in about a minute. `netlab demo` runs the same five in the terminal:

```console
experiment                    method                       result       s  kbit/s  lost  timeouts  resent  dup  RTT ms
----------------------------  ---------------------------  --------  ----  ------  ----  --------  ------  ---  ------
A calm link                   Stop-and-Wait                verified  1.63     531     0         0       0    0    17.4
Chosen losses                 Stop-and-Wait                verified  2.12     409     4         4       4    2    17.2
Random losses, one at a time  Stop-and-Wait                verified  6.55     132    23        23      23    5    35.0
Random losses, 16 at a time   Selective Repeat, window 16  verified  0.65   1,340    23         2      18    0    37.2
The link dies                 Stop-and-Wait                failed       -       -     7         5       4    0    17.3
```

<details>
<summary><b>More commands</b></summary>

```bash
netlab run --profile unstable --window 32 --packets   # one experiment, packet by packet
netlab run --profile lossy --seed 7 --save run.json   # keep it and open it in the lab later
netlab export run.json run.pcapng                     # read it with Wireshark
netlab serve ./folder                                 # share a folder over RUDP and HTTP
netlab get rudp://127.0.0.1:7878/report.pdf           # fetch from another terminal
netlab bench                                          # measure this computer
```

</details>

<details>
<summary><b>Get the source</b></summary>

With [Deep](https://github.com/GalHillel/Deep), the version control system this project is kept in:

```bash
pipx install https://github.com/GalHillel/Deep/releases/download/v0.10.0/deep_vcs-0.10.0-py3-none-any.whl
deep clone https://github.com/GalHillel/Network-Protocol-Simulator
```

`git clone` works too. Then, in the new folder:

```bash
python -m pip install -e ".[dev]"
python -m pytest
```

</details>

## How it works

<picture>
  <source media="(prefers-color-scheme: light)" srcset="docs/media/architecture-light.png">
  <img src="docs/media/architecture-dark.png" alt="The client and the server talk through a link that has its own sockets. All three write events to one trace. The metrics, the visual lab, the exports and the tests read only that trace.">
</picture>

The client and the server do not know that the link exists, so the protocol under test is the same code with and without faults. Every number and every line on the screen is computed from the trace.

**RUDP**, the transport, answers each thing that UDP leaves open:

| What can go wrong | What RUDP does |
| --- | --- |
| A packet is lost | Sends it again when a timer runs out, or as soon as three later packets are acknowledged |
| The receipt is lost | The receiver acknowledges the copy again, but writes it once |
| Packets arrive out of order | Keeps up to a window of them and reports the gap in a bitmap |
| The round trip is unknown or changes | Measures it and sets the timer from it ([RFC 6298](https://www.rfc-editor.org/rfc/rfc6298)), then doubles the wait after each timeout |
| A packet is damaged | CRC-32 on every packet |
| The file is incomplete or wrong | SHA-256 over the file. It gets its name only after the hash matched |
| Someone forges a sender address | No data leaves before that address has answered |
| The link is dead | Gives up after a fixed number of attempts, says why, and leaves no partial file |

The reliability logic has no sockets, threads or clock. It takes packets and the time, and returns the packets to send. The tests use this to push it through 240 random networks in virtual time, with up to 40% loss, and get the same result every time. [How RUDP works](docs/rudp.md) has the packet format and the reasons behind each decision.

## The lab

<picture>
  <source media="(prefers-color-scheme: light)" srcset="docs/media/lab-light.png">
  <img src="docs/media/lab-dark.png" alt="The lab during a Selective Repeat transfer: the link settings, packets between client and server over time, the picture so far, and charts of round trips and received data.">
</picture>

Change the link, run an experiment, then pause it, step through it and slow it down.

<table>
  <tr>
    <td width="50%"><img src="docs/media/recovery.png" alt="Packet 12 is lost. The server waits 100 ms for its receipt and sends it again."></td>
    <td width="50%"><img src="docs/media/packet.png" alt="Packet 12 in the packet view, with its sequence number marked in the bytes."></td>
  </tr>
  <tr>
    <td><b>A loss and its repair.</b> The bracket is the time in which nothing arrived.</td>
    <td><b>Any packet, byte by byte.</b> Point at a field to find it in the datagram.</td>
  </tr>
  <tr>
    <td><img src="docs/media/compare.png" alt="Three runs compared: speed as bars, and the file received over time."></td>
    <td><img src="docs/media/services.png" alt="A DNS question answered by the zone and then from the cache, and a client that receives an address over DHCP."></td>
  </tr>
  <tr>
    <td><b>Runs side by side</b>, with a note when a comparison would not be fair.</td>
    <td><b>DNS and DHCP</b>, with the cache and the leases running out.</td>
  </tr>
</table>

## The other protocols

| | What is implemented | Worth a look |
| --- | --- | --- |
| **HTTP/1.1 over TCP** | GET and HEAD, persistent connections, limits for slow and oversized requests | [Finding messages in a stream of bytes](src/netlab/http/message.py) |
| **DNS** | A caching forwarder and an authoritative zone: TTLs, negative answers, one upstream query for many equal questions | [The cache and the forwarder](src/netlab/dns/server.py) |
| **DHCP** | Discover, offer, request, acknowledge. Leases that expire, renew, release and decline | [Leases without a race](src/netlab/dhcp/pool.py) |

Each is a documented part of its standard: [HTTP, DNS and DHCP](docs/protocols.md).

## Wireshark

Any run can be exported as pcapng, and a small dissector teaches Wireshark the RUDP header. Packets that the link lost are in the file too, with a comment.

![Wireshark with an exported run. It shows the RUDP fields of a packet with the comment "Lost on the link".](docs/media/wireshark.png)

The UDP payloads are the real datagrams. The IP and UDP headers are added by the export, and the file says so. CI reads an export with tshark and compares it with the lab's own numbers. [More about Wireshark](docs/wireshark.md).

## Measurements

<picture>
  <source media="(prefers-color-scheme: light)" srcset="docs/media/performance-light.png">
  <img src="docs/media/performance-dark.png" alt="Left: on a clean link with a 20 ms round trip, RUDP reaches 0.44, 3.06 and 14.66 Mbit/s with windows of 1, 8 and 64, and HTTP over TCP 59.69. Right: when the Linux kernel drops packets, TCP leads up to 1% loss and RUDP with a window of 64 leads at 5% and 10%.">
</picture>

On a clean link TCP is faster, as it should be. On the right the Linux kernel drops packets of both, and from 5% loss RUDP is ahead. **That is not a point in its favour.** TCP reads a loss as a full network and slows down to protect it. RUDP has no congestion control and keeps sending. On a link that really is full, it would make things worse for everyone.

<details>
<summary><b>All links</b></summary>

Median speed of a 256 KiB file in Mbit/s, five runs, Windows 11, Python 3.13:

| Link | RUDP, window 1 | RUDP, window 8 | RUDP, window 64 | HTTP over TCP |
| :--- | ---: | ---: | ---: | ---: |
| No delay | 29.39 | 41.94 | 52.98 | 97.00 |
| RTT 20 ms | 0.44 | 3.06 | 14.66 | 59.69 |
| RTT 100 ms | 0.09 | 0.68 | 3.34 | 17.31 |
| RTT 20 ms, 2% loss | 0.36 | 2.58 | 11.03 | not comparable |
| RTT 20 ms, 10% loss | 0.17 | 1.26 | 8.84 | not comparable |
| RTT 20 ms, 4 Mbit/s | 0.39 | 2.74 | 2.94 | 3.75 |

The lab's link cannot lose a TCP segment, so those cells are empty instead of unfair.

</details>

[Performance](docs/performance.md) has the method, the ranges and the reasons.

## Tested

More than 560 tests run on Windows, Linux and macOS for [every change](https://github.com/GalHillel/Network-Protocol-Simulator/actions/workflows/ci.yml). They cover the protocol logic in virtual time, real transfers through each kind of fault, and thousands of damaged packets. A separate job uses the page in a real browser. dnspython, Python's `http.client` and tshark check the formats, because a test written beside the code can repeat its mistakes.

## Kept in Deep

The history of this project is kept with [Deep](https://github.com/GalHillel/Deep), a version control system I wrote. Version 1.0 was cloned, branched, committed, pushed and tagged with it. Deep writes the same objects as Git, so GitHub shows the same commit IDs that were computed on my computer.

## Limits

This is a lab for learning and testing, not a network stack for production.

- RUDP has no congestion control, encryption or authentication.
- Everything listens on loopback only.
- DNS knows one built-in zone and does not walk from the root servers. DHCP answers directly, not by broadcast, and never configures an interface.

## Documentation

[Architecture](docs/architecture.md) &nbsp; [RUDP](docs/rudp.md) &nbsp; [HTTP, DNS and DHCP](docs/protocols.md) &nbsp; [Performance](docs/performance.md) &nbsp; [Wireshark](docs/wireshark.md) &nbsp; [Changelog](CHANGELOG.md) &nbsp; [Release 1.0.0](https://github.com/GalHillel/Network-Protocol-Simulator/releases/tag/v1.0.0)

Built by [Gal Hillel](https://github.com/GalHillel). It began as a university project in computer networks and was rebuilt for version 1.0. [MIT License](LICENSE). The [Archivo](src/netlab/web/static/fonts/LICENSE-archivo.txt) typeface is under the SIL Open Font License.
