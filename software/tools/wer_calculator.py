"""Generate a 25-word reference sequence, run the Pico-to-text pipeline, and compute WER.

Pipeline flow:
    generate 25-word sequence -> serial_listener -> signal_processor -> speech_predictor -> WER

Start the WhisperLive server first (separate terminal, from the WhisperLive folder):
    python run_server.py --port 9090 --backend faster_whisper

Usage, from the repository root:
    py software/tools/wer_calculator.py                     # generate 25 words, stream Pico, press Ctrl+C to score
    py software/tools/wer_calculator.py --seconds 15        # auto-stop after 15 seconds
    py software/tools/wer_calculator.py --seed 42           # reproducible 25-word sequence
    py software/tools/wer_calculator.py --gain 1.5 --stats  # pass pipeline options directly
"""

from __future__ import annotations

import argparse
import queue
import random
import re
import signal
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from jiwer import process_words

REPO_ROOT = next(
    (p for p in Path(__file__).resolve().parents if (p / "software").is_dir()),
    Path(__file__).resolve().parent,
)
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from software.src import config  # noqa: E402
from software.src.main import build_parser as build_pipeline_parser, wait_for_pico_port  # noqa: E402
from software.src.serial_listener import AudioPacket, SerialListener  # noqa: E402
from software.src.signal_processor import (  # noqa: E402
    CleanedBatch,
    SignalProcessor,
    SignalProcessorWorker,
    load_noise_wav,
)
from software.src.speech_predictor import SpeechPredictor  # noqa: E402

DEFAULT_NUM_WORDS = 25
FINAL_TRANSCRIPT_DRAIN_S = 0.4

SUBJECTS = (
    "the embedded engineer",
    "our acoustic sensor",
    "the wireless microphone",
    "a portable recorder",
    "the signal processor",
    "every research student",
    "the hardware prototype",
    "a quiet laboratory",
    "the audio pipeline",
    "our microcontroller board",
)

VERBS = (
    "captures",
    "filters",
    "streams",
    "measures",
    "processes",
    "evaluates",
    "transmits",
    "records",
    "monitors",
    "verifies",
)

OBJECTS = (
    "clear spoken words",
    "background room noise",
    "live voice packets",
    "clean digital audio",
    "real time speech",
    "subtle vocal patterns",
    "acoustic test signals",
    "steady serial frames",
    "accurate text transcripts",
    "frequency domain data",
)

MODIFIERS = (
    "during every benchmark session",
    "across the serial connection",
    "with minimal latency",
    "inside the testing room",
    "under normal speaking conditions",
    "without dropping any frames",
    "at sixteen kilohertz",
    "before final evaluation",
    "through spectral subtraction",
    "for reliable voice recognition",
)

TAIL_WORDS = (
    "today",
    "clearly",
    "now",
    "accurately",
    "smoothly",
    "steadily",
    "reliably",
    "consistently",
)


def normalize(text: str) -> str:
    """Lowercase text and strip punctuation while preserving apostrophes."""
    cleaned = text.casefold().replace("’", "'")
    return " ".join(re.findall(r"[^\W_]+(?:'[^\W_]+)*", cleaned))


def generate_reference_sequence(num_words: int = DEFAULT_NUM_WORDS, seed: int | None = None) -> str:
    """Generate a natural English word sequence of exact normalized length ``num_words``."""
    if num_words <= 0:
        raise ValueError("num_words must be positive")

    rng = random.Random(seed)
    words: list[str] = []

    while len(words) < num_words:
        clause = (
            f"{rng.choice(SUBJECTS)} {rng.choice(VERBS)} "
            f"{rng.choice(OBJECTS)} {rng.choice(MODIFIERS)}"
        )
        clause_words = clause.split()
        remaining = num_words - len(words)

        if len(clause_words) <= remaining:
            clause_words[-1] = f"{clause_words[-1]}."
            words.extend(clause_words)
        elif remaining >= 4:
            trimmed = clause_words[:remaining]
            trimmed[-1] = f"{trimmed[-1]}."
            words.extend(trimmed)
        else:
            fillers = rng.sample(TAIL_WORDS, k=remaining)
            fillers[-1] = f"{fillers[-1]}."
            words.extend(fillers)

    sequence = " ".join(words)
    sequence = sequence[0].upper() + sequence[1:]
    return sequence


def evaluate(reference: str, hypothesis: str) -> float:
    """Compute and print word alignment and Word Error Rate (WER)."""
    ref = normalize(reference)
    hyp = normalize(hypothesis)
    if not ref:
        raise ValueError("Reference must contain words.")

    display_hyp = " ".join(hypothesis.split())
    result = process_words(ref, hyp)
    print("\nREFERENCE: ", reference)
    print("RECOGNIZED:", display_hyp or "(no speech recognized)")
    print("\nWord alignment:")
    for chunk in result.alignments[0]:
        if chunk.type != "equal":
            expected = " ".join(result.references[0][chunk.ref_start_idx : chunk.ref_end_idx])
            actual = " ".join(result.hypotheses[0][chunk.hyp_start_idx : chunk.hyp_end_idx])
            print(f"  {chunk.type:12} {expected or '—'} -> {actual or '—'}")

    ref_count = len(ref.split())
    print(f"\nReference words: {ref_count}")
    print(f"Substitutions:   {result.substitutions}")
    print(f"Deletions:       {result.deletions}")
    print(f"Insertions:      {result.insertions}")
    print(f"WER:             {100.0 * result.wer:.2f}%")
    return float(result.wer)


