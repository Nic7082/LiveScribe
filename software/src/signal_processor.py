"""Real-time audio signal conditioning and spectral-subtraction denoising.

Pipeline layer:
    serial_listener -> signal_processor -> speech_predictor -> terminal

Consumes raw ``AudioPacket`` batches produced by ``SerialListener``, fills short
frame gaps with silence, removes DC offset with ``DCBlocker``, and denoises the
stream using power spectral subtraction (32 ms frames, 50% overlap-add, phase
preservation) adapted from ``spectral_subtraction.py`` without any plotting.
"""

from __future__ import annotations

import queue
import sys
import threading
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from scipy.fft import irfft, rfft

REPO_ROOT = next(
    (p for p in Path(__file__).resolve().parents if (p / "software").is_dir()),
    Path(__file__).resolve().parent,
)
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from software.src import config  # noqa: E402
from software.src.serial_listener import AudioPacket, FramerStats  # noqa: E402
from software.tools.listen_to_pico import DCBlocker  # noqa: E402


@dataclass(frozen=True)
class CleanedBatch:
    """One cleaned audio batch emitted by ``SignalProcessor``."""

    samples: np.ndarray  # 1D int16 mono PCM array
    pcm_bytes: bytes
    sample_rate: int = config.SAMPLE_RATE_HZ
    clipped: int = 0
    noise_calibrated: bool = True


def spectral_subtraction(
    x: np.ndarray,
    sr: int,
    noise: np.ndarray,
    strength: float = config.DEFAULT_SPECTRAL_STRENGTH,
) -> np.ndarray:
    """Denoise a 1D float32 audio array via power spectral subtraction.

    Uses 32 ms frames with 50% overlap, a square-root Hann window, smoothed gain
    with a spectral floor, and original phase preservation.
    """
    if strength < 0:
        raise ValueError("Strength must be nonnegative")

    n = 2 * max(2, round(sr * config.SPECTRAL_FRAME_HALF_S))
    hop = n // 2
    window = np.sqrt(np.hanning(n + 1)[:-1]).astype(np.float32)

    if len(noise) < n:
        raise ValueError("Noise reference must contain at least 32 ms")

    noise_power = np.mean(
        [np.abs(rfft(noise[i : i + n] * window)) ** 2 for i in range(0, len(noise) - n + 1, hop)],
        axis=0,
    )

    padded = np.pad(x.astype(np.float32, copy=False), (hop, n + (-len(x) % hop)))
    out = np.zeros_like(padded)
    previous = np.ones_like(noise_power)

    for i in range(0, len(padded) - n + 1, hop):
        spectrum = rfft(padded[i : i + n] * window)
        power = np.abs(spectrum) ** 2
        ratio = np.maximum(1.0 - strength * noise_power / (power + config.POWER_EPSILON), 0.0)
        gain = np.sqrt(ratio)
        gain = np.maximum(gain, config.SPECTRAL_FLOOR_GAIN)
        gain = config.GAIN_SMOOTHING_PREV * previous + config.GAIN_SMOOTHING_CURR * gain
        previous = gain
        out[i : i + n] += irfft(spectrum * gain, n=n) * window

    return out[hop : hop + len(x)]


def load_noise_wav(wav_path: str | Path, expected_sr: int = config.SAMPLE_RATE_HZ) -> np.ndarray:
    """Load a mono 16-bit PCM WAV file as normalized float32 noise samples."""
    with wave.open(str(wav_path), "rb") as wf:
        if wf.getsampwidth() != config.WAV_SAMPLE_WIDTH_BYTES:
            raise ValueError(f"Expected 16-bit PCM WAV for noise reference, got {wf.getsampwidth() * 8}-bit")
        if wf.getframerate() != expected_sr:
            raise ValueError(f"Expected {expected_sr} Hz noise WAV, got {wf.getframerate()} Hz")
        channels = wf.getnchannels()
        raw = (
            np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32)
            / config.PCM_INT16_MAX_ABS
        )
        if channels > 1:
            raw = raw.reshape(-1, channels).mean(axis=1)
    return raw


