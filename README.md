# Network Protocol Simulator

A Python networking lab for examining DNS, DHCP, HTTP over TCP, and reliable file transfer built on UDP. Each service runs independently behind a shared server lifecycle. The repository is a learning and testing environment, not a drop-in replacement for a production network stack.

## What to inspect

| Component | What it demonstrates |
| --- | --- |
| [Reliable UDP](rudp/) | Acknowledgments, sequence tracking, and retransmission with exponential backoff. |
| [DNS](dns_srv/) and [DHCP](dhcp/) | Name resolution and caching; address allocation and lease handling. |
| [HTTP over TCP](http_srv/) | A comparison point for file-transfer behavior. |
| [Shared server code](core/) and [tests](tests/) | Lifecycle, concurrency, and checks for protocol behavior. |

```mermaid
flowchart LR
  Demo[Dashboard or CLI demo] --> S[Shared server lifecycle]
  S --> DNS[DNS]
  S --> DHCP[DHCP]
  S --> TCP[HTTP over TCP]
  S --> UDP[Reliable UDP]
```

## Run locally

```bash
python -m pip install -r requirements.txt
python network_simulator.py
```

The GUI requires Tkinter. Use an isolated test environment for network experiments, especially DHCP. The headless demos are in [examples/](examples/); start with [the RUDP demo](examples/run_rudp_demo.py) or [the DNS demo](examples/run_dns_demo.py). If a test or demo relies on a configured port or upstream resolver, consult the relevant protocol notes first.

```bash
python -m pytest -v
```

The tests characterize behavior in specific scenarios. Retransmission helps tolerate packet loss; it does not guarantee delivery under all network conditions.

## Design notes

[Architecture](docs/architecture.md) · [Protocol specs](docs/protocols.md) · [RUDP design](docs/rudp-design.md) · [Traffic analysis](docs/wireshark-analysis.md)

Built by Gal Hillel as a systems and networking project. [MIT License](LICENSE).
