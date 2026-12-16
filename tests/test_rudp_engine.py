"""The reliability engine in virtual time: no sockets, no sleeping, no flakiness."""

import heapq
import itertools
import random

import pytest

from netlab.rudp.engine import Config, Receiver, RttEstimator, Sender, State
from netlab.rudp.packet import SEQ_MODULO, Packet, Reason, Type, wrap


class Network:
    """Carries packets between one sender and one receiver with a virtual clock."""

    def __init__(self, data, config, *, first=0, fate=None, delay=0.05, announced=None):
        self.now = 0.0
        self.delivered = bytearray()
        self.fate = fate or (lambda packet, n: [delay])  # delays of the copies to deliver
        self.sent = []
        self._events = []
        self._order = itertools.count()
        chunks = memoryview(data)
        position = 0

        def read(size):
            nonlocal position
            piece = bytes(chunks[position : position + size])
            position += size
            return piece

        self.sender = Sender(1, first, read, config)
        size = len(data) if announced is None else announced
        self.receiver = Receiver(1, first, size, self.delivered.extend, config.window)

    def _send(self, packet):
        # Through the wire format, so that nothing but 16-bit numbers can get across.
        packet = Packet.decode(packet.encode())
        self.sent.append(packet)
        for delay in self.fate(packet, len(self.sent) - 1):
            heapq.heappush(self._events, (self.now + delay, next(self._order), packet))

    def run(self, limit=3600.0):
        ended = (State.DONE, State.FAILED)
        while self.sender.state not in ended and self.now < limit:
            for packet in self.sender.poll(self.now):
                self._send(packet)
            times = [t for t in (self.sender.next_deadline(),) if t is not None]
            if self._events:
                times.append(self._events[0][0])
            if not times or self.sender.state in ended:
                break
            self.now = max(self.now, min(times))
            while self._events and self._events[0][0] <= self.now:
                packet = heapq.heappop(self._events)[2]
                if packet.type in (Type.DATA, Type.FIN):
                    for reply in self.receiver.on_packet(packet):
                        self._send(reply)
                else:
                    self.sender.on_packet(packet, self.now)
        return self


def count(network, kind):
    return sum(packet.type is kind for packet in network.sent)


