# Wireshark

There are two ways to look at the packets.

## Export a run

```bash
netlab run --profile lossy --window 16 --save run.json
netlab export run.json run.pcapng
wireshark -X lua_script:tools/rudp.lua run.pcapng
```

The lab has the same export on the Runs page. The file needs no capture rights, and it also shows packets that the link lost, with a comment that says why.

**What is real in it.** The UDP payloads are the exact datagrams that reached the link, at the time they reached it. An application never sees the IP and UDP headers, so the export writes new ones, with 10.0.0.1 as the client and 10.0.0.2 as the server. The file says this in its own comment. It is a record of the lab, not a capture of a network.

[`tools/rudp.lua`](../tools/rudp.lua) teaches Wireshark the RUDP header. Its filters begin with `nlrudp`, because Wireshark already knows another protocol called RUDP:

| Filter | Shows |
| --- | --- |
| `nlrudp.type == 3` | File data |
| `nlrudp.type == 4` | Acknowledgements |
| `nlrudp.seq == 700` | One chunk and its copies |
| `frame.comment` | What the link lost, repeated or held back |

[`tools/check_wireshark.sh`](../tools/check_wireshark.sh) reads an export with tshark and compares the packets, losses, checksums and hash with the lab's own numbers. CI runs it.

## Capture live

This shows real headers, and each packet twice: before and after the link.

1. On Windows, install Wireshark with Npcap and choose *Adapter for loopback traffic capture*. On Linux and macOS choose `lo` or `lo0`.
2. Start `netlab serve FOLDER` in one terminal. It uses UDP port 7878 and TCP port 8080.
3. Capture with the filter `udp port 7878 or tcp port 8080`.
4. Run `netlab get rudp://127.0.0.1:7878/NAME` in another terminal.

The ports of the experiments in the lab are chosen by the system. The Services page shows the ports of the DNS and DHCP servers. Wireshark reads them after *Decode As*, because they are not on the standard ports.