class GracefulSpeechPredictor(SpeechPredictor):
    """``SpeechPredictor`` that flushes trailing audio and waits briefly for final text on stop."""

    def __init__(self, drain_s: float = FINAL_TRANSCRIPT_DRAIN_S, **kwargs) -> None:  # noqa: ANN003
        super().__init__(**kwargs)
        self.drain_s = drain_s

    def _create_client(self):  # noqa: ANN202
        raw_client = super()._create_client()
        drain_s = self.drain_s
        orig_exit = raw_client.__exit__

        def draining_exit(exc_type, exc_val, exc_tb):  # noqa: ANN001, ANN202
            if exc_type is None and drain_s > 0:
                time.sleep(drain_s)
            return orig_exit(exc_type, exc_val, exc_tb)

        raw_client.__exit__ = draining_exit
        return raw_client


def run_wer_pipeline(
    args: argparse.Namespace,
    port: str,
    client_factory=None,  # noqa: ANN001
    listener_factory=None,  # noqa: ANN001
) -> tuple[int, str]:
    """Run the Pico-to-text pipeline with graceful Ctrl+C shutdown and transcript flushing."""
    out_path: Path = args.out or Path(f"pico_transcript_{datetime.now():%Y%m%d_%H%M%S}.txt")
    noise_ref = load_noise_wav(args.noise_wav, config.SAMPLE_RATE_HZ) if args.noise_wav else None

    raw_packets: queue.Queue[AudioPacket] = queue.Queue(maxsize=config.QUEUE_MAXSIZE)
    cleaned_batches: queue.Queue[CleanedBatch] = queue.Queue(maxsize=config.QUEUE_MAXSIZE)
    stop_event = threading.Event()

    if listener_factory is not None:
        listener = listener_factory(port, config.SERIAL_BAUD, raw_packets, stop_event)
    else:
        listener = SerialListener(port, config.SERIAL_BAUD, raw_packets, stop_event)

    processor = SignalProcessor(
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

    predictor = GracefulSpeechPredictor(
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

    prev_sigint = signal.getsignal(signal.SIGINT)
    sigint_count = 0

    def handle_sigint(_signum, _frame) -> None:  # noqa: ANN001
        nonlocal sigint_count
        sigint_count += 1
        if sigint_count == 1:
            print("\nStopping capture and finalizing transcript...", flush=True)
            stop_event.set()
        else:
            signal.signal(signal.SIGINT, prev_sigint)
            raise KeyboardInterrupt

    print(
        f"Listening on {port} -> signal_processor (strength={args.strength}) -> "
        f"ws://{args.host}:{args.server_port}  (Press Ctrl+C when finished speaking)",
        flush=True,
    )

    listener.start()
    processor_worker.start()
    signal.signal(signal.SIGINT, handle_sigint)

    try:
        metrics = predictor.run_stream(
            cleaned_queue=cleaned_batches,
            stop_event=stop_event,
            seconds=args.seconds,
            listener=listener,
            port=port,
            stats=args.stats,
        )
    finally:
        stop_event.set()
        signal.signal(signal.SIGINT, prev_sigint)
        listener.join(timeout=config.THREAD_JOIN_TIMEOUT_S)
        processor_worker.join(timeout=config.THREAD_JOIN_TIMEOUT_S)

    transcript = predictor.get_transcript()
    if transcript:
        out_path.write_text(transcript + "\n", encoding="utf-8")
        print(f"Saved transcript to {out_path.resolve()}")
    else:
        print("No transcript text was received from WhisperLive.")

    s = listener.stats
    print(
        f"Streamed {metrics['sent_samples'] / config.SAMPLE_RATE_HZ:.2f} s | "
        f"packets={s.packets} lost={s.frames_lost} crc_err={s.crc_errors}"
    )
    if metrics["total_samples"] == 0:
        return 1, transcript
    return 0, transcript


def build_parser() -> argparse.ArgumentParser:
    """Build CLI parser extending the Pico-to-text pipeline options with WER settings."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[build_pipeline_parser()],
        add_help=False,
    )
    parser.add_argument(
        "--num-words",
        type=int,
        default=DEFAULT_NUM_WORDS,
        help=f"Number of words to generate for the reference sequence (default: {DEFAULT_NUM_WORDS}).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Optional RNG seed for reproducible reference word sequences.",
    )
    parser.add_argument(
        "--no-prompt",
        action="store_true",
        help="Start streaming immediately without waiting for Enter.",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    reference = generate_reference_sequence(num_words=args.num_words, seed=args.seed)

    print("=" * 64)
    print(f"READ THIS {args.num_words}-WORD SEQUENCE:")
    print(reference)
    print("=" * 64)

    try:
        port = wait_for_pico_port(args.port)
        if not args.no_prompt:
            input("\nPress Enter when ready to start (or Ctrl+C to cancel)...")
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled before streaming started.")
        return 0

    exit_code, hypothesis = run_wer_pipeline(args, port)
    evaluate(reference, hypothesis)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())