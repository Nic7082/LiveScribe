"""Live speech-to-text from the Pico's USB audio stream, using WhisperLive.

Same capture and signal path as listen_to_pico.py (SerialListener -> DC blocker
-> 16-bit PCM at 16 kHz mono), but instead of only writing a WAV file the audio
is streamed to a running WhisperLive server and the transcript is printed live.

Start the server first (separate terminal, from the WhisperLive folder):
    python run_server.py --port 9090 --backend faster_whisper

Do NOT start the server with --raw_pcm_input. StreamingTranscriptionClient converts
int16 to float32 itself before sending, and a server in raw-PCM mode would then
misread those float32 bytes as int16 (garbage audio, so no text comes back).

Usage, from the repository root:
    py software/tools/pico_to_whisperlive.py                 # auto-detect the Pico
    py software/tools/pico_to_whisperlive.py --gain 1        # default gain is 1
    py software/tools/pico_to_whisperlive.py --stats         # print level/link stats
    py software/tools/pico_to_whisperlive.py --save-wav sent.wav   # keep what was sent
    py software/tools/pico_to_whisperlive.py --format float32  # same result as int16
    py software/tools/pico_to_whisperlive.py --out talk.txt  # choose the transcript file

Press Ctrl+C to stop. The full transcript is then printed and saved to a text file.

Requires: pyserial, numpy and whisper-live (`pip install pyserial whisper-live`).
"""

from __future__ import annotations

import argparse
import math
import queue
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from software.src import config  # noqa: E402
from software.src.serial_listener import AudioPacket, SerialListener  # noqa: E402
from software.tools.listen_to_pico import DCBlocker, resolve_port  # noqa: E402


