# Architecture

```mermaid
flowchart TB
  subgraph interfaces
    CLI[cli.py]
    WEB[web: page and local API]
  end
  subgraph lab
    EXP[experiment.py]
    SVC[services.py]
    MET[metrics.py]
  end
  subgraph protocols
    RUDP[rudp]
    HTTP[http]
    DNS[dns]
    DHCP[dhcp]
  end
  LINK[link.py and impairment.py]
  subgraph base
    SERVICE[service.py]
    NET[net.py]
    FILES[files.py]
    TRACE[trace.py]
  end
  CLI --> EXP
  WEB --> EXP
  WEB --> SVC
  EXP --> RUDP & HTTP & LINK
  SVC --> DNS & DHCP & LINK
  MET --> TRACE
  RUDP & HTTP & DNS & DHCP & LINK --> SERVICE & NET & TRACE
  RUDP & HTTP --> FILES
```

Dependencies point down. A protocol knows nothing about the lab, and the lab knows nothing about the page.

| Module | Responsibility |
| --- | --- |
| [`rudp/packet.py`](../src/netlab/rudp/packet.py) | The wire format and the arithmetic of sequence numbers |
| [`rudp/engine.py`](../src/netlab/rudp/engine.py) | Sender and receiver as state machines, without I/O |
| [`rudp/server.py`](../src/netlab/rudp/server.py), [`client.py`](../src/netlab/rudp/client.py) | Sockets, files and sessions around the engine |
| [`impairment.py`](../src/netlab/impairment.py) | Decides the fate of a packet, without I/O |
| [`link.py`](../src/netlab/link.py) | Applies the decision to real traffic |
| [`service.py`](../src/netlab/service.py) | Start, stop and the event loop of every server |
| [`net.py`](../src/netlab/net.py) | Sockets on three operating systems |
| [`files.py`](../src/netlab/files.py) | The only code that turns a name from the network into a path |
| [`trace.py`](../src/netlab/trace.py) | The ordered list of events |
| [`lab/`](../src/netlab/lab) | Experiments, metrics, scenarios, benchmark and services for the page |
| [`web/`](../src/netlab/web) | The local API and the page |

## From a packet to the screen

1. The sender's state machine emits `send_data` and returns a packet. The server writes it to its socket.
2. The link receives the datagram, asks `Impairment.judge` what to do, and emits `packet` or `drop` with the raw bytes. It puts each copy in a heap that is ordered by delivery time.
3. When the time comes, the link sends the copy and emits `deliver`.
4. The client checks the packet and passes it to the receiver, which emits `deliver`, `held` or `duplicate` and returns an ACK.
5. `metrics.py` counts these events. The page receives the same events and draws them.

The page moves one clock over the recording. It can be slower than the run, and the label above the wire says whether the run is live, still running or a replay. A lost packet has no arrival time, so its line ends at a place inside the link that has no meaning. Everything else is at its measured time.

## Threads

| Where | Threads | Why |
| --- | --- | --- |
| RUDP, DNS, DHCP, UDP link | One event loop for each service | The work for each packet is tiny, and one owner of the state needs no locks |
| HTTP server | One for each connection, up to 32 | Blocking code is the simplest way to follow a stream, and connections are few |
| TCP link | One for each connection and four more for its two directions | Reading must go on while a delayed chunk waits |
| Lab | One run at a time | Runs that compete for the processor would disturb each other's measurements |

Python's global interpreter lock lets one thread run Python code at a time. These services wait for the network almost all the time, so it costs little. It does limit the highest speed: the client, the link and the server of an experiment share one processor core.

`Service.start` returns after the sockets are bound. A port that is in use is an exception in the caller, and a test never has to sleep until a server is ready. `Service.stop` wakes the loop through a socket pair, waits for it, and closes everything. A test fixture checks after every test that no thread is left.

## Three operating systems

| Problem | Answer in the code |
| --- | --- |
| On Windows `SO_REUSEADDR` lets another program take the port | `SO_EXCLUSIVEADDRUSE` there, `SO_REUSEADDR` elsewhere |
| On Windows `select` wakes on a 15.6 ms tick, longer than some delays of the link | Sleep in steps of 0.5 ms near a deadline |
| On Windows a UDP socket reports that an earlier packet met a closed port | Ignored, because UDP has no connection to lose |
| On Windows a `recv` with a timeout does not wake when another thread shuts the socket down | TCP waits are cut in slices of 50 ms |
| Socket buffers are small by default and a window is sent in a burst | A request for 4 MiB, and the system's limit if it refuses |

## Security

The lab is for one person on one computer, so the boundary is the loopback interface. `net.loopback` refuses every other address, also in code that uses the library.

| Input | Protection |
| --- | --- |
| File names from RUDP, HTTP and the page | `files.py`: one plain name, no separators, drives, streams or device names, and no link that leads outside |
| Packets | Length, type and checksum before use. Limits for sessions, windows, names and records. Tested with thousands of damaged messages. |
| HTTP requests | Limits for the size and time of the headers and for connections. Two `Content-Length` or `Host` headers are refused. |
| DNS answers | Random port and id, and the question must match |
| Other websites in the same browser | `Host` and `Origin` are checked, so neither DNS rebinding nor a forged form can use the API. The content policy allows only the lab's own files. |
| Saved runs | Parsed as data. Their numbers are computed again from the events. |

The first version fetched any URL that a client named and wrote to any path. Both are gone.
