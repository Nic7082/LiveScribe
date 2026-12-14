"""Measure end-to-end and per-stage latency across the live Pico-to-text pipeline.

Instruments the full pipeline without modifying core modules:
    Pico ADC (20 ms frame) -> SerialListener (t_rx) -> SignalProcessor (t_dsp)
    -> AudioSender (t_send) -> WhisperLive Server -> SpeechPredictor (t_partial / t_commit)

Metrics computed:
    1. Theoretical buffering floor (Pico framing + spectral OLA hop + WebSocket chunking)
    2. Stage-by-stage wall-clock latency via ``time.perf_counter()``:
       - DSP conditioning & spectral subtraction compute time
       - Packet arrival -> DSP completion latency
       - DSP completion -> WebSocket send (queue + chunking) latency
       - WebSocket send -> partial covering that send's audio (inference + RTT), matched
         via WhisperLive segment ``end`` timestamps
    3. Speech-onset -> First Partial Transcript (Time-to-First-Word, TTFW)
    4. Speech-onset -> Committed Transcript (utterance finalization latency)
    5. DSP Real-Time Factor (RTF)

Start the WhisperLive server first (separate terminal, from the WhisperLive folder):
    python run_server.py --port 9090 --backend faster_whisper

Usage, from the repository root:
    py software/tools/latency_calculator.py                    # run live and measure latency
    py software/tools/latency_calculator.py --seconds 15       # auto-stop after 15 seconds
    py software/tools/latency_calculator.py --beep             # emit speaker tone to test acoustic loop
    py software/tools/latency_calculator.py --gain 1.5 --stats # pass standard pipeline flags
"""

from __future__ import annotations

import argparse
import bisect
import math
import queue
import statistics
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

REPO_ROOT = next(
    (p for p in Path(__file__).resolve().parents if (p / "software").is_dir()),
    Path(__file__).resolve().parent,
)
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from software.src import config  # noqa: E402
from software.src.main import build_parser as build_pipeline_parser, wait_for_pico_port  # noqa: E402
from software.src.serial_listener import AudioPacket, FramerStats, SerialListener  # noqa: E402
from software.src.signal_processor import (  # noqa: E402
    CleanedBatch,
    SignalProcessor,
    SignalProcessorWorker,
    load_noise_wav,
)
from software.src.speech_predictor import SpeechPredictor  # noqa: E402

DEFAULT_ONSET_DBFS = -38.0
UTTERANCE_SILENCE_RESET_S = 0.8
BEEP_FREQ_HZ = 1000.0
BEEP_DURATION_S = 0.15
BEEP_INTERVAL_S = 1.5  # gap between beeps; long enough for the previous one to be detected or time out
BEEP_DETECT_RATIO = 0.5  # fraction of a frame's AC power that must sit at BEEP_FREQ_HZ
BEEP_TIMEOUT_S = 1.0  # a beep not heard within this long is counted as missed
BEEP_MUTE_TAIL_S = 0.5  # extra time after a beep during which speech-onset detection is ignored
DEFAULT_BEEP_COUNT = 5


def tone_power_ratio(samples, freq_hz: float = BEEP_FREQ_HZ) -> float:  # noqa: ANN001
    """Return the fraction of a frame's AC power at ``freq_hz`` (0..1), via a single-bin DFT.

    Works on raw unsigned ADC samples because the mean is removed first. For a pure
    tone x = A·sin(ωn), |X(ω)| = A·N/2 and var(x) = A²/2, so 2|X|²/(N²·var) = 1.
    """
    x = np.asarray(samples, dtype=np.float64)
    n = len(x)
    if n == 0:
        return 0.0
    x = x - x.mean()
    var = float(np.mean(x * x))
    if var <= 0.0:
        return 0.0
    phase = 2.0 * np.pi * freq_hz * np.arange(n) / config.SAMPLE_RATE_HZ
    re = float(np.dot(x, np.cos(phase)))
    im = float(np.dot(x, np.sin(phase)))
    return min(1.0, 2.0 * (re * re + im * im) / (n * n * var))


