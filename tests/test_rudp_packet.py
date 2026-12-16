import random

import pytest

from netlab.rudp.packet import (
    HEADER_SIZE,
    MAX_CHUNK,
    SEQ_MODULO,
    Accept,
    Fin,
    Open,
    Packet,
    PacketError,
    Type,
    decode_bitmap,
    encode_bitmap,
    unwrap,
    wrap,
)


def test_wire_format_is_exactly_as_documented():
    wire = Packet(Type.DATA, 0x01020304, 0xABCD, b"hi").encode()
    assert wire[:12] == bytes.fromhex("5255 02 03 01020304 abcd 0002")
    assert len(wire) == HEADER_SIZE + 2 == 18
    assert wire[16:] == b"hi"


@pytest.mark.parametrize("kind", Type)
@pytest.mark.parametrize("payload", [b"", b"\x00", bytes(range(256)), b"x" * MAX_CHUNK])
def test_round_trip(kind, payload):
    packet = Packet(kind, 2**32 - 1, SEQ_MODULO - 1, payload)
    assert Packet.decode(packet.encode()) == packet


def test_any_single_flipped_bit_is_detected():
    wire = Packet(Type.DATA, 7, 9, b"payload").encode()
    for bit in range(len(wire) * 8):
        damaged = bytearray(wire)
        damaged[bit // 8] ^= 1 << bit % 8
        with pytest.raises(PacketError):
            Packet.decode(bytes(damaged))


def test_truncated_extended_and_random_input_is_rejected():
    wire = Packet(Type.DATA, 7, 9, b"payload").encode()
    rng = random.Random(1)
    samples = [wire[:n] for n in range(len(wire))] + [wire + b"!"]
    samples += [rng.randbytes(rng.randrange(80)) for _ in range(500)]
    samples += [b"RU\x02" + rng.randbytes(rng.randrange(80)) for _ in range(500)]
    for sample in samples:
        with pytest.raises(PacketError):
            Packet.decode(sample)


def test_oversized_payload_is_rejected():
    with pytest.raises(PacketError, match="limit"):
        Packet.decode(Packet(Type.DATA, 1, 1, b"x" * (MAX_CHUNK + 1)).encode())


@pytest.mark.parametrize("near", [0, 1, 40_000, SEQ_MODULO - 1, SEQ_MODULO, 10 * SEQ_MODULO + 3])
@pytest.mark.parametrize("distance", [-300, -1, 0, 1, 300, 32_767])
def test_unwrap_finds_the_nearest_index(near, distance):
    if near + distance >= 0:
        assert unwrap(wrap(near + distance), near) == near + distance


def test_control_payloads_round_trip():
    request = Open(32, 1200, "דוח סופי.pdf")
    assert Open.decode(request.encode()) == request
    assert Accept.decode(Accept(1, 2, 2**40).encode()) == Accept(1, 2, 2**40)
    fin = Fin(99, bytes(range(32)))
    assert Fin.decode(fin.encode()) == fin
    for kind in (Open, Accept, Fin):
        with pytest.raises(PacketError):
            kind.decode(b"\x00")


@pytest.mark.parametrize("window,chunk", [(0, 100), (257, 100), (1, 0), (1, MAX_CHUNK + 1)])
def test_open_with_impossible_settings_is_rejected(window, chunk):
    with pytest.raises(PacketError):
        Open.decode(Open(window, chunk, "a").encode())


def test_bitmap_round_trip():
    rng = random.Random(2)
    for _ in range(200):
        held = set(rng.sample(range(101, 101 + 255), rng.randrange(60)))
        assert decode_bitmap(100, encode_bitmap(100, held)) == held
    with pytest.raises(PacketError):
        decode_bitmap(0, b"\xff" * 33)
