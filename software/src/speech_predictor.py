"""Stream denoised Pico audio batches to WhisperLive and print transcriptions.

Pipeline layer:
    serial_listener -> signal_processor -> speech_predictor -> terminal

Provides ``AudioSender`` and ``SpeechPredictor`` to consume ``CleanedBatch``
items produced by ``signal_processor`` and stream them to a running WhisperLive
server, printing live partial and finalized transcriptions to stdout.

Start the WhisperLive server first (separate terminal, from the WhisperLive folder):
    python run_server.py --port 9090 --backend faster_whisper

Do NOT start the server with --raw_pcm_input. StreamingTranscriptionClient converts
int16 to float32 itself before sending, and a server in raw-PCM mode would then
misread those float32 bytes as int16.
"""

from __future__ import annotations

import math
import queue
import sys
import threading
import time
import wave
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

REPO_ROOT = next(
    (p for p in Path(__file__).resolve().parents if (p / "software").is_dir()),
    Path(__file__).resolve().parent,
)
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from software.src import config  # noqa: E402
from software.src.signal_processor import CleanedBatch  # noqa: E402

if TYPE_CHECKING:
    from software.src.serial_listener import SerialListener


class AudioSender:
    """Batches cleaned 16-bit PCM frames into chunks and sends them to WhisperLive.

    Matches ``pico_to_whisperlive.py``: either ``int16`` (default) or ``float32``
    arrives at the server as float32, so the server must run WITHOUT ``--raw_pcm_input``.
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


class SpeechPredictor:
    """Consumes cleaned batches from ``signal_processor`` and streams them to WhisperLive.

    Automatically prints live partial and finalized transcriptions to stdout.
    """

    def __init__(
        self,
        host: str = config.DEFAULT_WHISPER_HOST,
        server_port: int = config.DEFAULT_WHISPER_PORT,
        model: str = config.DEFAULT_WHISPER_MODEL,
        lang: str = config.DEFAULT_WHISPER_LANG,
        vad: bool = config.DEFAULT_USE_VAD,
        fmt: str = config.DEFAULT_PCM_FORMAT,
        chunk_ms: int = config.DEFAULT_CHUNK_MS,
        save_wav: Path | None = None,
        client_factory=None,  # noqa: ANN001
    ) -> None:
        self.host = host
        self.server_port = server_port
        self.model = model
        self.lang = lang
        self.vad = vad
        self.fmt = fmt
        self.chunk_ms = chunk_ms
        self.save_wav = save_wav
        self._client_factory = client_factory

        self.committed: list[str] = []
        self.pending: dict[str, str] = {"text": ""}
        self.counts: dict[str, int] = {"ready": 0, "partial": 0, "committed": 0}

    def _on_ready(self) -> None:
        self.counts["ready"] += 1
        print("WhisperLive ready - speak into the mic.", flush=True)

    def _on_partial(self, text: str, _segments) -> None:  # noqa: ANN001
        self.counts["partial"] += 1
        self.pending["text"] = text
        print(f"\r… {text[-100:]:<100}", end="", flush=True)

    def _on_committed(self, text: str, _segments) -> None:  # noqa: ANN001
        self.counts["committed"] += 1
        cleaned_text = text.strip()
        if cleaned_text:
            self.committed.append(cleaned_text)
        self.pending["text"] = ""
        print(f"\r✓ {text:<100}", flush=True)

    def _create_client(self):  # noqa: ANN202
        if self._client_factory is not None:
            return self._client_factory(
                self.host,
                self.server_port,
                lang=self.lang,
                model=self.model,
                use_vad=self.vad,
                on_session_started=self._on_ready,
                on_partial_transcript=self._on_partial,
                on_committed_transcript=self._on_committed,
                on_error=lambda e: print(f"\nWhisperLive error: {e}", file=sys.stderr, flush=True),
                on_close=lambda: print("\nWhisperLive connection closed.", flush=True),
            )

        from whisper_live.client import StreamingTranscriptionClient

        return StreamingTranscriptionClient(
            self.host,
            self.server_port,
            lang=self.lang,
            model=self.model,
            use_vad=self.vad,
            on_session_started=self._on_ready,
            on_partial_transcript=self._on_partial,
            on_committed_transcript=self._on_committed,
            on_error=lambda e: print(f"\nWhisperLive error: {e}", file=sys.stderr, flush=True),
            on_close=lambda: print("\nWhisperLive connection closed.", flush=True),
        )

    def run_stream(
        self,
        cleaned_queue: queue.Queue[CleanedBatch],
        stop_event: threading.Event,
        seconds: float | None = None,
        listener: SerialListener | None = None,
        port: str = "",
        stats: bool = False,
    ) -> dict[str, int | float]:
        """Stream cleaned batches from ``cleaned_queue`` to WhisperLive until stopped."""
        client = self._create_client()

        wav = None
        if self.save_wav:
            wav = wave.open(str(self.save_wav), "wb")
            wav.setnchannels(config.WAV_CHANNELS)
            wav.setsampwidth(config.WAV_SAMPLE_WIDTH_BYTES)
            wav.setframerate(config.SAMPLE_RATE_HZ)

        sender = AudioSender(client, chunk_ms=self.chunk_ms, fmt=self.fmt, wav=wav)
        start = time.monotonic()
        last_report = start
        win = {"n": 0, "sumsq": 0.0, "clip": 0, "calibrated": False}
        total_samples = 0
        disconnects = 0
        was_connected = False

        try:
            with client:
                while not stop_event.is_set() and (seconds is None or time.monotonic() - start < seconds):
                    try:
                        batch = cleaned_queue.get(timeout=config.CONSUMER_QUEUE_TIMEOUT_S)
                    except queue.Empty:
                        batch = None

                    if listener is not None:
                        if was_connected and not listener.connected:
                            disconnects += 1
                            print(
                                f"\n  !! {port} disappeared - the Pico dropped off USB "
                                f"({listener.last_error}). Waiting for it to come back...",
                                flush=True,
                            )
                        was_connected = listener.connected

                    if batch is not None:
                        sender.push(batch.pcm_bytes)
                        samples_f = batch.samples.astype(np.float64)
                        total_samples += len(batch.samples)
                        win["n"] += len(batch.samples)
                        win["sumsq"] += float(np.sum(samples_f * samples_f))
                        win["clip"] += batch.clipped
                        win["calibrated"] = batch.noise_calibrated

                    now = time.monotonic()
                    if now - last_report >= config.STATS_REPORT_INTERVAL_S:
                        if stats:
                            self._print_stats(listener, win, port)
                        win = {"n": 0, "sumsq": 0.0, "clip": 0, "calibrated": win["calibrated"]}
                        last_report = now

                sender.flush()
        except KeyboardInterrupt:
            pass
        finally:
            if wav is not None:
                wav.close()

        if self.pending["text"].strip():
            self.committed.append(self.pending["text"].strip())
            self.pending["text"] = ""

        return {
            "total_samples": total_samples,
            "sent_samples": sender.sent_samples,
            "disconnects": disconnects,
        }

    def get_transcript(self) -> str:
        """Return all committed transcript lines joined by newlines."""
        return "\n".join(line for line in self.committed if line)

    @staticmethod
    def _print_stats(listener: SerialListener | None, win: dict, port: str) -> None:
        if win["n"] == 0:
            err = f" ({listener.last_error})" if listener and listener.last_error else ""
            print(f"\n  no data from {port}{err}", flush=True)
            return
        rms = math.sqrt(win["sumsq"] / win["n"])
        dbfs = 20 * math.log10(rms / config.PCM_INT16_MAX_ABS) if rms > 0 else -120.0
        cal = "on" if win["calibrated"] else "calibrating"
        if listener is not None:
            s = listener.stats
            print(
                f"\n  {dbfs:6.1f} dBFS  denoise={cal}  crc_err={s.crc_errors} lost={s.frames_lost}"
                + (f" clip={win['clip']}" if win["clip"] else ""),
                flush=True,
            )
        else:
            print(f"\n  {dbfs:6.1f} dBFS  denoise={cal}", flush=True)