"""Entry point integrating serial_listener, signal_processor, and speech_predictor.

Pipeline architecture:
    serial_listener -> signal_processor -> speech_predictor -> terminal

Continuously listens to the Raspberry Pi Pico USB CDC serial port via
``SerialListener``, cleans and denoises incoming audio batches via
``SignalProcessor`` / ``SignalProcessorWorker`` (DC blocking + spectral
subtraction), and streams the conditioned audio to a WhisperLive server via
``SpeechPredictor`` with live transcription output in the terminal.

Start the WhisperLive server first (separate terminal, from the WhisperLive folder):
    python run_server.py --port 9090 --backend faster_whisper

Do NOT start the server with --raw_pcm_input. StreamingTranscriptionClient converts
int16 to float32 itself before sending, and a server in raw-PCM mode would then
misread those float32 bytes as int16 (garbage audio, so no text comes back).

Usage:
    python main.py                        # auto-detect Pico and stream continuously
    python main.py --gain 1.5 --stats     # apply digital gain and print link/level stats
    python main.py --strength 1.0         # spectral subtraction denoising strength
    python main.py --save-wav sent.wav    # save denoised audio sent to WhisperLive
    python main.py --out talk.txt         # specify output transcript path

Press Ctrl+C to stop. The full transcript is printed and saved to a text file.
"""

from __future__ import annotations

import argparse
import queue
import sys
import threading
import time
from pathlib import Path

REPO_ROOT = next(
    (p for p in Path(__file__).resolve().parents if (p / "software").is_dir()),
    Path(__file__).resolve().parent,
)
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from software.src import config  # noqa: E402
from software.src.serial_listener import AudioPacket, SerialListener, find_pico_port  # noqa: E402
from software.src.signal_processor import CleanedBatch, SignalProcessor, SignalProcessorWorker, load_noise_wav  # noqa: E402
from software.src.speech_predictor import SpeechPredictor  # noqa: E402


def wait_for_pico_port(explicit_port: str | None) -> str:
    """Resolve an explicit serial port or continuously poll until a Pico connects."""
    if explicit_port:
        return explicit_port

    port = find_pico_port()
    if port:
        return port

    print("Waiting for Raspberry Pi Pico on USB... (Ctrl+C to stop)", flush=True)
    while True:
        port = find_pico_port()
        if port:
            return port
        time.sleep(config.PORT_POLL_INTERVAL_S)


def build_parser() -> argparse.ArgumentParser:
    """Build CLI parser matching pico_to_whisperlive.py plus denoiser options."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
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
        help="Also save exactly the denoised audio sent to WhisperLive, in outputs/wav/ "
        "unless an absolute path (for debugging).",
    )
    parser.add_argument("--gain", type=float, default=config.DEFAULT_GAIN, help="Digital gain applied after DC removal.")
    parser.add_argument(
        "--strength",
        type=float,
        default=config.DEFAULT_SPECTRAL_STRENGTH,
        help="Spectral subtraction denoising strength (default: 1.0).",
    )
    parser.add_argument(
        "--noise-calibration",
        type=float,
        default=config.DEFAULT_NOISE_CALIBRATION_S,
        help="Seconds of initial audio used to estimate background noise (default: 0.5).",
    )
    parser.add_argument(
        "--noise-wav",
        type=Path,
        help="Optional 16 kHz mono 16-bit WAV file to use as the noise reference.",
    )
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


def run_pipeline(
    args: argparse.Namespace,
    port: str,
    client_factory=None,  # noqa: ANN001
    listener_factory=None,  # noqa: ANN001
) -> int:
    """Wire and run serial_listener -> signal_processor -> speech_predictor -> terminal."""
    out_path: Path = args.out or config.transcript_path()
    noise_ref = load_noise_wav(args.noise_wav, config.SAMPLE_RATE_HZ) if args.noise_wav else None

    raw_packets: queue.Queue[AudioPacket] = queue.Queue(maxsize=config.QUEUE_MAXSIZE)
    cleaned_batches: queue.Queue[CleanedBatch] = queue.Queue(maxsize=config.QUEUE_MAXSIZE)
    stop_event = threading.Event()

    # 1. serial_listener: continuously captures validated USB CDC audio frames
    if listener_factory is not None:
        listener = listener_factory(port, config.SERIAL_BAUD, raw_packets, stop_event)
    else:
        listener = SerialListener(port, config.SERIAL_BAUD, raw_packets, stop_event)

    # 2. signal_processor: removes DC offset and applies spectral subtraction denoising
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

    # 3. speech_predictor -> terminal: streams cleaned batches to WhisperLive & prints output
    predictor = SpeechPredictor(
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
        f"Listening on {port} -> signal_processor (strength={args.strength}) -> "
        f"ws://{args.host}:{args.server_port}  "
        f"(format={args.format}, vad={'on' if args.vad else 'off'}, gain={args.gain})  (Ctrl+C to stop)",
        flush=True,
    )

    listener.start()
    processor_worker.start()

    try:
        metrics = predictor.run_stream(
            cleaned_queue=cleaned_batches,
            stop_event=stop_event,
            seconds=args.seconds,
            listener=listener,
            port=port,
            stats=args.stats,
        )
    except KeyboardInterrupt:
        metrics = {"total_samples": 0, "sent_samples": 0, "disconnects": 0}
    finally:
        stop_event.set()
        listener.join(timeout=config.THREAD_JOIN_TIMEOUT_S)
        processor_worker.join(timeout=config.THREAD_JOIN_TIMEOUT_S)

    transcript = predictor.get_transcript()
    if transcript:
        out_path.write_text(transcript + "\n", encoding="utf-8")
        print("\n----- Transcript -----")
        print(transcript)
        print(f"----------------------\nSaved to {out_path.resolve()}")
    else:
        print("\nNo transcript text was received from WhisperLive.")

    s = listener.stats
    print(f"\nStreamed {metrics['sent_samples'] / config.SAMPLE_RATE_HZ:.2f} s of audio ({args.format}).")
    print(
        f"WhisperLive events: ready={predictor.counts['ready']} "
        f"partial={predictor.counts['partial']} committed={predictor.counts['committed']}"
    )
    print(
        f"Packets ok={s.packets}  crc_errors={s.crc_errors}  frames_lost={s.frames_lost}  "
        f"bytes_discarded={s.bytes_discarded}  usb_disconnects={metrics['disconnects']}"
    )
    if args.save_wav:
        print(f"Audio sent to the server saved to {args.save_wav.resolve()}")

    if metrics["total_samples"] == 0:
        print("No audio received. Check that the firmware is flashed and nothing else has the port open.")
        return 1
    if predictor.counts["ready"] == 0:
        print("The server never reported ready: check that run_server.py is running and the host/port match.")
    elif predictor.counts["partial"] + predictor.counts["committed"] == 0:
        print(
            "Connected but no text came back. Make sure the server was started WITHOUT "
            "--raw_pcm_input (it would misread the audio), and check that --save-wav sounds right."
        )
    return 0


def main() -> int:
    args = build_parser().parse_args()
    try:
        port = wait_for_pico_port(args.port)
    except KeyboardInterrupt:
        return 0
    return run_pipeline(args, port)


if __name__ == "__main__":
    raise SystemExit(main())