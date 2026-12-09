"""Threaded USB CDC packet input and packet checksum validation.

Wire format (must match firmware/include/packet_protocol.h), little-endian:

    offset  size  field
    0       2     magic           0xAA55 -> bytes 0x55, 0xAA
    2       2     sequence        increments per captured frame, wraps at 0xFFFF
    4       2     payload_length  payload size in BYTES (2 * sample count)
    6       N     pcm_samples     unsigned 12-bit ADC codes stored as uint16
    6+N     2     crc16           CRC-16/CCITT-FALSE over bytes [0, 6+N)
"""

from __future__ import annotations

import queue
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import serial

PACKET_MAGIC = 0xAA55
MAGIC_BYTES = struct.pack("<H", PACKET_MAGIC)
HEADER = struct.Struct("<HHH")
CRC = struct.Struct("<H")
MAX_PAYLOAD_BYTES = 320 * 2
MAX_PACKET_BYTES = HEADER.size + MAX_PAYLOAD_BYTES + CRC.size

PICO_USB_VID = 0x2E8A  # Raspberry Pi (Pico / RP2040 / RP2350)


@dataclass(frozen=True)
class AudioPacket:
    """One validated frame of little-endian unsigned PCM samples."""

    sequence: int
    samples: tuple[int, ...]


def _build_crc_table() -> tuple[int, ...]:
    table = []
    for byte in range(256):
        crc = byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
        table.append(crc)
    return tuple(table)


_CRC_TABLE = _build_crc_table()


def crc16_xor(data: bytes) -> int:
    """Compute CRC-16/CCITT-FALSE for packet header and payload bytes."""
    crc = 0xFFFF
    table = _CRC_TABLE
    for value in data:
        crc = ((crc << 8) & 0xFFFF) ^ table[(crc >> 8) ^ value]
    return crc


def parse_packet(data: bytes) -> AudioPacket | None:
    """Parse one complete packet, returning ``None`` for malformed frames."""
    if len(data) < HEADER.size + CRC.size:
        return None

    magic, sequence, payload_length = HEADER.unpack_from(data)
    if magic != PACKET_MAGIC or payload_length > MAX_PAYLOAD_BYTES:
        return None
    expected_length = HEADER.size + payload_length + CRC.size
    if payload_length % 2 or len(data) != expected_length:
        return None

    expected_crc = CRC.unpack_from(data, len(data) - CRC.size)[0]
    if crc16_xor(data[:-CRC.size]) != expected_crc:
        return None

    samples = struct.unpack(f"<{payload_length // 2}H", data[HEADER.size:-CRC.size])
    return AudioPacket(sequence=sequence, samples=samples)


@dataclass
class FramerStats:
    """Running counters describing link health."""

    packets: int = 0
    crc_errors: int = 0
    bytes_discarded: int = 0
    frames_lost: int = 0


