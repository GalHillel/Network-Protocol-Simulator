# HTTP, DNS and DHCP

Each of these is a documented part of its standard, not all of it.

## HTTP/1.1 over TCP

[RFC 9110](https://www.rfc-editor.org/rfc/rfc9110) and [RFC 9112](https://www.rfc-editor.org/rfc/rfc9112): GET and HEAD for files, persistent connections, and several requests in one segment.

TCP is a stream of bytes and has no messages. One `recv` can return half a request or two of them. [`message.py`](../src/netlab/http/message.py) collects bytes until the empty line that ends the headers, and then reads exactly `Content-Length` bytes. `send` may accept fewer bytes than it was given, so it is called in a loop.

The server adds a `Repr-Digest` header ([RFC 9530](https://www.rfc-editor.org/rfc/rfc9530)) with the SHA-256 of the file, and the client checks it.

Not supported: request bodies, chunked transfer, ranges, compression and TLS.

## DNS

[RFC 1035](https://www.rfc-editor.org/rfc/rfc1035) over UDP, with A, AAAA, CNAME, NS, TXT and SOA records.

```mermaid
sequenceDiagram
  participant C as Client
  participant F as Forwarder
  participant Z as Zone server
  C->>F: A of www.lab.test?
  Note over F: Not in the cache
  F->>Z: A of www.lab.test? (new id and port)
  Z->>F: 10.77.0.20, TTL 60
  Note over F: Keep for 60 s
  F->>C: 10.77.0.20, TTL 60
  C->>F: A of www.lab.test?
  F->>C: 10.77.0.20, TTL 48
```

There are three kinds of DNS server, and the names matter. An *authoritative* server knows the answers for its zone. A *recursive resolver* finds an answer by asking from the root servers down. A *forwarder* passes the question to another server and remembers the answer. The lab has an authoritative server for `lab.test` and a forwarder in front of it.

- The cache key is the name in lower case and the type. Records leave it when their TTL ends, and the TTL in an answer is reduced by the time it was kept.
- "No such name" (NXDOMAIN) and "this name has no such record" (NOERROR and no answers) are different, and both are cached for the time in the SOA record ([RFC 2308](https://www.rfc-editor.org/rfc/rfc2308)).
- When several clients ask the same question at once, one query goes upstream.
- An answer is accepted only from the right address and port, with the right id and question.
- If the zone server is silent, the client receives SERVFAIL after three attempts. Cached answers continue to work.
- An answer over 512 bytes is replaced by an empty one with the TC flag. A full server would then be asked over TCP, which is not implemented.

## DHCP

[RFC 2131](https://www.rfc-editor.org/rfc/rfc2131) with the options that a client needs from [RFC 2132](https://www.rfc-editor.org/rfc/rfc2132).

```mermaid
stateDiagram-v2
  [*] --> Free
  Free --> Offered: DISCOVER, OFFER
  Offered --> Free: 10 s without REQUEST, or another server chosen
  Offered --> Bound: REQUEST, ACK
  Bound --> Bound: REQUEST (renew), ACK
  Bound --> Free: RELEASE, or the lease ends
  Bound --> Declined: DECLINE
  Declined --> Free: after one lease time
```

- DISCOVER reserves an address for ten seconds. Without this, two clients could be offered the same one.
- A client that returns gets the address it had before, if that is still free.
- One lock covers each whole decision of the pool. Expired leases are collected when the pool is used, so there is no timer thread.
- REQUEST has three meanings: choosing an offer (it names the server), returning after a restart (it names an address) and renewing (the address is in `ciaddr`). A REQUEST for an address that belongs to someone else is answered with NAK.
- When the pool is empty the server does not answer DISCOVER, as the RFC asks, because another server may have an address.

A real client has no address yet, so it uses broadcast, ports 67 and 68 and administrator rights. In the lab both sides have a loopback address, so messages are sent directly on ordinary ports. No network interface is ever configured. Relay agents are not supported.
