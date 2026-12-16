# Changelog

## 1.0.0 (2026-12-16)

The first release. The protocols were rebuilt, so the modules and commands from before it no longer exist.

### RUDP

- Files now cross the protocol. Before, the server downloaded a URL to its own disk and the client received one line of text.
- New packet format with sessions, 16-bit sequence numbers, lengths and CRC-32. See [docs/rudp.md](docs/rudp.md).
- Selective Repeat with windows up to 256, next to Stop-and-Wait.
- Timeouts from measured round trips, fast retransmit, and a FIN with the SHA-256 of the file.
- Fixed: an ACK that arrived before the server waited for it was lost.
- Fixed: a response that arrived before the ACK was thrown away by the client.
- Fixed: two threads could handle the same duplicate.

### Network faults

- The fault simulator is now a link that every packet crosses. Before, no protocol used it, and its reordering did nothing.
- New: separate loss of data and ACKs, bursts, bandwidth with a queue, outages, chosen losses, and seeds that repeat a run.

### HTTP, DNS and DHCP

- HTTP is now HTTP. Before, it was text with a comma over TCP.
- DNS: answers have the right id and type, TTLs are honoured, "no such name" and "no such record" are different, and nobody can write to the cache from the network.
- DHCP: the magic cookie is where RFC 2131 puts it, leases expire, and an address can be renewed, released or declined.

### Security

- All services listen on loopback only. Before, they listened on every interface.
- Removed fetching of URLs that a client names.
- A file name can no longer lead outside the shared folder.

### The lab

- A visual lab in the browser replaces the Tkinter window.
- `netlab` command with a demo, single experiments, a benchmark, file sharing and exports for Wireshark.
- No dependencies.

### Removed

- The old course report and screen recordings, which described earlier code and had personal details.
