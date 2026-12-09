"""Tests for USB CDC packet framing and checksum validation."""

import struct

from software.src.serial_listener import HEADER, AudioPacket, PacketFramer, crc16_xor, parse_packet


def make_packet(sequence: int, samples: tuple[int, ...]) -> bytes:
    payload = struct.pack(f"<{len(samples)}H", *samples)
    header = HEADER.pack(0xAA55, sequence, len(payload))
    body = header + payload
    return body + struct.pack("<H", crc16_xor(body))


def test_parse_packet_returns_pcm_samples() -> None:
    packet = parse_packet(make_packet(7, (0, 2048, 4095)))
    assert packet == AudioPacket(sequence=7, samples=(0, 2048, 4095))


def test_parse_packet_rejects_bad_checksum() -> None:
    data = bytearray(make_packet(7, (12, 34)))
    data[-1] ^= 0x01
    assert parse_packet(bytes(data)) is None


def test_parse_packet_rejects_wrong_length() -> None:
    data = make_packet(1, (12, 34))[:-1]
    assert parse_packet(data) is None


def test_crc_matches_ccitt_false_check_value() -> None:
    assert crc16_xor(b"123456789") == 0x29B1


def test_framer_reassembles_packets_split_across_reads() -> None:
    stream = make_packet(1, (1, 2, 3)) + make_packet(2, (4, 5))
    framer = PacketFramer()
    out = []
    for i in range(0, len(stream), 3):
        out += framer.feed(stream[i : i + 3])
    assert [p.sequence for p in out] == [1, 2]
    assert out[1].samples == (4, 5)


def test_framer_resyncs_after_garbage_and_corruption() -> None:
    bad = bytearray(make_packet(2, (9, 9)))
    bad[7] ^= 0xFF
    stream = b"\x00\x55\x12" + make_packet(1, (7,)) + bytes(bad) + make_packet(3, (8,))
    framer = PacketFramer()
    out = framer.feed(stream)
    assert [p.sequence for p in out] == [1, 3]
    assert framer.stats.crc_errors >= 1
    assert framer.stats.frames_lost == 1


def test_framer_counts_sequence_gaps_across_wrap() -> None:
    framer = PacketFramer()
    framer.feed(make_packet(0xFFFE, (1,)) + make_packet(1, (1,)))
    assert framer.stats.frames_lost == 2