def tone_onset_index(samples, freq_hz: float = BEEP_FREQ_HZ) -> int:  # noqa: ANN001
    """Return the sample index where a ``freq_hz`` tone starts inside ``samples``.

    Demodulates to baseband (x·e^{-jωn}) and averages over exactly one tone period,
    which cancels the 2ω image and leaves the tone's amplitude envelope. For a step
    onset at sample s, the envelope reaches half its maximum when half the averaging
    window holds tone, i.e. at window start s - period/2.
    """
    x = np.asarray(samples, dtype=np.float64)
    x = x - x.mean()
    period = max(1, round(config.SAMPLE_RATE_HZ / freq_hz))
    if len(x) < period:
        return 0
    n = np.arange(len(x))
    baseband = x * np.exp(-2j * np.pi * freq_hz * n / config.SAMPLE_RATE_HZ)
    envelope = np.abs(np.convolve(baseband, np.ones(period) / period, mode="valid"))
    first_half_max = int(np.argmax(envelope >= 0.5 * envelope.max()))
    return min(len(x) - 1, first_half_max + period // 2)


@dataclass
class LatencyTracker:
    """Thread-safe store for per-packet and per-utterance monotonic timestamps."""

    pico_frame_ms: float = 1000.0 * config.FRAME_SIZE_SAMPLES / config.SAMPLE_RATE_HZ
    ola_hop_ms: float = (
        1000.0 * max(2, round(config.SAMPLE_RATE_HZ * config.SPECTRAL_FRAME_HALF_S)) / config.SAMPLE_RATE_HZ
    )
    chunk_ms: float = float(config.DEFAULT_CHUNK_MS)
    onset_dbfs: float = DEFAULT_ONSET_DBFS

    _lock: threading.Lock = field(default_factory=threading.Lock)
    _packet_rx_times: dict[int, float] = field(default_factory=dict)
    _batch_records: deque[tuple[float, float, float]] = field(default_factory=deque)

    dsp_compute_ms: list[float] = field(default_factory=list)
    rx_to_dsp_ms: list[float] = field(default_factory=list)
    dsp_to_send_ms: list[float] = field(default_factory=list)
    send_to_partial_ms: list[float] = field(default_factory=list)
    ttfw_ms: list[float] = field(default_factory=list)
    commit_latency_ms: list[float] = field(default_factory=list)
    acoustic_loop_ms: list[float] = field(default_factory=list)

    total_audio_s: float = 0.0
    total_dsp_s: float = 0.0

    # Parallel lists: cumulative audio seconds streamed after each send, and that send's wall-clock time.
    _send_audio_end_s: list[float] = field(default_factory=list)
    _send_times: list[float] = field(default_factory=list)
    _sent_audio_s: float = 0.0
    _max_partial_end_s: float = 0.0

    _active_utterance_onset: float | None = None
    _first_partial_recorded: bool = False
    _last_voice_time: float | None = None
    _last_beep_time: float | None = None
    _beep_mute_until: float = 0.0
    _prev_frame: tuple[int, object] | None = None  # (sequence, samples) of the last raw packet
    beeps_missed: int = 0

    def record_packet_rx(self, sequence: int, t_rx: float, samples=None) -> None:  # noqa: ANN001
        with self._lock:
            self._packet_rx_times[sequence] = t_rx
            if len(self._packet_rx_times) > config.QUEUE_MAXSIZE * 2:
                oldest_key = next(iter(self._packet_rx_times))
                del self._packet_rx_times[oldest_key]
            pending_beep = self._last_beep_time
            prev_frame = self._prev_frame
            if samples is not None:
                self._prev_frame = (sequence, samples)

        # A packet that arrives before the tone left the speaker cannot contain it.
        if pending_beep is None or samples is None or t_rx < pending_beep:
            return
        ratio = tone_power_ratio(samples)

        t_onset = None
        if ratio >= BEEP_DETECT_RATIO:
            # Detection fires on the first frame mostly filled with tone, so the onset may
            # sit late in the previous frame: search both when they are consecutive.
            current = np.asarray(samples, dtype=np.float64)
            if prev_frame is not None and prev_frame[0] == sequence - 1:
                buf = np.concatenate((np.asarray(prev_frame[1], dtype=np.float64), current))
            else:
                buf = current
            # t_rx is when the frame's last sample became available; earlier samples were
            # captured one sample period apart before it.
            samples_after_onset = len(buf) - 1 - tone_onset_index(buf)
            t_onset = float(t_rx - samples_after_onset / config.SAMPLE_RATE_HZ)

        with self._lock:
            if self._last_beep_time != pending_beep:
                return
            if t_onset is not None:
                self.acoustic_loop_ms.append((t_onset - pending_beep) * 1000.0)
                self._last_beep_time = None
            elif t_rx - pending_beep > BEEP_TIMEOUT_S:
                self.beeps_missed += 1
                self._last_beep_time = None

    def record_beep(self, t_dac: float) -> None:
        """Arm detection for a beep whose first sample reaches the speaker DAC at ``t_dac``."""
        with self._lock:
            if self._last_beep_time is not None:
                self.beeps_missed += 1
            self._last_beep_time = t_dac
            self._beep_mute_until = t_dac + BEEP_DURATION_S + BEEP_MUTE_TAIL_S

    def record_dsp(
        self,
        sequence: int,
        t_start: float,
        t_end: float,
        batch_samples: np.ndarray,
    ) -> None:
        n_samples = len(batch_samples)
        if n_samples == 0:
            return

        samples_f = batch_samples.astype(np.float64)
        rms = math.sqrt(float(np.mean(samples_f * samples_f)))
        dbfs = 20.0 * math.log10(rms / config.PCM_INT16_MAX_ABS) if rms > 0 else -120.0

        with self._lock:
            t_rx = self._packet_rx_times.pop(sequence, t_start)
            compute_ms = (t_end - t_start) * 1000.0
            rx_dsp_ms = (t_end - t_rx) * 1000.0

            self.dsp_compute_ms.append(compute_ms)
            self.rx_to_dsp_ms.append(rx_dsp_ms)
            self.total_dsp_s += t_end - t_start
            self.total_audio_s += n_samples / config.SAMPLE_RATE_HZ
            self._batch_records.append((t_rx, t_end, n_samples / config.SAMPLE_RATE_HZ))

            # Ignore the beep itself so it does not open a fake utterance and skew TTFW.
            if dbfs >= self.onset_dbfs and t_rx > self._beep_mute_until:
                if (
                    self._active_utterance_onset is None
                    or (
                        self._last_voice_time is not None
                        and (t_rx - self._last_voice_time) > UTTERANCE_SILENCE_RESET_S
                    )
                ):
                    self._active_utterance_onset = t_rx
                    self._first_partial_recorded = False
                self._last_voice_time = t_rx

    def record_send(self, t_send: float, chunk_audio_s: float) -> None:
        with self._lock:
            self._sent_audio_s += chunk_audio_s
            self._send_audio_end_s.append(self._sent_audio_s)
            self._send_times.append(t_send)
            while self._batch_records:
                _t_rx, t_dsp_end, _dur = self._batch_records.popleft()
                self.dsp_to_send_ms.append(max(0.0, (t_send - t_dsp_end) * 1000.0))

    def _match_send_to_partial(self, segments, t_partial: float) -> None:  # noqa: ANN001
        """Time a partial from the send that delivered the newest audio it transcribes.

        WhisperLive stamps each segment with ``end`` in seconds of streamed audio, so the
        chunk whose cumulative audio end first reaches ``end`` is the one that completed
        it. Only partials that extend coverage are counted: a re-decode of audio already
        measured would just add the time spent waiting for the next inference pass.
        Caller must hold ``self._lock``.
        """
        if not segments or not self._send_times:
            return
        try:
            seg_end_s = float(segments[-1]["end"])
        except (KeyError, TypeError, ValueError):
            return
        if seg_end_s <= self._max_partial_end_s:
            return
        self._max_partial_end_s = seg_end_s

        # Whisper timestamps can overshoot what was sent; clamp to the latest send.
        idx = min(bisect.bisect_left(self._send_audio_end_s, seg_end_s), len(self._send_times) - 1)
        t_send = self._send_times[idx]
        if t_partial >= t_send:
            self.send_to_partial_ms.append((t_partial - t_send) * 1000.0)

    def record_partial(self, text: str, t_partial: float, segments=None) -> None:  # noqa: ANN001
        if not text.strip():
            return
        with self._lock:
            self._match_send_to_partial(segments, t_partial)

            if self._active_utterance_onset is not None and not self._first_partial_recorded:
                e2e_ms = (t_partial - self._active_utterance_onset) * 1000.0 + self.pico_frame_ms
                self.ttfw_ms.append(e2e_ms)
                self._first_partial_recorded = True

    def record_committed(self, text: str, t_commit: float) -> None:
        if not text.strip():
            return
        with self._lock:
            if self._active_utterance_onset is not None:
                e2e_commit_ms = (t_commit - self._active_utterance_onset) * 1000.0 + self.pico_frame_ms
                self.commit_latency_ms.append(e2e_commit_ms)
                self._active_utterance_onset = None
                self._first_partial_recorded = False


class TimestampedQueue(queue.Queue):
    """Queue wrapper that stamps ``AudioPacket`` arrival times immediately upon enqueue."""

    def __init__(self, maxsize: int, tracker: LatencyTracker) -> None:
        super().__init__(maxsize=maxsize)
        self.tracker = tracker

    def put_nowait(self, item: AudioPacket) -> None:
        self.tracker.record_packet_rx(item.sequence, time.perf_counter(), item.samples)
        super().put_nowait(item)

    def put(self, item: AudioPacket, block: bool = True, timeout: float | None = None) -> None:
        self.tracker.record_packet_rx(item.sequence, time.perf_counter(), item.samples)
        super().put(item, block=block, timeout=timeout)


class InstrumentedSignalProcessor(SignalProcessor):
    """``SignalProcessor`` subclass that measures DSP conditioning and denoising latency."""

    def __init__(self, tracker: LatencyTracker, **kwargs) -> None:  # noqa: ANN003
        super().__init__(**kwargs)
        self.tracker = tracker

    def process_packet(
        self,
        packet: AudioPacket,
        framer_stats: FramerStats | None = None,
    ) -> CleanedBatch | None:
        t_start = time.perf_counter()
        batch = super().process_packet(packet, framer_stats)
        t_end = time.perf_counter()
        if batch is not None:
            self.tracker.record_dsp(packet.sequence, t_start, t_end, batch.samples)
        return batch


class InstrumentedSpeechPredictor(SpeechPredictor):
    """``SpeechPredictor`` subclass that records WebSocket send and transcript arrival times."""

    def __init__(self, tracker: LatencyTracker, **kwargs) -> None:  # noqa: ANN003
        super().__init__(**kwargs)
        self.tracker = tracker

    def _create_client(self):  # noqa: ANN202
        raw_client = super()._create_client()
        tracker = self.tracker
        orig_send = raw_client.send

        def timed_send(data: bytes, pcm_format: str = config.DEFAULT_PCM_FORMAT) -> None:
            bytes_per_sample = 4 if pcm_format == "float32" else 2
            chunk_audio_s = len(data) / bytes_per_sample / config.SAMPLE_RATE_HZ
            tracker.record_send(time.perf_counter(), chunk_audio_s)
            orig_send(data, pcm_format=pcm_format)

        raw_client.send = timed_send
        return raw_client

    def _on_partial(self, text: str, segments) -> None:  # noqa: ANN001
        self.tracker.record_partial(text, time.perf_counter(), segments)
        super()._on_partial(text, segments)

    def _on_committed(self, text: str, segments) -> None:  # noqa: ANN001
        self.tracker.record_committed(text, time.perf_counter())
        super()._on_committed(text, segments)


def play_sync_beep(tracker: LatencyTracker) -> None:
    """Play a short 1 kHz tone and arm detection at the moment it reaches the speaker DAC.

    The timestamp comes from PortAudio's ``outputBufferDacTime`` inside the stream
    callback, so audio driver buffering is excluded from the acoustic-loop figure.
    """
    import sounddevice as sd

    t = np.arange(int(config.SAMPLE_RATE_HZ * BEEP_DURATION_S), dtype=np.float32) / config.SAMPLE_RATE_HZ
    tone = (0.5 * np.sin(2.0 * np.pi * BEEP_FREQ_HZ * t)).astype(np.float32)
    state = {"pos": 0, "armed": False}
    finished = threading.Event()

    def callback(outdata, frames, time_info, _status) -> None:  # noqa: ANN001
        if not state["armed"]:
            # Some host APIs (e.g. MME) report zeros here; then the offset is just 0.
            dac_delay_s = max(0.0, time_info.outputBufferDacTime - time_info.currentTime)
            tracker.record_beep(time.perf_counter() + dac_delay_s)
            state["armed"] = True
        chunk = tone[state["pos"] : state["pos"] + frames]
        outdata[: len(chunk), 0] = chunk
        outdata[len(chunk) :, 0] = 0.0
        state["pos"] += len(chunk)
        if state["pos"] >= len(tone):
            raise sd.CallbackStop

    with sd.OutputStream(
        samplerate=config.SAMPLE_RATE_HZ,
        channels=1,
        dtype="float32",
        callback=callback,
        finished_callback=finished.set,
    ):
        finished.wait(timeout=BEEP_DURATION_S + 2.0)


def run_beep_schedule(
    tracker: LatencyTracker,
    processor: SignalProcessor,
    predictor: SpeechPredictor,
    stop_event: threading.Event,
    count: int,
) -> None:
    """Play ``count`` beeps once WhisperLive is ready and the noise profile is calibrated.

    Beeping earlier would put the tone into the spectral-subtraction noise estimate,
    which would then suppress 1 kHz for the rest of the session.
    """
    while not stop_event.is_set():
        if predictor.counts["ready"] > 0 and processor.denoiser.is_calibrated:
            break
        stop_event.wait(0.1)

    for _ in range(count):
        if stop_event.wait(BEEP_INTERVAL_S):
            return
        try:
            play_sync_beep(tracker)
        except Exception as exc:  # noqa: BLE001
            print(f"\nBeep playback failed: {exc}", file=sys.stderr, flush=True)
            return


def _summarize(values: list[float]) -> str:
    if not values:
        return "n/a (no samples captured)"
    ordered = sorted(values)
    mean_v = statistics.fmean(ordered)
    p50_v = statistics.median(ordered)
    p95_idx = min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1)
    p95_v = ordered[p95_idx]
    return (
        f"mean={mean_v:6.2f} ms | p50={p50_v:6.2f} ms | "
        f"p95={p95_v:6.2f} ms | min={ordered[0]:6.2f} ms | max={ordered[-1]:6.2f} ms (n={len(ordered)})"
    )


