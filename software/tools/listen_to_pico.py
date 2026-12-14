"""Record (and optionally hear live) the audio the Pico streams over USB.

A bring-up tool for the analog front end and the ADC/DMA/USB path. It:
- reads framed packets from the Pico with SerialListener,
- removes the ADC's DC bias with a one-pole high-pass (DC blocker),
- scales the 12-bit codes to 16-bit PCM and writes a 16 kHz mono WAV,
- prints link and signal statistics once per second,
- plays the recording back when you stop (Windows, no extra packages), and
- with --live, also plays the audio in real time (needs `pip install sounddevice`).

Usage, from the repository root:
    py software/tools/listen_to_pico.py                  # record until Ctrl+C, then play
    py software/tools/listen_to_pico.py --seconds 5      # 5 s clip
    py software/tools/listen_to_pico.py --live --gain 4  # hear it live, 4x louder
    py software/tools/listen_to_pico.py --port COM5 --out test.wav

Requires: pyserial (`pip install pyserial`).
"""

from __future__ import annotations

import argparse
import array
import math
import queue
import sys
import threading
import time
import wave
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from software.src import config  # noqa: E402
from software.src.serial_listener import (  # noqa: E402
    AudioPacket,
    SerialListener,
    find_pico_port,
    wait_for_port,
)


class DCBlocker:
    """y[n] = x[n] - x[n-1] + R*y[n-1]; removes the ADC mid-rail bias."""

    def __init__(
        self,
        sample_rate_hz: int = config.SAMPLE_RATE_HZ,
        cutoff_hz: float = config.DC_BLOCKER_CUTOFF_HZ,
    ) -> None:
        self.r = math.exp(-2.0 * math.pi * cutoff_hz / sample_rate_hz)
        self.x_prev: float | None = None
        self.y_prev = 0.0

    def process(self, samples: tuple[int, ...], gain: float = config.DEFAULT_GAIN) -> tuple[array.array, int]:
        """Return int16 PCM samples and the number that clipped."""
        if self.x_prev is None:
            self.x_prev = float(samples[0])  # avoid a startup step
        r, x_prev, y_prev = self.r, self.x_prev, self.y_prev
        scale = config.ADC_TO_INT16 * gain
        pcm_max = int(config.PCM_INT16_MAX)
        pcm_min = int(config.PCM_INT16_MIN)
        out = array.array("h", bytes(config.WAV_SAMPLE_WIDTH_BYTES * len(samples)))
        clipped = 0
        for i, x in enumerate(samples):
            y = x - x_prev + r * y_prev
            x_prev, y_prev = x, y
            v = int(y * scale)
            if v > pcm_max:
                v, clipped = pcm_max, clipped + 1
            elif v < pcm_min:
                v, clipped = pcm_min, clipped + 1
            out[i] = v
        self.x_prev, self.y_prev = x_prev, y_prev
        return out, clipped


class LivePlayer:
    """Jitter-buffered real-time playback via sounddevice (optional dependency)."""

    def __init__(self, sample_rate_hz: int = config.SAMPLE_RATE_HZ, latency_s: float = 0.15) -> None:
        import sounddevice as sd

        self._buf = bytearray()
        self._lock = threading.Lock()
        self._prefill = int(latency_s * sample_rate_hz) * config.WAV_SAMPLE_WIDTH_BYTES
        self._max = self._prefill * 4
        self._started = False
        self.underruns = 0
        self._stream = sd.RawOutputStream(
            samplerate=sample_rate_hz,
            channels=config.WAV_CHANNELS,
            dtype="int16",
            callback=self._callback,
        )
        self._stream.start()

    def write(self, pcm: bytes) -> None:
        with self._lock:
            self._buf.extend(pcm)
            # USB and sound-card clocks drift; drop old audio if we fall behind.
            if len(self._buf) > self._max:
                del self._buf[: len(self._buf) - self._prefill]

    def _callback(self, outdata, frames, _time, _status) -> None:  # noqa: ANN001
        need = frames * config.WAV_SAMPLE_WIDTH_BYTES
        with self._lock:
            if not self._started and len(self._buf) < self._prefill:
                outdata[:] = bytes(need)
                return
            self._started = True
            chunk = bytes(self._buf[:need])
            del self._buf[:need]
        if len(chunk) < need:
            self.underruns += 1
            chunk += bytes(need - len(chunk))
        outdata[:] = chunk

    def close(self) -> None:
        self._stream.stop()
        self._stream.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", help="Serial port (default: auto-detect the Pico, e.g. COM5).")
    parser.add_argument("--seconds", type=float, help="Stop after this many seconds (default: Ctrl+C).")
    parser.add_argument(
        "--out",
        type=config.wav_path,
        help="Output WAV name, saved in outputs/wav/ unless an absolute path (default: pico_capture_<time>.wav).",
    )
    parser.add_argument("--gain", type=float, default=config.DEFAULT_GAIN, help="Digital gain applied after DC removal.")
    parser.add_argument("--live", action="store_true", help="Play audio in real time (needs sounddevice).")
    parser.add_argument("--no-playback", action="store_true", help="Don't play the WAV when finished.")
    parser.add_argument(
        "--raw",
        action="store_true",
        help="Also save the unprocessed 12-bit ADC codes to <out>.raw.csv.",
    )
    return parser


