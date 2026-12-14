# LiveScribe – Software

PC-side software for LiveScribe: it receives audio streamed by the Raspberry Pi Pico over USB, cleans it up, and turns it into live text using [WhisperLive](https://github.com/collabora/WhisperLive).

```
software/
├── README.md
├── requirements.txt
├── src/                        # the live pipeline (see section 3)
│   ├── main.py                 # entry point: wires the stages together
│   ├── config.py               # shared constants (sample rate, frame size, defaults)
│   ├── serial_listener.py      # stage 1: USB packets from the Pico
│   ├── signal_processor.py     # stage 2: DC removal + spectral subtraction
│   └── speech_predictor.py     # stage 3: stream to WhisperLive, print text
└── tools/                      # bring-up, evaluation and offline scripts
    ├── listen_to_pico.py       # record / monitor raw Pico audio
    ├── pico_to_whisperlive.py  # older pipeline without denoising
    ├── latency_calculator.py   # per-stage and end-to-end latency
    ├── wer_calculator.py       # word error rate on a read-aloud test
    └── spectral_subtraction.py # offline denoising of a WAV, with plots
```

### Where to run commands

All commands are for Windows PowerShell. Each command block starts with a comment saying which folder to run it from:

| Comment | Folder |
|---|---|
| `# from: LiveScribe/` | The repository root, the folder that contains `software/`. **All Python scripts in this repo are run from here.** |
| `# from: LiveScribe/software/` | The `software` folder (only used to install packages). |
| `# from: WhisperLive/` | Your WhisperLive clone, outside this repo (for example `C:\dev\WhisperLive`). |

Output files go to fixed folders in the repo, whatever folder you run from:

| Output | Folder |
|---|---|
| Transcripts (`--out`, or the default `pico_transcript_<time>.txt`) | `LiveScribe/outputs/transcripts/` |
| WAVs (`--save-wav`, and `listen_to_pico.py` recordings, default `pico_capture_<time>.wav`) | `LiveScribe/outputs/wav/` |
| Plots from `spectral_subtraction.py` | `LiveScribe/outputs/plots/` |

A plain file name such as `--out talk.txt` or `--save-wav sent.wav` is saved in that folder. A full path, such as `C:\recordings\sent.wav`, is used as given. WAV files under `outputs/` are git-ignored.

---

## 1. Setup

### Python packages

```powershell
# from: LiveScribe/software/
py -m pip install -r requirements.txt
```

This installs everything the pipeline and the tools import, including the `whisper-live` client. `py -m pip` makes sure the packages go into the same Python that `py` runs the scripts with.

### WhisperLive server

The server is a separate program. Keep it **outside this repository** with its own virtual environment. Do not commit it, its virtual environment, or the downloaded models.

One-time install:

```powershell
# from: the folder you want the clone in, e.g. C:\dev
git clone https://github.com/collabora/WhisperLive.git
cd WhisperLive
py -m venv whisper_env
whisper_env\Scripts\activate
py -m pip install whisper-live
```

WhisperLive's README recommends Python 3.12. Python 3.13 also worked in our setup.

Start the server in its own terminal and **leave it open**. In a new terminal, activate the virtual environment first:

```powershell
# from: WhisperLive/
whisper_env\Scripts\activate
python run_server.py --port 9090 --backend faster_whisper
```

| Flag | Meaning |
|---|---|
| `--port 9090` | Port the pipeline connects to. If you change it, pass the same number to our scripts with `--server-port`. |
| `--backend faster_whisper` | Inference engine; use this one. |

Wait for `INFO:websockets.server:server listening on 0.0.0.0:9090` before starting anything else.

- **Do not add `--raw_pcm_input`.** Our client converts int16 audio to float32 before sending. A server in raw-PCM mode would misread that audio as noise and return no text.
- **The first run downloads the model** (about 484 MB for `small`), so the first connection is slow. The server also loads a model for each new connection, so expect a short wait before "ready".
- Warnings about `hf_xet` and symlinks on Windows are harmless.

To check the server works on its own, with the server running, in a second terminal:

```powershell
# from: WhisperLive/   (with whisper_env activated)
python run_client.py --files tests/jfk.wav
```

---

## 2. Running the pipeline

Needs: the WhisperLive server running (above) and the Pico plugged in.

```powershell
# from: LiveScribe/
py software/src/main.py                                # auto-detect the Pico, run until Ctrl+C
py software/src/main.py --seconds 30 --stats           # stop after 30 s, print levels every second
py software/src/main.py --save-wav sent.wav --out talk.txt
```

1. Wait for `WhisperLive ready - speak into the mic.` Stay quiet for the first half second: that audio is used to measure the background noise.
2. Speak. In-progress text appears on a line starting with `…`, finished sentences with `✓`.
3. Press **Ctrl+C**. The transcript is printed and saved to `outputs/transcripts/pico_transcript_<date>_<time>.txt`, followed by link statistics (packets, CRC errors, lost frames).

Basic flags (all optional):

| Flag | Effect |
|---|---|
| `--port COM5` | Serial port (default: auto-detect the Pico, waiting until one is plugged in) |
| `--seconds 30` | Stop automatically after this many seconds (default: run until Ctrl+C) |
| `--out talk.txt` | Transcript file name (saved in `outputs/transcripts/`) |
| `--save-wav sent.wav` | Also save exactly the denoised audio sent to WhisperLive (in `outputs/wav/`) |
| `--stats` | Print level (dBFS) and link stats once per second |
| `--gain 1.5` | Digital gain after DC removal (default 1.0) |
| `--strength 1.0` | Denoising strength; lower if speech sounds thin or watery, higher if hiss remains |
| `--noise-calibration 0.5` | Seconds of startup audio used as the noise profile |
| `--noise-wav noise.wav` | Use a recorded noise clip (16 kHz mono 16-bit) instead of startup calibration |
| `--model base` | Whisper model (`tiny`, `base`, `small`, ...); smaller is faster but less accurate (default `small`) |
| `--vad` | Server-side voice activity detection (off by default) |
| `--host` / `--server-port` | Where the WhisperLive server is (default `localhost` / `9090`) |

Run `py software/src/main.py --help` for the full list. The flags above also work with `latency_calculator.py` and `wer_calculator.py`.

---

## 3. Pipeline

### Overview

```
Pico ADC ─USB─► serial_listener ──queue──► signal_processor ──queue──► speech_predictor ─WebSocket─► WhisperLive
 12-bit,          validate packets,          fill gaps, DC block,        100 ms chunks,                  │
 16 kHz,          resync, count losses       spectral subtraction        print partial/committed text ◄──┘
 20 ms frames
```

Each stage runs in its own thread and hands data to the next through a bounded queue (500 items). If a consumer falls behind, the oldest item is dropped, so latency stays bounded instead of growing.

### `src/serial_listener.py`

Reads the Pico's USB CDC serial port and turns the byte stream into validated `AudioPacket`s.

- **Packet format** (little-endian, must match `firmware/include/packet_protocol.h`):

  | Offset | Size | Field |
  |---|---|---|
  | 0 | 2 | magic `0xAA55` |
  | 2 | 2 | sequence number (wraps at 0xFFFF) |
  | 4 | 2 | payload length in bytes (max 640 = 320 samples) |
  | 6 | N | 12-bit ADC codes stored as uint16 |
  | 6+N | 2 | CRC-16/CCITT-FALSE over header + payload |

- **Resynchronization:** `PacketFramer` searches for the magic word. On a bad length or CRC it skips one byte and searches again, so it recovers from corrupted or partial data without a restart.
- **Loss tracking:** gaps in the sequence number are counted as lost frames. Jumps of 0x8000 or more are treated as a Pico reset, not as losses.
- **Reconnects:** if the Pico is unplugged or the port is busy, the listener retries every second. It sets DTR because the firmware only transmits while a host is connected.

### `src/signal_processor.py`

Turns raw ADC codes into clean 16-bit PCM (`CleanedBatch`), in three steps per packet:

1. **Gap filling:** if frames were lost (up to 50, i.e. 1 s), the same amount of silence is inserted so the audio timeline stays correct.
2. **DC blocker:** a first-order high-pass at 20 Hz, `y[n] = x[n] − x[n−1] + R·y[n−1]`, removes the ADC's mid-rail bias. Samples are then scaled from 12-bit to 16-bit (×16) and multiplied by `--gain`.
3. **Spectral subtraction** (`StreamingSpectralSubtractor`):
   - The first 0.5 s (or `--noise-wav`) gives the average noise power spectrum. Audio passes through unchanged until then.
   - After that, audio is processed in 32 ms frames (512 samples) with 50 % overlap and a square-root Hann window.
   - In each frame, every frequency bin gets gain `√max(1 − strength · noise/power, 0)`. The gain never drops below 0.15, to limit "musical noise", and is smoothed across frames (0.6 previous + 0.4 new).
   - The original phase is kept, and frames are rebuilt by overlap-add. That adds one hop (16 ms) of delay.

### `src/speech_predictor.py`

- `AudioSender` groups cleaned audio into 100 ms chunks (`--chunk-ms`) and sends them over WebSocket with WhisperLive's `StreamingTranscriptionClient`.
- `SpeechPredictor` runs the send loop and prints partial (`…`) and committed (`✓`) text. It keeps the committed lines as the transcript and reports USB disconnects and `--stats`.

### `src/main.py` and `src/config.py`

`main.py` parses the options, waits for the Pico, starts the three stages, and prints the summary and diagnostics on exit. The other scripts reuse its option parser, so pipeline flags work for them too. `config.py` holds every shared constant (sample rate, frame size, denoiser settings, server defaults) so they are only defined once.

---

## 4. Tools

All tools are run from the repository root, like `main.py`. Each one supports `--help`, except `spectral_subtraction.py`.

### `tools/listen_to_pico.py` – bring-up and recording

Records the Pico's audio (DC-blocked, not denoised) to a WAV and prints link and level statistics once per second. Use it to check the analog front end and the USB link. Needs: the Pico plugged in (no server).

```powershell
# from: LiveScribe/
py software/tools/listen_to_pico.py                   # record until Ctrl+C, then play it back
py software/tools/listen_to_pico.py --seconds 5       # 5 s clip
py software/tools/listen_to_pico.py --live --gain 4   # hear it live, 4x louder
py software/tools/listen_to_pico.py --port COM5 --out test.wav
```

| Flag | Effect |
|---|---|
| `--port COM5` | Serial port (default: auto-detect) |
| `--seconds 5` | Stop after this many seconds |
| `--out test.wav` | Output WAV name, saved in `outputs/wav/` (default `pico_capture_<time>.wav`) |
| `--gain 4` | Digital gain after DC removal |
| `--live` | Play the audio in real time |
| `--no-playback` | Don't play the WAV when finished |
| `--raw` | Also save the unprocessed 12-bit ADC codes to a CSV |

### `tools/pico_to_whisperlive.py` – pipeline without denoising

The earlier version of the pipeline: DC blocker only, no spectral subtraction. Use it to check whether denoising helps or hurts. Needs: the server running and the Pico plugged in.

```powershell
# from: LiveScribe/
py software/tools/pico_to_whisperlive.py
py software/tools/pico_to_whisperlive.py --seconds 30 --stats --save-wav raw_sent.wav
```

Flags: the same as `main.py` (section 2) except `--strength`, `--noise-calibration` and `--noise-wav`, which it doesn't have.

### `tools/latency_calculator.py` – latency measurement

Runs the full pipeline with timestamps at every stage and prints a report when stopped. Needs: the server running and the Pico plugged in.

```powershell
# from: LiveScribe/
py software/tools/latency_calculator.py --seconds 30           # talk for 30 s, then get the report
py software/tools/latency_calculator.py --seconds 30 --beep    # also time speaker -> mic
```

| Flag | Effect |
|---|---|
| `--seconds 30` | Stop after this many seconds (or press Ctrl+C) |
| `--onset-dbfs -38` | Level that counts as the start of speech (default −38 dBFS) |
| `--beep` | Play 1 kHz tones after calibration and time how long each takes to reach the mic |
| `--beep-count 5` | Number of beeps with `--beep` (default 5, 1.5 s apart) |
| + all `main.py` flags | e.g. `--gain`, `--strength`, `--model` |

The report contains:

- **Buffering floor:** 20 ms Pico frame + 16 ms overlap-add hop + 100 ms chunk = 136 ms minimum.
- **Stage times:** DSP compute, USB → DSP done, DSP → send, send → the partial that covers that audio.
- **End to end:** speech onset → first partial, and → committed text.
- **DSP real-time factor:** must be below 1.

With `--beep`, point the speaker at the mic and stay quiet during the beeps.

### `tools/wer_calculator.py` – accuracy test

Prints a random 25-word sentence. Press Enter, read it aloud, then press Ctrl+C. It shows the word alignment and the word error rate (substitutions, deletions, insertions). Needs: the server running and the Pico plugged in.

```powershell
# from: LiveScribe/
py software/tools/wer_calculator.py                  # new random sentence
py software/tools/wer_calculator.py --seed 42        # same sentence every run, for comparisons
```

| Flag | Effect |
|---|---|
| `--seed 42` | Fixed sentence, so runs with different settings can be compared |
| `--num-words 25` | Sentence length (default 25) |
| `--no-prompt` | Start streaming immediately instead of waiting for Enter |
| + all `main.py` flags | e.g. `--strength 0.5` to compare denoising settings |

### `tools/spectral_subtraction.py` – offline denoising

Denoises a WAV file with the same algorithm as the live pipeline. It reports the real-time factor and noise attenuation, and saves comparison plots (waveform, spectrum, spectrogram). Needs: nothing but a WAV file.

```powershell
# from: LiveScribe/
py software/tools/spectral_subtraction.py
```

It has no command-line flags. Edit the constants at the top of the file instead:

| Setting | Meaning |
|---|---|
| `INPUT_WAV` | Mono WAV to denoise. Defaults to `software/tools/test_long.wav`, which is not in the repo, so supply your own. |
| `OUTPUT_WAV` / `OUTPUT_PLOT` | Denoised result and plot (default `outputs/wav/output_subtract.wav` and `outputs/plots/output_subtract.png`) |
| `NOISE_START` / `NOISE_DURATION` | Seconds; must cover a speech-free part of the file |
| `STRENGTH` | Denoising strength (try 0.5, 1.0, 1.5) |
| `SHOW_PLOT` | Show and save the plots |

`testing/wav/` has recordings you can point `INPUT_WAV` at. Set `NOISE_START` / `NOISE_DURATION` to match the file you choose.

---

## 5. Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| `could not open port 'COMx': PermissionError(13, 'Access is denied.')` | Another program has the port open (an old script, a serial monitor in VS Code, Arduino IDE, Thonny or PuTTY). Close it, or unplug and replug the Pico. The listener retries every second. |
| `Waiting for Raspberry Pi Pico on USB...` never ends | Plug the Pico in, check the firmware is flashed, or pass `--port COMx`. |
| `ModuleNotFoundError: software` | Run the script from the repository root (`py software/...`). |
| `ModuleNotFoundError` for `numpy`, `serial`, `whisper_live`, ... | Install the packages with `py -m pip install -r requirements.txt` from `LiveScribe/software/`, using the same `py` you run the scripts with. |
| Client error `WinError 10061` (connection refused) | The WhisperLive server is not running. Start it and wait for `server listening on 0.0.0.0:9090`. |
| Connected (`ready`), but no text | Make sure the server was started **without** `--raw_pcm_input`. Record with `--save-wav` and listen. Lower `--gain` if it clips. Try a larger `--model`. |
| Constant static, or clipping when speaking | Check the level with `--stats`: speech should sit around −25 to −15 dBFS with `clip` at 0. Lower `--gain` and check the analog front end. |
| Speech sounds thin or watery, or first words are lost | Lower `--strength`. Make sure nobody spoke during the first 0.5 s (the noise calibration), or use `--noise-wav`. |