def print_latency_report(tracker: LatencyTracker) -> None:
    """Print theoretical buffer floor and empirical end-to-end latency breakdown."""
    buffer_floor_ms = tracker.pico_frame_ms + tracker.ola_hop_ms + tracker.chunk_ms
    rtf = (tracker.total_dsp_s / tracker.total_audio_s) if tracker.total_audio_s > 0 else 0.0

    print("\n" + "=" * 72)
    print("SYSTEM LATENCY REPORT")
    print("=" * 72)
    print("Theoretical Buffering Floor:")
    print(f"  Pico ADC packet framing:         {tracker.pico_frame_ms:6.2f} ms")
    print(f"  Spectral subtraction OLA hop:    {tracker.ola_hop_ms:6.2f} ms")
    print(f"  AudioSender WebSocket chunking:  {tracker.chunk_ms:6.2f} ms")
    print(f"  Minimum pipeline buffer delay:   {buffer_floor_ms:6.2f} ms")
    print("-" * 72)
    print("Measured Stage Latencies (wall-clock):")
    print(f"  1. DSP compute time:             {_summarize(tracker.dsp_compute_ms)}")
    print(f"  2. USB rx -> DSP complete:       {_summarize(tracker.rx_to_dsp_ms)}")
    print(f"  3. DSP -> WebSocket send:        {_summarize(tracker.dsp_to_send_ms)}")
    print(f"  4. WebSocket send -> Partial:    {_summarize(tracker.send_to_partial_ms)}")
    print("-" * 72)
    print("End-to-End Mouth-to-Terminal Estimates:")
    print(f"  First Partial (TTFW):            {_summarize(tracker.ttfw_ms)}")
    print(f"  Finalized Utterance (Commit):    {_summarize(tracker.commit_latency_ms)}")
    if tracker.acoustic_loop_ms or tracker.beeps_missed:
        print(f"  Speaker DAC -> mic onset (beep): {_summarize(tracker.acoustic_loop_ms)}")
        print(f"    (acoustic + ADC + USB transit; add {tracker.pico_frame_ms:.0f} ms worst-case frame wait)")
        if tracker.beeps_missed:
            print(f"  Beeps not detected:              {tracker.beeps_missed}")
    print(f"  DSP Real-Time Factor (RTF):      {rtf:.5f} (must be < 1.0)")
    print("=" * 72)