def resolve_port(requested: str | None) -> str:
    if requested:
        return requested
    port = find_pico_port()
    if port is None:
        print("Waiting for a Pico to appear on USB...", flush=True)
        port = wait_for_port(timeout_s=15.0)
    if port is None:
        sys.exit("No Pico serial port found. Plug it in or pass --port COMx.")
    return port


def play_wav(path: Path) -> None:
    if sys.platform == "win32":
        import winsound

        print(f"Playing back {path.name} ... (Ctrl+C to stop)")
        winsound.PlaySound(str(path), winsound.SND_FILENAME)
    else:
        print(f"Open {path} in any audio player to listen.")


def main() -> int:
    args = build_parser().parse_args()
    port = resolve_port(args.port)
    out_path: Path = args.out or config.wav_path()

    player = None
    if args.live:
        try:
            player = LivePlayer(config.SAMPLE_RATE_HZ)
        except ImportError:
            print("--live needs sounddevice: pip install sounddevice  (continuing without it)")

    packets: queue.Queue[AudioPacket] = queue.Queue(maxsize=config.QUEUE_MAXSIZE)
    stop_event = threading.Event()
    listener = SerialListener(port, config.SERIAL_BAUD, packets, stop_event)
    listener.start()

    dc = DCBlocker(config.SAMPLE_RATE_HZ)
    raw_file = open(out_path.with_suffix(".raw.csv"), "w") if args.raw else None
    wav = wave.open(str(out_path), "wb")
    wav.setnchannels(config.WAV_CHANNELS)
    wav.setsampwidth(config.WAV_SAMPLE_WIDTH_BYTES)
    wav.setframerate(config.SAMPLE_RATE_HZ)

    print(f"Listening on {port} -> {out_path}  (Ctrl+C to stop)")
    start = time.monotonic()
    last_report = start
    total_samples = 0
    win = {"n": 0, "min": config.ADC_FULL_SCALE, "max": 0, "sum": 0, "sumsq": 0.0, "clip": 0, "pkts": 0}
    last_lost = 0
    seen_connections = 0
    disconnects = 0
    was_connected = False

    try:
        while args.seconds is None or time.monotonic() - start < args.seconds:
            try:
                packet = packets.get(timeout=config.CONSUMER_QUEUE_TIMEOUT_S)
            except queue.Empty:
                packet = None

            # Report link drops once, instead of every second.
            if was_connected and not listener.connected:
                disconnects += 1
                print(
                    f"  !! {port} disappeared - the Pico dropped off USB "
                    f"({listener.last_error}). Waiting for it to come back...",
                    flush=True,
                )
            was_connected = listener.connected

            if packet is not None and listener.connect_count > seen_connections:
                # The firmware's sequence counts frames since boot (50/s), so it
                # tells us whether the Pico rebooted or only the USB link dropped.
                seen_connections = listener.connect_count
                uptime_s = packet.sequence * config.FRAME_SIZE_SAMPLES / config.SAMPLE_RATE_HZ
                label = "connected" if seen_connections == 1 else "RECONNECTED"
                hint = "  <- Pico just rebooted" if seen_connections > 1 and uptime_s < 5 else ""
                print(f"  {label}: Pico uptime ~{uptime_s:.1f} s (seq {packet.sequence}){hint}", flush=True)

            if packet is not None:
                # Keep the WAV time-aligned: fill lost frames with silence.
                lost = listener.stats.frames_lost - last_lost
                last_lost = listener.stats.frames_lost
                if 0 < lost <= config.MAX_SILENCE_FILL_FRAMES and total_samples:
                    silence = bytes(config.WAV_SAMPLE_WIDTH_BYTES * config.FRAME_SIZE_SAMPLES * lost)
                    wav.writeframes(silence)
                    total_samples += config.FRAME_SIZE_SAMPLES * lost

                pcm, clipped = dc.process(packet.samples, args.gain)
                pcm_bytes = pcm.tobytes()
                wav.writeframes(pcm_bytes)
                if player:
                    player.write(pcm_bytes)
                if raw_file:
                    raw_file.write("\n".join(map(str, packet.samples)) + "\n")

                total_samples += len(pcm)
                win["pkts"] += 1
                win["n"] += len(packet.samples)
                win["min"] = min(win["min"], min(packet.samples))
                win["max"] = max(win["max"], max(packet.samples))
                win["sum"] += sum(packet.samples)
                win["sumsq"] += sum(v * v for v in pcm)
                win["clip"] += clipped

            now = time.monotonic()
            if now - last_report >= config.STATS_REPORT_INTERVAL_S:
                if win["n"] or listener.connected:
                    report(listener, win, now - last_report, port)
                win = {"n": 0, "min": config.ADC_FULL_SCALE, "max": 0, "sum": 0, "sumsq": 0.0, "clip": 0, "pkts": 0}
                last_report = now
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        listener.join(timeout=config.THREAD_JOIN_TIMEOUT_S)
        wav.close()
        if raw_file:
            raw_file.close()
        if player:
            player.close()

    s = listener.stats
    print(f"\nSaved {total_samples / config.SAMPLE_RATE_HZ:.2f} s to {out_path.resolve()}")
    print(
        f"Packets ok={s.packets}  crc_errors={s.crc_errors}  frames_lost={s.frames_lost}  "
        f"bytes_discarded={s.bytes_discarded}  usb_disconnects={disconnects}"
    )
    if disconnects:
        print(
            "The Pico kept dropping off USB. Try another cable/port (no hub), and run once with the\n"
            "mic circuit unplugged from 3V3/GND - if that fixes it, the circuit is browning out the Pico."
        )

    if total_samples == 0:
        print("No audio received. Check that the firmware is flashed and nothing else has the port open.")
        return 1
    if not args.no_playback:
        try:
            play_wav(out_path)
        except KeyboardInterrupt:
            pass
    return 0


def report(listener: SerialListener, win: dict, elapsed: float, port: str) -> None:
    if win["n"] == 0:
        err = f" ({listener.last_error})" if listener.last_error else ""
        print(f"  no data from {port}{err}", flush=True)
        return
    rate = win["n"] / elapsed
    mean = win["sum"] / win["n"]
    rms = math.sqrt(win["sumsq"] / win["n"])
    dbfs = 20 * math.log10(rms / config.PCM_INT16_MAX_ABS) if rms > 0 else -120.0
    rail = " RAIL!" if win["min"] <= 0 or win["max"] >= config.ADC_FULL_SCALE else ""
    meter = "#" * max(0, min(40, int((dbfs + 80) / 2)))
    s = listener.stats
    print(
        f"  {rate:7.0f} S/s  adc[min {win['min']:4d} mean {mean:6.1f} max {win['max']:4d}]{rail}"
        f"  {dbfs:6.1f} dBFS {meter:<40}"
        f"  crc_err={s.crc_errors} lost={s.frames_lost}" + (f" clip={win['clip']}" if win["clip"] else ""),
        flush=True,
    )


if __name__ == "__main__":
    raise SystemExit(main())