class StreamingSpectralSubtractor:
    """Stateful streaming spectral subtractor for real-time packet batches.

    Maintains a 32 ms analysis window with 50% overlap-add state and smoothed
    spectral gain across consecutive audio chunks so packet boundaries remain
    phase-coherent and click-free.
    """

    def __init__(
        self,
        sample_rate_hz: int = config.SAMPLE_RATE_HZ,
        strength: float = config.DEFAULT_SPECTRAL_STRENGTH,
        noise_calibration_s: float = config.DEFAULT_NOISE_CALIBRATION_S,
        noise_reference: np.ndarray | None = None,
    ) -> None:
        if strength < 0:
            raise ValueError("Strength must be nonnegative")

        self.sample_rate_hz = sample_rate_hz
        self.strength = float(strength)
        self.frame_len = 2 * max(2, round(sample_rate_hz * config.SPECTRAL_FRAME_HALF_S))
        self.hop = self.frame_len // 2
        self.window = np.sqrt(np.hanning(self.frame_len + 1)[:-1]).astype(np.float32)

        self._calibration_samples = max(self.frame_len, round(noise_calibration_s * sample_rate_hz))
        self._noise_buf = np.empty(0, dtype=np.float32)
        self._noise_power: np.ndarray | None = None
        self._previous_gain: np.ndarray | None = None

        self._in_buf = np.empty(0, dtype=np.float32)
        self._ola_buf = np.zeros(self.hop, dtype=np.float32)

        if noise_reference is not None:
            self.set_noise_profile(noise_reference)

    @property
    def is_calibrated(self) -> bool:
        """Whether the background noise power spectrum has been estimated."""
        return self._noise_power is not None

    def set_noise_profile(self, noise: np.ndarray) -> None:
        """Estimate the stationary noise power spectrum from a float32 reference."""
        noise_f32 = np.asarray(noise, dtype=np.float32).ravel()
        if len(noise_f32) < self.frame_len:
            raise ValueError(f"Noise reference must contain at least {self.frame_len} samples (32 ms)")

        frames = [
            np.abs(rfft(noise_f32[i : i + self.frame_len] * self.window)) ** 2
            for i in range(0, len(noise_f32) - self.frame_len + 1, self.hop)
        ]
        self._noise_power = np.mean(frames, axis=0).astype(np.float32)
        if self._previous_gain is None:
            self._previous_gain = np.ones_like(self._noise_power)

    def process(self, samples: np.ndarray) -> np.ndarray:
        """Denoise a chunk of float32 samples in [-1.0, 1.0]."""
        chunk = np.asarray(samples, dtype=np.float32).ravel()
        if chunk.size == 0:
            return np.empty(0, dtype=np.float32)

        if not self.is_calibrated:
            self._noise_buf = np.concatenate((self._noise_buf, chunk))
            if len(self._noise_buf) >= self._calibration_samples:
                self.set_noise_profile(self._noise_buf[: self._calibration_samples])
                tail = self._noise_buf[-self.hop :]
                self._in_buf = tail.copy()
                self._ola_buf = np.zeros(self.hop, dtype=np.float32)
                self._noise_buf = np.empty(0, dtype=np.float32)
            else:
                return chunk

        assert self._noise_power is not None
        assert self._previous_gain is not None

        self._in_buf = np.concatenate((self._in_buf, chunk))
        out_chunks: list[np.ndarray] = []

        while len(self._in_buf) >= self.frame_len:
            frame = self._in_buf[: self.frame_len]
            spectrum = rfft(frame * self.window)
            power = np.abs(spectrum) ** 2

            ratio = np.maximum(1.0 - self.strength * self._noise_power / (power + config.POWER_EPSILON), 0.0)
            gain = np.sqrt(ratio)
            gain = np.maximum(gain, config.SPECTRAL_FLOOR_GAIN)
            gain = config.GAIN_SMOOTHING_PREV * self._previous_gain + config.GAIN_SMOOTHING_CURR * gain
            self._previous_gain = gain

            synth = irfft(spectrum * gain, n=self.frame_len) * self.window
            out_hop = self._ola_buf + synth[: self.hop]
            self._ola_buf = synth[self.hop :].copy()
            out_chunks.append(out_hop)

            self._in_buf = self._in_buf[self.hop :]

        if not out_chunks:
            return np.empty(0, dtype=np.float32)
        return np.concatenate(out_chunks)

    def flush(self) -> np.ndarray:
        """Flush any remaining buffered samples at the end of a stream."""
        if not self.is_calibrated or len(self._in_buf) == 0:
            rem = self._in_buf
            self._in_buf = np.empty(0, dtype=np.float32)
            return rem

        pad_len = self.frame_len - len(self._in_buf)
        padded = np.pad(self._in_buf, (0, pad_len))
        flushed = self.process(padded)
        self._in_buf = np.empty(0, dtype=np.float32)
        return flushed