def build_parser() -> argparse.ArgumentParser:
    """Build CLI parser extending the Pico-to-text pipeline options with latency controls."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[build_pipeline_parser()],
        add_help=False,
    )
    parser.add_argument(
        "--onset-dbfs",
        type=float,
        default=DEFAULT_ONSET_DBFS,
        help=f"Audio level threshold (dBFS) marking speech onset for E2E timing (default: {DEFAULT_ONSET_DBFS}).",
    )
    parser.add_argument(
        "--beep",
        action="store_true",
        help="Play 1 kHz speaker tones after calibration and time speaker -> mic -> USB arrival.",
    )
    parser.add_argument(
        "--beep-count",
        type=int,
        default=DEFAULT_BEEP_COUNT,
        help=f"Number of beeps to play with --beep, {BEEP_INTERVAL_S} s apart (default: {DEFAULT_BEEP_COUNT}).",
    )
    return parser


def run_latency_benchmark(
    args: argparse.Namespace,
    port: str,
    client_factory=None,  # noqa: ANN001
    listener_factory=None,  # noqa: ANN001
) -> LatencyTracker:
    """Run the instrumented live pipeline and return the populated ``LatencyTracker``."""
    out_path: Path = args.out or config.transcript_path()
    noise_ref = load_noise_wav(args.noise_wav, config.SAMPLE_RATE_HZ) if args.noise_wav else None

    tracker = LatencyTracker(chunk_ms=float(args.chunk_ms), onset_dbfs=args.onset_dbfs)
    raw_packets: TimestampedQueue = TimestampedQueue(maxsize=config.QUEUE_MAXSIZE, tracker=tracker)
    cleaned_batches: queue.Queue[CleanedBatch] = queue.Queue(maxsize=config.QUEUE_MAXSIZE)
    stop_event = threading.Event()

    if listener_factory is not None:
        listener = listener_factory(port, config.SERIAL_BAUD, raw_packets, stop_event)
    else:
        listener = SerialListener(port, config.SERIAL_BAUD, raw_packets, stop_event)

    processor = InstrumentedSignalProcessor(
        tracker=tracker,
        sample_rate_hz=config.SAMPLE_RATE_HZ,
        gain=args.gain,
        strength=args.strength,
        noise_calibration_s=args.noise_calibration,
        noise_reference=noise_ref,
    )
    processor_worker = SignalProcessorWorker(
        input_queue=raw_packets,
        output_queue=cleaned_batches,
        stop_event=stop_event,
        processor=processor,
        framer_stats=listener.stats,
    )

    predictor = InstrumentedSpeechPredictor(
        tracker=tracker,
        host=args.host,
        server_port=args.server_port,
        model=args.model,
        lang=args.lang,
        vad=args.vad,
        fmt=args.format,
        chunk_ms=args.chunk_ms,
        save_wav=args.save_wav,
        client_factory=client_factory,
    )

    print(
        f"Measuring latency on {port} -> signal_processor (strength={args.strength}) -> "
        f"ws://{args.host}:{args.server_port}  (onset={args.onset_dbfs:.1f} dBFS)  (Ctrl+C to stop)",
        flush=True,
    )

    listener.start()
    processor_worker.start()

    beep_thread = None
    if args.beep:
        beep_thread = threading.Thread(
            target=run_beep_schedule,
            args=(tracker, processor, predictor, stop_event, args.beep_count),
            daemon=True,
        )
        beep_thread.start()

    predictor.run_stream(
        cleaned_queue=cleaned_batches,
        stop_event=stop_event,
        seconds=args.seconds,
        listener=listener,
        port=port,
        stats=args.stats,
    )

    stop_event.set()
    listener.join(timeout=config.THREAD_JOIN_TIMEOUT_S)
    processor_worker.join(timeout=config.THREAD_JOIN_TIMEOUT_S)
    if beep_thread is not None:
        beep_thread.join(timeout=config.THREAD_JOIN_TIMEOUT_S)

    transcript = predictor.get_transcript()
    if transcript:
        out_path.write_text(transcript + "\n", encoding="utf-8")
        print(f"\nSaved transcript to {out_path.resolve()}")

    print_latency_report(tracker)
    return tracker


def main() -> int:
    args = build_parser().parse_args()
    port = wait_for_pico_port(args.port)
    run_latency_benchmark(args, port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())