@pytest.mark.parametrize("size", [0, 1, 99, 100, 101, 5_000])
@pytest.mark.parametrize("window", [1, 2, 64])
def test_clean_transfer_sends_every_chunk_once(size, window):
    data = random.Random(size).randbytes(size)
    network = Network(data, Config(window=window, chunk=100)).run()
    assert network.sender.state is network.receiver.state is State.DONE
    assert bytes(network.delivered) == data
    assert count(network, Type.DATA) == count(network, Type.ACK) == -(-size // 100)
    assert network.sender.stats.retransmissions == 0


def test_stop_and_wait_takes_one_round_trip_per_chunk_and_a_window_divides_it():
    data = bytes(6_400)
    slow = Network(data, Config(window=1, chunk=100)).run()
    fast = Network(data, Config(window=16, chunk=100)).run()
    assert slow.now == pytest.approx((64 + 1) * 0.1)  # 64 chunks and the FIN
    assert fast.now == pytest.approx((64 / 16 + 1) * 0.1)


def test_lost_data_is_sent_again_after_the_timeout():
    config = Config(window=1, chunk=100, initial_rto=0.5)
    network = Network(b"x" * 100, config, fate=lambda p, n: [] if n == 0 else [0.05]).run()
    assert network.sender.state is State.DONE
    assert network.sender.stats.timeouts == 1
    assert network.receiver.stats.duplicates == 0


def test_lost_ack_makes_a_duplicate_that_is_acknowledged_but_not_written_twice():
    network = Network(b"x" * 100, Config(chunk=100), fate=lambda p, n: [] if n == 1 else [0.05])
    network.run()
    assert network.sender.state is State.DONE
    assert bytes(network.delivered) == b"x" * 100
    assert network.receiver.stats.duplicates == 1


def test_lost_final_ack_is_recovered():
    lost = []

    def lose_first_finack(packet, n):
        if packet.type is Type.FINACK and not lost:
            lost.append(n)
            return []
        return [0.05]

    network = Network(b"data", Config(), fate=lose_first_finack).run()
    assert network.sender.state is State.DONE
    assert count(network, Type.FIN) == count(network, Type.FINACK) == 2


def test_fast_retransmit_repairs_a_gap_before_its_timer():
    config = Config(window=16, chunk=10, initial_rto=2.0, max_rto=2.0)
    network = Network(bytes(160), config, fate=lambda p, n: [] if n == 2 else [0.05]).run()
    assert network.sender.state is State.DONE
    assert network.sender.stats.fast_retransmissions == 1
    assert network.sender.stats.timeouts == 0
    assert network.now < 1.0


def test_dead_network_fails_after_the_allowed_retries_with_doubling_waits():
    config = Config(initial_rto=0.1, min_rto=0.1, max_rto=0.4, max_retries=4)
    network = Network(b"x", config, fate=lambda p, n: []).run()
    assert network.sender.state is State.FAILED
    assert network.sender.error.reason is Reason.GAVE_UP
    assert len(network.sent) == 5
    assert network.now == pytest.approx(0.1 + 0.2 + 0.4 + 0.4 + 0.4)
    assert network.receiver.state is State.ACTIVE  # never claims success


@pytest.mark.parametrize("window", [1, 8, 256])
def test_sequence_numbers_wrap(window):
    data = random.Random(3).randbytes(SEQ_MODULO + 500)
    network = Network(data, Config(window=window, chunk=1), first=SEQ_MODULO - 3).run(1e9)
    assert bytes(network.delivered) == data
    assert network.sender.state is State.DONE


@pytest.mark.parametrize("window", [1, 4, 32, 256])
@pytest.mark.parametrize("seed", range(60))
def test_any_network_that_delivers_sometimes_delivers_the_exact_bytes(window, seed):
    """Loss, duplication and wild reordering together, in both directions."""
    rng = random.Random(f"{window}/{seed}")
    loss, twice, spread = rng.uniform(0, 0.4), rng.uniform(0, 0.3), rng.uniform(0, 0.5)

    def fate(packet, n):
        copies = 0 if rng.random() < loss else 2 if rng.random() < twice else 1
        return [rng.uniform(0.001, 0.001 + spread) for _ in range(copies)]

    data = rng.randbytes(rng.randrange(1, 6_000))
    config = Config(window=window, chunk=rng.randrange(1, 90), max_retries=40)
    network = Network(data, config, first=rng.randrange(SEQ_MODULO), fate=fate).run()
    assert network.sender.state is State.DONE, network.sender.error
    assert network.receiver.state is State.DONE
    assert bytes(network.delivered) == data
    assert not network.receiver._held


def test_late_copy_from_the_previous_lap_of_numbers_is_not_taken_for_new_data():
    written = bytearray()
    receiver = Receiver(1, 0, 10**9, written.extend, 256)
    for index in range(SEQ_MODULO + 10):
        receiver.on_packet(Packet(Type.DATA, 1, wrap(index), b"n"))
    before = len(written)
    receiver.on_packet(Packet(Type.DATA, 1, wrap(SEQ_MODULO - 20), b"OLD"))
    assert len(written) == before
    assert receiver.stats.duplicates == 1


def test_receiver_ignores_data_beyond_its_window_so_memory_is_bounded():
    receiver = Receiver(1, 0, 10**6, bytearray().extend, 4)
    for index in range(1, 100):
        receiver.on_packet(Packet(Type.DATA, 1, index, b"x"))
    assert len(receiver._held) == 3
    assert receiver.stats.outside_window == 96


def test_more_data_than_announced_is_an_error():
    network = Network(b"x" * 500, Config(chunk=100), announced=250).run()
    assert network.receiver.state is State.FAILED
    assert network.receiver.error.reason is Reason.PROTOCOL
    assert network.sender.state is State.FAILED
    assert len(network.delivered) <= 250


def test_wrong_hash_is_reported_to_both_sides():
    network = Network(b"x" * 100, Config(chunk=100))
    network.receiver._hash.update(b"a bit that flipped on the way to the disk")
    network.run()
    assert network.receiver.state is network.sender.state is State.FAILED
    assert "hash" in str(network.sender.error)


def test_acks_for_packets_never_sent_are_ignored():
    sender = Sender(1, 0, lambda n: b"x", Config(window=1))
    sender.poll(0.0)
    for seq in (2, 500, 40_000):
        sender.on_packet(Packet(Type.ACK, 1, seq), 0.01)
    assert sender.poll(0.02) == []
    sender.on_packet(Packet(Type.ACK, 1, 1), 0.03)
    assert [p.seq for p in sender.poll(0.04)] == [1]


def test_old_ack_does_not_move_the_window_back():
    sender = Sender(1, 0, lambda n: b"x", Config(window=1))
    for seq in range(3):
        sender.poll(0.0)
        sender.on_packet(Packet(Type.ACK, 1, seq + 1), 0.01)
    sender.on_packet(Packet(Type.ACK, 1, 1), 0.02)
    assert [p.seq for p in sender.poll(0.02)] == [3]


def test_rtt_estimate_follows_rfc_6298_and_stays_in_its_limits():
    rtt = RttEstimator(Config(min_rto=0.1, max_rto=2.0))
    rtt.sample(0.2)
    assert (rtt.srtt, rtt.rttvar, rtt.rto) == (0.2, 0.1, pytest.approx(0.6))
    rtt.sample(0.4)
    assert rtt.srtt == pytest.approx(0.225)
    assert rtt.rttvar == pytest.approx(0.125)
    for _ in range(200):
        rtt.sample(0.001)
    assert rtt.rto == 0.1
    rtt.sample(30)
    assert rtt.rto == 2.0


def test_karn_a_packet_sent_twice_gives_no_rtt_sample():
    network = Network(b"x", Config(chunk=1), fate=lambda p, n: [] if n == 0 else [0.05]).run()
    assert network.sender.stats.rtt == []


@pytest.mark.parametrize(
    "bad", [{"window": 0}, {"window": 257}, {"chunk": 0}, {"chunk": 1401}, {"min_rto": 1.0}]
)
def test_impossible_settings_are_refused(bad):
    with pytest.raises(ValueError):
        Config(**bad)
