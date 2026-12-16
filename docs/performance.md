# Performance

Run `netlab bench` to measure your computer. It sends 256 KiB of random data with four methods over six links and prints the median of five runs. [`benchmark.json`](benchmark.json) has the ranges, times and retransmissions behind this table.

Windows 11, Python 3.13.1, 16 December 2026, Mbit/s:

| Link | RUDP, window 1 | RUDP, window 8 | RUDP, window 64 | HTTP over TCP |
| :--- | ---: | ---: | ---: | ---: |
| No delay | 29.39 | 41.94 | 52.98 | 97.00 |
| RTT 20 ms | 0.44 | 3.06 | 14.66 | 59.69 |
| RTT 100 ms | 0.09 | 0.68 | 3.34 | 17.31 |
| RTT 20 ms, 2% loss | 0.36 | 2.58 | 11.03 | not comparable |
| RTT 20 ms, 10% loss | 0.17 | 1.26 | 8.84 | not comparable |
| RTT 20 ms, 4 Mbit/s | 0.39 | 2.74 | 2.94 | 3.75 |

## What the numbers say

**The window decides.** A sender with window *W* and chunks of *C* bytes sends at most *W × C* bytes in each round trip. With 1200-byte chunks and a round trip of 20 ms that is 0.48 Mbit/s for a window of 1, and 0.44 was measured. For a window of 8 the limit is 3.84 and 3.06 was measured. The lab shows this limit as a dashed line and calls it theory.

**The window needed is bandwidth × delay.** To fill 100 Mbit/s with a round trip of 100 ms, 1.25 MB must be on their way: 1042 chunks, four times the largest window here.

**Loss hurts Stop-and-Wait more.** With a window of 1, a lost packet costs a whole timeout, at least 100 ms, in which nothing moves. With a window, later packets continue and their ACKs reveal the gap, so it is repaired after about one round trip.

**A small queue limits a large window.** On the 4 Mbit/s link a window of 64 is hardly better than 8. It sends 77 KB at once into a queue of 64 KB, and the rest is lost. Congestion control exists to find the right window, and RUDP has none.

**Without delay, Python is the limit.** Each packet passes through three Python threads that share one core.

## How fair is the comparison with TCP?

Not completely, and in TCP's favour:

- The link relays the TCP stream between two connections. Each has a round trip close to zero, so TCP's slow start and congestion control do not feel the added delay.
- The link works on the stream, so it cannot lose a segment. Where the table has loss, there is no TCP number.
- The TCP code is in the kernel. RUDP is in Python.

Both are measured from the first action on the network to the verified file on the disk.

## The same loss for both

[`tools/netem_benchmark.py`](../tools/netem_benchmark.py) removes the first two problems. It creates a private network namespace on Linux, and the kernel's `netem` delays and drops packets of both protocols. It needs root, so a [workflow](../.github/workflows/netem.yml) runs it on GitHub's computers.

Median of five runs with 512 KiB and a round trip of 20 ms, Linux 7.0, TCP CUBIC, Mbit/s, with the lowest and highest run:

| Loss, both directions | RUDP, window 1 | RUDP, window 64 | HTTP over TCP |
| :--- | ---: | ---: | ---: |
| None | 0.47 (0.47 to 0.47) | 21.94 (21.76 to 22.17) | 29.62 (20.77 to 29.71) |
| 1% | 0.43 (0.37 to 0.44) | 18.00 (15.38 to 19.89) | 29.64 (7.44 to 29.68) |
| 5% | 0.29 (0.24 to 0.31) | 12.49 (5.16 to 15.41) | 4.40 (1.60 to 26.00) |
| 10% | 0.18 (0.14 to 0.19) | 9.61 (5.01 to 12.58) | 2.30 (1.39 to 3.04) |

TCP wins on a good link. From 5% loss, RUDP with a window of 64 is faster, and **this is not a point in its favour**. CUBIC reads a loss as a sign that the network is full and slows down. RUDP sends the missing packet again and keeps its full window. Here the losses are random, so slowing down does not help. On a link that really is full, RUDP's behaviour would fill it further and push everyone else aside. The wide ranges also show how much one unlucky loss changes a short transfer.

## Memory

The sender keeps the chunks that are not acknowledged and the receiver those that arrived early, each at most one window: 77 KB for a window of 64. The size of the file does not matter. The trace of an experiment is different: it keeps every packet for the replay. `netlab serve` and `netlab get` record no trace.

## Repeatability

The link draws its decisions from the seed and the identity of the packet: direction, type, index and copy. The same seed loses the same packets, however the threads run. A busy computer can let a timer end early, which creates an extra copy with a fate of its own. Bursts, outages and full queues depend on order and time and repeat only approximately. With a window, the numbers on ACKs depend on timing, so the count of lost ACKs can differ by one or two.