class AudioSender:
    """Batches 20 ms int16 frames into larger chunks and sends them to WhisperLive.

    Either format ends up as float32 on the wire: the client normalizes int16
    (divides by 32768) itself. So int16 (the default here) and float32 give the
    same result, and the server must run WITHOUT --raw_pcm_input.
    """

    def __init__(
        self,
        client,  # noqa: ANN001
        chunk_ms: int = config.DEFAULT_CHUNK_MS,
        fmt: str = config.DEFAULT_PCM_FORMAT,
        wav: wave.Wave_write | None = None,
    ) -> None:
        self.client = client
        self.fmt = fmt
        self.wav = wav
        self.chunk_bytes = config.WAV_SAMPLE_WIDTH_BYTES * int(config.SAMPLE_RATE_HZ * chunk_ms / 1000)
        self.sent_samples = 0
        self._buf = bytearray()

    def push(self, pcm: bytes) -> None:
        self._buf.extend(pcm)
        while len(self._buf) >= self.chunk_bytes:
            self._send(bytes(self._buf[: self.chunk_bytes]))
            del self._buf[: self.chunk_bytes]

    def flush(self) -> None:
        if self._buf:
            self._send(bytes(self._buf))
            self._buf.clear()

    def _send(self, data: bytes) -> None:
        if self.wav is not None:
            self.wav.writeframes(data)
        if self.fmt == "float32":
            samples = np.frombuffer(data, dtype=np.int16).astype(np.float32) / config.PCM_INT16_MAX_ABS
            self.client.send(samples.tobytes(), pcm_format="float32")
        else:
            self.client.send(data, pcm_format="int16")
        self.sent_samples += len(data) // config.WAV_SAMPLE_WIDTH_BYTES


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", help="Serial port (default: auto-detect the Pico, e.g. COM5).")
    parser.add_argument("--seconds", type=float, help="Stop after this many seconds (default: Ctrl+C).")
    parser.add_argument(
        "--out",
        type=config.transcript_path,
        help="Transcript file name, saved in outputs/transcripts/ unless an absolute path "
        "(default: pico_transcript_<time>.txt).",
    )
    parser.add_argument(
        "--save-wav",
        type=config.wav_path,
        metavar="FILE",
        help="Also save exactly the audio sent to WhisperLive, in outputs/wav/ "
        "unless an absolute path (for debugging).",
    )
    parser.add_argument("--gain", type=float, default=config.DEFAULT_GAIN, help="Digital gain applied after DC removal.")
    parser.add_argument("--host", default=config.DEFAULT_WHISPER_HOST, help="WhisperLive server host.")
    parser.add_argument("--server-port", type=int, default=config.DEFAULT_WHISPER_PORT, help="WhisperLive server port.")
    parser.add_argument("--model", default=config.DEFAULT_WHISPER_MODEL, help="Whisper model size (tiny/base/small/...).")
    parser.add_argument("--lang", default=config.DEFAULT_WHISPER_LANG, help="Language code, e.g. en.")
    parser.add_argument("--vad", action="store_true", help="Enable server-side voice activity detection.")
    parser.add_argument(
        "--format",
        choices=config.SUPPORTED_PCM_FORMATS,
        default=config.DEFAULT_PCM_FORMAT,
        help="Sample format handed to the client; both reach the server as float32.",
    )
    parser.add_argument("--chunk-ms", type=int, default=config.DEFAULT_CHUNK_MS, help="Audio sent to the server per message.")
    parser.add_argument("--stats", action="store_true", help="Print level and link statistics once per second.")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    port = resolve_port(args.port)

    # Imported late so --help works without whisper-live installed.
    try:
        from whisper_live.client import StreamingTranscriptionClient
    except ImportError:
        sys.exit("whisper-live is not installed in this Python environment: pip install whisper-live")

    out_path: Path = args.out or config.transcript_path()
    committed: list[str] = []   # finalized text, in order
    pending = {"text": ""}      # latest in-progress text, not yet finalized
    counts = {"ready": 0, "partial": 0, "committed": 0}

    def on_ready() -> None:
        counts["ready"] += 1
        print("WhisperLive ready - speak into the mic.", flush=True)

    def on_partial(text: str, _segments) -> None:  # noqa: ANN001
        counts["partial"] += 1
        pending["text"] = text
        print(f"\r… {text[-100:]:<100}", end="", flush=True)

    def on_committed(text: str, _segments) -> None:  # noqa: ANN001
        counts["committed"] += 1
        committed.append(text.strip())
        pending["text"] = ""
        print(f"\r✓ {text:<100}", flush=True)

    client = StreamingTranscriptionClient(
        args.host,
        args.server_port,
        lang=args.lang,
        model=args.model,
        use_vad=args.vad,
        on_session_started=on_ready,
        on_partial_transcript=on_partial,
        on_committed_transcript=on_committed,
        on_error=lambda e: print(f"\nWhisperLive error: {e}", file=sys.stderr, flush=True),
        on_close=lambda: print("\nWhisperLive connection closed.", flush=True),
    )

    wav = None
    if args.save_wav:
        wav = wave.open(str(args.save_wav), "wb")
        wav.setnchannels(config.WAV_CHANNELS)
        wav.setsampwidth(config.WAV_SAMPLE_WIDTH_BYTES)
        wav.setframerate(config.SAMPLE_RATE_HZ)

    packets: queue.Queue[AudioPacket] = queue.Queue(maxsize=config.QUEUE_MAXSIZE)
    stop_event = threading.Event()
    listener = SerialListener(port, config.SERIAL_BAUD, packets, stop_event)
    listener.start()

    dc = DCBlocker(config.SAMPLE_RATE_HZ)
    sender = AudioSender(client, args.chunk_ms, args.format, wav)

    print(
        f"Listening on {port} -> ws://{args.host}:{args.server_port}  "
        f"(format={args.format}, vad={'on' if args.vad else 'off'}, gain={args.gain})  (Ctrl+C to stop)"
    )
    start = time.monotonic()
    last_report = start
    win = {"n": 0, "sumsq": 0.0, "clip": 0}
    last_lost = 0
    seen_connections = 0
    disconnects = 0
    was_connected = False
    total_samples = 0

    try:
        with client:
            while args.seconds is None or time.monotonic() - start < args.seconds:
                try:
                    packet = packets.get(timeout=config.CONSUMER_QUEUE_TIMEOUT_S)
                except queue.Empty:
                    packet = None

                if was_connected and not listener.connected:
                    disconnects += 1
                    print(
                        f"\n  !! {port} disappeared - the Pico dropped off USB "
                        f"({listener.last_error}). Waiting for it to come back...",
                        flush=True,
                    )
                was_connected = listener.connected

                if packet is not None and listener.connect_count > seen_connections:
                    seen_connections = listener.connect_count
                    uptime_s = packet.sequence * config.FRAME_SIZE_SAMPLES / config.SAMPLE_RATE_HZ
                    label = "connected" if seen_connections == 1 else "RECONNECTED"
                    print(f"\n  {label}: Pico uptime ~{uptime_s:.1f} s (seq {packet.sequence})", flush=True)

                if packet is not None:
                    # Keep the audio time-aligned: fill lost frames with silence.
                    lost = listener.stats.frames_lost - last_lost
                    last_lost = listener.stats.frames_lost
                    if 0 < lost <= config.MAX_SILENCE_FILL_FRAMES and total_samples:
                        sender.push(bytes(config.WAV_SAMPLE_WIDTH_BYTES * config.FRAME_SIZE_SAMPLES * lost))
                        total_samples += config.FRAME_SIZE_SAMPLES * lost

                    pcm, clipped = dc.process(packet.samples, args.gain)
                    sender.push(pcm.tobytes())
                    total_samples += len(pcm)
                    win["n"] += len(pcm)
                    win["sumsq"] += sum(v * v for v in pcm)
                    win["clip"] += clipped

                now = time.monotonic()
                if now - last_report >= config.STATS_REPORT_INTERVAL_S:
                    if args.stats:
                        report(listener, win, port)
                    win = {"n": 0, "sumsq": 0.0, "clip": 0}
                    last_report = now
            sender.flush()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        listener.join(timeout=config.THREAD_JOIN_TIMEOUT_S)
        if wav is not None:
            wav.close()

    # Text that was still in progress when you pressed Ctrl+C never got finalized.
    if pending["text"].strip():
        committed.append(pending["text"].strip())
    transcript = "\n".join(line for line in committed if line)
    if transcript:
        out_path.write_text(transcript + "\n", encoding="utf-8")
        print("\n----- Transcript -----")
        print(transcript)
        print(f"----------------------\nSaved to {out_path.resolve()}")
    else:
        print("\nNo transcript text was received from WhisperLive.")

    s = listener.stats
    print(f"\nStreamed {sender.sent_samples / config.SAMPLE_RATE_HZ:.2f} s of audio ({args.format}).")
    print(
        f"WhisperLive events: ready={counts['ready']} partial={counts['partial']} "
        f"committed={counts['committed']}"
    )
    print(
        f"Packets ok={s.packets}  crc_errors={s.crc_errors}  frames_lost={s.frames_lost}  "
        f"bytes_discarded={s.bytes_discarded}  usb_disconnects={disconnects}"
    )
    if args.save_wav:
        print(f"Audio sent to the server saved to {args.save_wav.resolve()}")
    if total_samples == 0:
        print("No audio received. Check that the firmware is flashed and nothing else has the port open.")
        return 1
    if counts["ready"] == 0:
        print("The server never reported ready: check that run_server.py is running and the host/port match.")
    elif counts["partial"] + counts["committed"] == 0:
        print(
            "Connected but no text came back. Make sure the server was started WITHOUT "
            "--raw_pcm_input (it would misread the audio), and check that --save-wav sounds right."
        )
    return 0


def report(listener: SerialListener, win: dict, port: str) -> None:
    if win["n"] == 0:
        err = f" ({listener.last_error})" if listener and listener.last_error else ""
        print(f"\n  no data from {port}{err}", flush=True)
        return
    rms = math.sqrt(win["sumsq"] / win["n"])
    dbfs = 20 * math.log10(rms / config.PCM_INT16_MAX_ABS) if rms > 0 else -120.0
    s = listener.stats
    print(
        f"\n  {dbfs:6.1f} dBFS  crc_err={s.crc_errors} lost={s.frames_lost}"
        + (f" clip={win['clip']}" if win["clip"] else ""),
        flush=True,
    )


if __name__ == "__main__":
    raise SystemExit(main())