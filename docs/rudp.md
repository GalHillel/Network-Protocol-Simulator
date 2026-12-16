# RUDP

RUDP moves one file from a server to a client over UDP. UDP adds only ports and a checksum to IP: packets may be lost, repeated, delayed or reordered, and nobody is told. Everything else on this page is done by the code in [`src/netlab/rudp`](../src/netlab/rudp).

## Packet format

Each packet is one UDP datagram with a 16-byte header. Numbers are big-endian.

| Offset | Size | Field | Meaning |
| ---: | ---: | --- | --- |
| 0 | 2 | Magic | `RU` (0x5255) |
| 2 | 1 | Version | 2 |
| 3 | 1 | Type | See below |
| 4 | 4 | Session | Random number chosen by the client |
| 8 | 2 | Sequence number | Counts packets, not bytes |
| 10 | 2 | Payload length | Up to 1400 |
| 12 | 4 | CRC-32 | Of the header, with this field as zero, and the payload |

| Type | Direction | Sequence number | Payload |
| --- | --- | --- | --- |
| 1 OPEN | to server | 0 | Window (2), chunk size (2), file name in UTF-8 |
| 2 ACCEPT | to client | First sequence number | Window (2), chunk size (2), file size (8) |
| 3 DATA | to client | This chunk | File data |
| 4 ACK | to server | Next chunk the client needs | Bitmap: bit *i* means that chunk *next + 1 + i* has arrived |
| 5 FIN | to client | After the last chunk | File size (8), SHA-256 (32) |
| 6 FINACK | to server | Same as the FIN | 0 if the file is correct, 1 if not |
| 7 RESET | both | 0 | Reason (1), message in UTF-8 |

A packet that fails any check is ignored. It is never answered, so garbage cannot start a conversation.

With 1400 bytes of data a datagram has 1444 bytes, which fits the 1500 of Ethernet. IP therefore does not have to split it. A split datagram is lost whenever any of its parts is lost.

## A transfer

```mermaid
sequenceDiagram
  participant C as Client
  participant S as Server
  C->>S: OPEN window 1, "picture.bmp"
  S->>C: ACCEPT first 700, size 108054
  C->>S: ACK 700
  Note over S: The address is real, so data may start
  S->>C: DATA 700
  C->>S: ACK 701
  S--xC: DATA 701 is lost
  Note over S: No ACK. The timer ends.
  S->>C: DATA 701 again
  C->>S: ACK 702
  S->>C: FIN with the hash
  Note over C: The hash is correct. The file gets its name.
  C->>S: FINACK 0
  Note over C: Answers a repeated FIN for one more second
```

Both sides choose the smaller window and chunk size that the other one offers.

**The server sends no data before the ACK of its ACCEPT.** The source address of a UDP packet is easy to forge. Without this step, a 30-byte OPEN with a forged address would make the server send a whole file to a victim.

## Reliability

**One engine, two methods.** The window is how many chunks may be on their way. With a window of 1 the sender waits for each ACK: that is Stop-and-Wait ARQ. With a larger window the same code is Selective Repeat: every chunk has its own timer, and only the missing ones are sent again.

**Acknowledgement.** The sequence number of an ACK covers everything before it, so a later ACK replaces a lost one. The bitmap reports chunks after a gap.

**Timeout.** The retransmission timeout follows [RFC 6298](https://www.rfc-editor.org/rfc/rfc6298): a smoothed round trip plus four times its variation. It stays between 100 ms and 2 s. The RFC recommends at least 1 s. The lab uses less, so that experiments on loopback are not mostly waiting. A chunk that was sent twice gives no sample, because its ACK could belong to either copy (Karn's algorithm). Each timeout of a chunk doubles the next wait. After eight the sender gives up.

**Fast retransmit.** If three chunks that were sent later have been acknowledged, the chunk is considered lost and is sent at once. The order of *transmissions* counts, not the order of numbers, so a chunk that was lost twice can be repaired twice without a timeout. RFC 8985 (RACK) uses the same idea.

**Duplicates.** The receiver acknowledges a chunk that it already has, and does not write it again. It must answer: the sender repeats a chunk because the ACK was lost, and silence would make it repeat until it gives up.

**Wraparound.** The header has 16 bits for the sequence number, which is 79 MB of file. Both sides count without a limit and only the wire wraps. A received number means the nearest possible index, as in the serial number arithmetic of [RFC 1982](https://www.rfc-editor.org/rfc/rfc1982). This is correct as long as the window is at most half of the number space. The limit here is 256 of 32,768.

**Integrity.** CRC-32 catches damaged packets. SHA-256 covers the file from the first read to the last write. The client writes into a temporary file, and the real name appears only after the hash matched. SHA-256 here protects from errors, not from an attacker, who could change the file and the hash together.

**The end.** The client cannot know whether its last FINACK arrived, and no extra message would change that. It is the two generals problem. The client already has a verified file, so it only stays for one second to answer a repeated FIN. If all of those are lost too, the server reports a failure for a transfer that succeeded, and never the opposite.

## Limits on resources

| What | Limit |
| --- | --- |
| Sessions on one server | 64, then `RESET BUSY` |
| Chunks kept for each session | The window, at most 256 chunks on each side |
| Time without any valid packet | 15 s on the client |
| Attempts for one packet | 1 + 8 |
| File size | 1 GiB |
| File names | One plain name inside the shared folder. Links that lead outside are refused. |

## Why one event loop

The first version started a thread for each packet. The thread sent a response and *then* registered the event that the ACK would set. A fast ACK arrived in between, was dropped, and the sender waited for a timeout. Two threads could also pass the duplicate check together.

Now one thread owns the socket and all sessions. It reads packets, asks every session what is due, and sleeps until the next deadline. There is no shared state, so there is nothing to lock and these races cannot be written.

## Compared with version 1

| | Version 1 | Version 2 |
| --- | --- | --- |
| What crosses the protocol | A URL and one line of text | The file |
| Header | 2 bytes: sequence and flags | 16 bytes |
| Sequence number | 8 bits | 16 bits, with a random start |
| Sessions | None, only the address | Session number and address |
| Methods | Stop-and-Wait | Stop-and-Wait and Selective Repeat |
| Timeout | Fixed start of 1 or 2 s | Measured |
| End of a transfer | None | FIN, hash and FINACK |

The versions cannot talk to each other. The magic and version fields make them ignore each other instead of misreading.

## What is missing

Congestion control. The window is fixed, so RUDP does not slow down when the network is full, and it would take bandwidth from others. TCP and QUIC grow and shrink their window for this reason. Flow control is only the fixed window. There is no encryption or authentication. A client cannot continue a transfer that was interrupted.
