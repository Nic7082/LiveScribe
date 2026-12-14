"""Shared configuration and constants for the live Pico transcription pipeline.

Centralizes constants shared across:
    - ``serial_listener.py``
    - ``signal_processor.py``
    - ``speech_predictor.py``
    - ``main.py``
    - ``pico_to_whisperlive.py``
    - ``spectral_subtraction.py``
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

# Output locations (fixed relative to the repo, so they do not depend on the working directory)
REPO_ROOT = Path(__file__).resolve().parents[2]  # software/src/config.py -> LiveScribe/
OUTPUTS_DIR = REPO_ROOT / "outputs"
TRANSCRIPTS_DIR = OUTPUTS_DIR / "transcripts"
WAV_DIR = OUTPUTS_DIR / "wav"


def _output_path(folder: Path, name: str | Path | None, default_stem: str, suffix: str) -> Path:
    """Place a relative or missing name inside ``folder``; keep absolute paths as given."""
    if name is None:
        path = folder / f"{default_stem}_{datetime.now():%Y%m%d_%H%M%S}{suffix}"
    else:
        path = Path(name)
        if not path.is_absolute():
            path = folder / path
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def transcript_path(name: str | Path | None = None) -> Path:
    """Transcript file in ``outputs/transcripts/`` (timestamped when ``name`` is None).

    Also usable as an argparse ``type=`` so ``--out talk.txt`` lands in the same folder.
    """
    return _output_path(TRANSCRIPTS_DIR, name, "pico_transcript", ".txt")


def wav_path(name: str | Path | None = None, default_stem: str = "pico_capture") -> Path:
    """WAV file in ``outputs/wav/`` (timestamped when ``name`` is None).

    Also usable as an argparse ``type=`` so ``--save-wav sent.wav`` lands in the same folder.
    """
    return _output_path(WAV_DIR, name, default_stem, ".wav")


# Audio & framing
SAMPLE_RATE_HZ = 16_000
FRAME_SIZE_SAMPLES = 320  # 20 ms at 16 kHz
MAX_SILENCE_FILL_FRAMES = 50  # up to 1.0 s of dropped-frame silence padding

WAV_CHANNELS = 1
WAV_SAMPLE_WIDTH_BYTES = 2  # 16-bit signed PCM

PCM_INT16_MIN = -32768.0
PCM_INT16_MAX = 32767.0
PCM_INT16_MAX_ABS = 32768.0

# USB serial & packet protocol
SERIAL_BAUD = 921600  # USB CDC ignores baud rate, kept for serial.Serial API compatibility
PICO_USB_VID = 0x2E8A  # Raspberry Pi (Pico / RP2040 / RP2350)

PACKET_MAGIC = 0xAA55
MAX_PAYLOAD_BYTES = FRAME_SIZE_SAMPLES * WAV_SAMPLE_WIDTH_BYTES  # 640 bytes

PORT_POLL_INTERVAL_S = 0.25
RECONNECT_DELAY_S = 1.0

ADC_FULL_SCALE = 4095  # 12-bit ADC
ADC_TO_INT16 = 16  # 12-bit -> 16-bit scaling

# Conditioning & spectral subtraction
DEFAULT_GAIN = 1.0
DC_BLOCKER_CUTOFF_HZ = 20.0

DEFAULT_SPECTRAL_STRENGTH = 1.0
DEFAULT_NOISE_CALIBRATION_S = 0.5

SPECTRAL_FRAME_HALF_S = 0.016  # 32 ms analysis window (512 samples at 16 kHz) with 50% overlap
SPECTRAL_FLOOR_GAIN = 0.15
GAIN_SMOOTHING_PREV = 0.6
GAIN_SMOOTHING_CURR = 0.4
POWER_EPSILON = 1e-12

# WhisperLive client defaults
DEFAULT_WHISPER_HOST = "localhost"
DEFAULT_WHISPER_PORT = 9090
DEFAULT_WHISPER_MODEL = "small"
DEFAULT_WHISPER_LANG = "en"
DEFAULT_USE_VAD = False

DEFAULT_PCM_FORMAT = "int16"
SUPPORTED_PCM_FORMATS = ("float32", "int16")
DEFAULT_CHUNK_MS = 100

# Queues, timers & threading
QUEUE_MAXSIZE = 500
CONSUMER_QUEUE_TIMEOUT_S = 0.2
WORKER_QUEUE_TIMEOUT_S = 0.1
STATS_REPORT_INTERVAL_S = 1.0
THREAD_JOIN_TIMEOUT_S = 1.0