class SignalProcessor:
    """Conditions and denoises ``AudioPacket`` batches from ``SerialListener``."""

    def __init__(
        self,
        sample_rate_hz: int = config.SAMPLE_RATE_HZ,
        gain: float = config.DEFAULT_GAIN,
        strength: float = config.DEFAULT_SPECTRAL_STRENGTH,
        noise_calibration_s: float = config.DEFAULT_NOISE_CALIBRATION_S,
        noise_reference: np.ndarray | None = None,
    ) -> None:
        self.sample_rate_hz = sample_rate_hz
        self.gain = float(gain)
        self.dc_blocker = DCBlocker(sample_rate_hz)
        self.denoiser = StreamingSpectralSubtractor(
            sample_rate_hz=sample_rate_hz,
            strength=strength,
            noise_calibration_s=noise_calibration_s,
            noise_reference=noise_reference,
        )
        self._last_lost_frames = 0
        self._has_received_audio = False

    def process_packet(
        self,
        packet: AudioPacket,
        framer_stats: FramerStats | None = None,
    ) -> CleanedBatch | None:
        """Clean one ``AudioPacket`` (silence fill -> DC block -> spectral subtraction)."""
        silence_samples = 0
        if framer_stats is not None:
            lost = framer_stats.frames_lost - self._last_lost_frames
            self._last_lost_frames = framer_stats.frames_lost
            if 0 < lost <= config.MAX_SILENCE_FILL_FRAMES and self._has_received_audio:
                silence_samples = config.FRAME_SIZE_SAMPLES * lost

        raw_pcm, clipped = self.dc_blocker.process(packet.samples, self.gain)
        pcm_int16 = np.asarray(raw_pcm, dtype=np.int16)
        self._has_received_audio = True

        if silence_samples > 0:
            pcm_int16 = np.concatenate((np.zeros(silence_samples, dtype=np.int16), pcm_int16))

        float_audio = pcm_int16.astype(np.float32) / config.PCM_INT16_MAX_ABS
        denoised = self.denoiser.process(float_audio)
        if denoised.size == 0:
            return None

        cleaned_int16 = np.clip(
            np.round(denoised * config.PCM_INT16_MAX_ABS), config.PCM_INT16_MIN, config.PCM_INT16_MAX
        ).astype(np.int16)
        return CleanedBatch(
            samples=cleaned_int16,
            pcm_bytes=cleaned_int16.tobytes(),
            sample_rate=self.sample_rate_hz,
            clipped=clipped,
            noise_calibrated=self.denoiser.is_calibrated,
        )

    def flush(self) -> CleanedBatch | None:
        """Flush trailing buffered samples at stream shutdown."""
        denoised = self.denoiser.flush()
        if denoised.size == 0:
            return None
        cleaned_int16 = np.clip(
            np.round(denoised * config.PCM_INT16_MAX_ABS), config.PCM_INT16_MIN, config.PCM_INT16_MAX
        ).astype(np.int16)
        return CleanedBatch(
            samples=cleaned_int16,
            pcm_bytes=cleaned_int16.tobytes(),
            sample_rate=self.sample_rate_hz,
            clipped=0,
            noise_calibrated=self.denoiser.is_calibrated,
        )


class SignalProcessorWorker(threading.Thread):
    """Background worker bridging ``SerialListener`` queue -> ``SpeechPredictor`` queue."""

    def __init__(
        self,
        input_queue: queue.Queue[AudioPacket],
        output_queue: queue.Queue[CleanedBatch],
        stop_event: threading.Event,
        processor: SignalProcessor | None = None,
        framer_stats: FramerStats | None = None,
    ) -> None:
        super().__init__(name="livescribe-signal-processor", daemon=True)
        self.input_queue = input_queue
        self.output_queue = output_queue
        self.stop_event = stop_event
        self.processor = processor or SignalProcessor()
        self.framer_stats = framer_stats
        self.batches_dropped = 0

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                packet = self.input_queue.get(timeout=config.WORKER_QUEUE_TIMEOUT_S)
            except queue.Empty:
                continue

            cleaned = self.processor.process_packet(packet, self.framer_stats)
            if cleaned is not None:
                self._publish(cleaned)

        flushed = self.processor.flush()
        if flushed is not None:
            self._publish(flushed)

    def _publish(self, batch: CleanedBatch) -> None:
        try:
            self.output_queue.put_nowait(batch)
        except queue.Full:
            try:
                self.output_queue.get_nowait()
                self.batches_dropped += 1
            except queue.Empty:
                pass
            self.output_queue.put_nowait(batch)