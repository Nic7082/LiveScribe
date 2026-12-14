# LiveScribe

LiveScribe is a real-time speech-to-text system built around a Raspberry Pi Pico (RP2040):

- A microphone and analog front end feed the Pico's ADC, which samples at 16 kHz.
- The Pico streams 20 ms audio packets to a PC over USB.
- A Python pipeline on the PC validates the packets, removes DC offset and background noise (spectral subtraction), and streams the audio to a local [WhisperLive](https://github.com/collabora/WhisperLive) server.
- The PC prints a live transcript.

## Architecture

```text
Microphone ─► preamp + anti-aliasing filter ─► RP2040 ADC (12-bit, 16 kHz)
   ─► ping-pong DMA ─► USB CDC packets (320 samples = 20 ms, CRC-16)
   ─► PC: serial_listener ─► signal_processor (DC block + spectral subtraction)
   ─► speech_predictor ─► WhisperLive server ─► live transcript
```

- **Hardware:** a MAX4466 microphone module, then a second-order band-pass filter (about 95 Hz to 3.6 kHz) centred at 1.65 V for the ADC.
- **Firmware:** two chained DMA channels fill two 320-sample buffers in turn, so sampling never pauses. Each full buffer is sent as one packet: magic word, sequence number, length, samples and CRC, all little-endian.
- **Software:** three threads connected by queues. The listener validates packets and counts lost frames. The processor cleans the audio. The predictor streams 100 ms chunks to WhisperLive and prints partial and final text.

## Repository layout

| Folder | Contents |
|---|---|
| [`firmware/`](firmware/README.md) | Pico SDK firmware: ADC/DMA driver, packet protocol, USB streaming |
| [`software/`](software/README.md) | Python pipeline (`src/`) and tools for recording, latency and word-error-rate tests (`tools/`) |
| [`hardware/`](hardware/README.md) | Analog front end: the final KiCad project, PCB and Gerbers (`libraries/Filter_simulation/`), and filter design scripts (`scripts/`) |
| `Signals_Project/` | Earlier KiCad project (its PCB is empty) with a reference copy of the final schematic (`Final Schematic/`) |
| `testing/` | Recorded test audio (`wav/`: laptop, raw Pico and denoised samples) and transcripts |
| `outputs/transcripts/` | Transcripts saved by the pipeline and tools |
| `outputs/wav/`, `outputs/plots/` | Recordings (`listen_to_pico.py`, `--save-wav`) and denoising plots. WAVs here are git-ignored. |
| `data/`, `configs/` | Placeholders for local data |

## Quick start

All commands are for Windows PowerShell. Each block says which folder to run it from.

### 1. Flash the firmware

Install the Raspberry Pi Pico C/C++ SDK and its ARM toolchain, and set `PICO_SDK_PATH` to the SDK folder. Then build:

```sh
# from: LiveScribe/firmware/
mkdir build
cd build
cmake ..
make
```

Hold **BOOTSEL** while plugging in the Pico, then copy `build/livescribe_fw.uf2` to the drive that appears. See [`firmware/README.md`](firmware/README.md) for details.

### 2. Install the Python packages

```powershell
# from: LiveScribe/software/
py -m pip install -r requirements.txt
```

### 3. Start the WhisperLive server

This only needs to be set up once. Follow the steps in [`software/README.md`](software/README.md#whisperlive-server), which install it outside this repository. Then, in its own terminal:

```powershell
# from: WhisperLive/   (your clone, with whisper_env activated)
python run_server.py --port 9090 --backend faster_whisper
```

Wait for `server listening on 0.0.0.0:9090`. Don't add `--raw_pcm_input`.

### 4. Run LiveScribe

With the Pico plugged in, in a second terminal:

```powershell
# from: LiveScribe/
py software/src/main.py
```

Stay quiet for the first half second while it measures the background noise, then speak. Press **Ctrl+C** to stop. The transcript is saved to `outputs/transcripts/pico_transcript_<date>_<time>.txt`.

Useful flags:

| Flag | Effect |
|---|---|
| `--seconds 30` | Stop automatically |
| `--stats` | Print the audio level and USB link health every second |
| `--gain 1.5` | Digital gain |
| `--strength 1.0` | Denoising strength |
| `--model base` | Smaller/faster or larger/more accurate Whisper model |
| `--save-wav sent.wav` | Save the audio sent to WhisperLive |

See [`software/README.md`](software/README.md) for all flags, the other tools and troubleshooting.

## Evaluation

Both tools need the server running and the Pico plugged in:

```powershell
# from: LiveScribe/
py software/tools/latency_calculator.py --seconds 30 --beep   # per-stage and end-to-end latency
py software/tools/wer_calculator.py --seed 42                 # read a 25-word sentence, get the word error rate
```

To check the hardware without the server, record the Pico's audio to a WAV:

```powershell
# from: LiveScribe/
py software/tools/listen_to_pico.py --seconds 5
```

## Team roles

1. **Embedded firmware:** ADC sampling, DMA buffering, USB CDC transport and packet framing.
2. **Hardware design:** microphone preamplifier, anti-aliasing filter, schematic, PCB and BOM.
3. **Signal processing:** packet ingestion, DC removal and spectral-subtraction denoising.
4. **Speech recognition and integration:** WhisperLive streaming, latency and accuracy testing, end-to-end integration.