@dataclass
class PacketFramer:
    """Incremental byte-stream framer that resynchronizes on the packet magic.

    Feed it arbitrary chunks of serial data; it returns every packet whose
    header and CRC validate. Corrupt or partial data is skipped one byte at a
    time until the next magic word lines up with a valid packet.
    """

    stats: FramerStats = field(default_factory=FramerStats)
    _buffer: bytearray = field(default_factory=bytearray)
    _next_sequence: int | None = None

    def feed(self, data: bytes) -> list[AudioPacket]:
        """Append bytes and return all complete, validated packets."""
        self._buffer.extend(data)
        packets: list[AudioPacket] = []
        buf = self._buffer

        while True:
            start = buf.find(MAGIC_BYTES)
            if start < 0:
                # Keep a trailing 0x55 in case it is the first magic byte.
                keep = 1 if buf.endswith(MAGIC_BYTES[:1]) else 0
                self.stats.bytes_discarded += len(buf) - keep
                del buf[: len(buf) - keep]
                break
            if start:
                self.stats.bytes_discarded += start
                del buf[:start]

            if len(buf) < HEADER.size:
                break
            _, _, payload_length = HEADER.unpack_from(buf)
            if payload_length > MAX_PAYLOAD_BYTES or payload_length % 2:
                self._skip_one_byte()
                continue

            total = HEADER.size + payload_length + CRC.size
            if len(buf) < total:
                break

            packet = parse_packet(bytes(buf[:total]))
            if packet is None:
                self.stats.crc_errors += 1
                self._skip_one_byte()
                continue

            del buf[:total]
            self._track_sequence(packet.sequence)
            self.stats.packets += 1
            packets.append(packet)

        return packets

    def _skip_one_byte(self) -> None:
        del self._buffer[:1]
        self.stats.bytes_discarded += 1

    def _track_sequence(self, sequence: int) -> None:
        if self._next_sequence is not None:
            gap = (sequence - self._next_sequence) & 0xFFFF
            # Large jumps are treated as a device reset, not as lost frames.
            if 0 < gap < 0x8000:
                self.stats.frames_lost += gap
        self._next_sequence = (sequence + 1) & 0xFFFF


def find_pico_port() -> str | None:
    """Return the first serial port that looks like a Raspberry Pi Pico."""
    from serial.tools import list_ports

    for port in list_ports.comports():
        if port.vid == PICO_USB_VID:
            return port.device
    return None


class SerialListener(threading.Thread):
    """Background USB CDC reader that publishes validated audio packets."""

    def __init__(
        self,
        port: str,
        baudrate: int,
        output_queue: queue.Queue[AudioPacket],
        stop_event: threading.Event,
        reconnect_delay_s: float = 1.0,
    ) -> None:
        super().__init__(name="livescribe-serial", daemon=True)
        self.port = port
        self.baudrate = baudrate
        self.output_queue = output_queue
        self.stop_event = stop_event
        self.reconnect_delay_s = reconnect_delay_s
        self.framer = PacketFramer()
        self.packets_dropped = 0  # discarded because the consumer fell behind
        self.last_error: Exception | None = None
        self.connect_count = 0  # successful port opens (1 = first connection)
        self.connected = False

    @property
    def stats(self) -> FramerStats:
        return self.framer.stats

    def run(self) -> None:
        """Read serial bytes, resynchronize on packet magic, and enqueue frames."""
        import serial

        while not self.stop_event.is_set():
            try:
                # USB CDC ignores the baud rate, but asserting DTR is required:
                # the firmware only transmits while stdio_usb_connected().
                with serial.Serial(self.port, self.baudrate, timeout=0.1) as conn:
                    conn.dtr = True
                    conn.reset_input_buffer()
                    self.framer = PacketFramer(stats=self.framer.stats)
                    self.last_error = None
                    self.connect_count += 1
                    self.connected = True
                    self._read_loop(conn)
            except serial.SerialException as exc:
                # Device unplugged or port busy: wait and try again.
                self.last_error = exc
                self.connected = False
                self.stop_event.wait(self.reconnect_delay_s)
        self.connected = False

    def _read_loop(self, conn: serial.Serial) -> None:
        while not self.stop_event.is_set():
            chunk = conn.read(max(conn.in_waiting, MAX_PACKET_BYTES))
            if not chunk:
                continue
            for packet in self.framer.feed(chunk):
                self._publish(packet)

    def _publish(self, packet: AudioPacket) -> None:
        try:
            self.output_queue.put_nowait(packet)
        except queue.Full:
            # Drop the oldest frame so latency stays bounded.
            try:
                self.output_queue.get_nowait()
                self.packets_dropped += 1
            except queue.Empty:
                pass
            self.output_queue.put_nowait(packet)


def wait_for_port(timeout_s: float = 10.0) -> str | None:
    """Poll for a Pico serial port, useful right after plugging it in."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        port = find_pico_port()
        if port:
            return port
        time.sleep(0.25)
    return None
