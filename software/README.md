# LiveScribe – Software

Needed Edits to the ReadME
Add the actual pipeline files to the file directory and explanations
Cut down on the details for the test script


PC-side software for LiveScribe: it receives audio streamed by the Raspberry Pi Pico over USB, and turns it into recordings and live text using [WhisperLive](https://github.com/collabora/WhisperLive).

```
software/
├── README.md
├── src/                     # pipeline modules (see "Pipeline" below)
│   └── serial_listener.py
└── tools/                   # runnable scripts
    ├── listen_to_pico.py
    └── pico_to_whisperlive.py
```

> All commands below are for Windows PowerShell and are run from the **repository root** (the folder that contains `software/`), unless stated otherwise.

---

## 1. Setup

### Python packages (for the tools in this repo)

```powershell
pip install requirements.txt     # optional, only for `listen_to_pico.py --live`
```

`whisper-live` is needed here because `pico_to_whisperlive.py` imports its client (`StreamingTranscriptionClient`). Install it in the same Python environment you use to run the scripts.

### WhisperLive server

The server is a separate program. Keep it **outside this repository** (for example `C:\dev\WhisperLive`) with its own virtual environment. Do not commit it, its virtual environment, or the downloaded models.

```powershell
git clone https://github.com/collabora/WhisperLive.git
cd WhisperLive
python -m venv whisper_env
whisper_env\Scripts\activate
pip install whisper-live
```

WhisperLive's README recommends Python 3.12. Python 3.13 also worked in our setup.

Start the server and **leave that terminal open** while you use the client:

```powershell
python run_server.py --port 9090 --backend faster_whisper
```

Wait for this line before starting the client:

```
INFO:websockets.server:server listening on 0.0.0.0:9090
```

Notes:

- **Do not start the server with `--raw_pcm_input`.** `StreamingTranscriptionClient` converts int16 audio to float32 before sending it. A server in raw-PCM mode reads every frame as int16, so it would misread that audio as noise and return no text.
- **First run downloads the model** (about 484 MB for `small`) from Hugging Face, so the first connection takes a while. Later runs use the cached copy.
- The server loads a model for each new client connection, so expect a short wait before the client reports "ready".
- Warnings about `hf_xet` and symlinks on Windows are harmless. `pip install hf_xet` speeds up downloads.

### Check the server on its own

Before involving the Pico, confirm the server works. In the WhisperLive folder (with the server running in another terminal):

```powershell
python run_client.py --files tests/jfk.wav
```

You can also transcribe a WAV recorded from the Pico (see `listen_to_pico.py`) the same way:

```powershell
python run_client.py --files C:\path\to\pico_capture.wav
```

### WhisperLive client (live from the Pico)

The client is `software/tools/pico_to_whisperlive.py`. With the server running and the Pico plugged in:

```powershell
py software/tools/pico_to_whisperlive.py --save-wav sent.wav
```

1. Wait for `WhisperLive ready - speak into the mic.`
2. Speak. In-progress text appears on a line starting with `…`, and finished sentences are printed with `✓`.
3. Press **Ctrl+C** to stop. The full transcript is printed and saved to `pico_transcript_<date>_<time>.txt` in the folder you ran the command from.

The exit summary also shows how much audio was streamed and how many text events came back from WhisperLive (`WhisperLive events: ready=… partial=… committed=…`). If `partial` and `committed` are both 0, no text came back.

---

## 2. Tools

Both tools read the Pico's USB audio through `SerialListener` and share the same signal path: **12-bit ADC codes → DC blocker (20 Hz high-pass) → 16-bit PCM, 16 kHz, mono**.

### `tools/listen_to_pico.py` – bring-up and recording

Records the Pico's audio to a WAV file and prints link and signal statistics once per second (sample rate, ADC min/mean/max, level in dBFS, CRC errors, lost frames, clipping). Use it to check the analog front end and the ADC/DMA/USB path, and to record test clips.

```powershell
py software/tools/listen_to_pico.py                  # record until Ctrl+C, then play back
py software/tools/listen_to_pico.py --seconds 5      # 5 s clip
py software/tools/listen_to_pico.py --live --gain 4  # hear it live, 4x louder
py software/tools/listen_to_pico.py --port COM5 --out test.wav
```

Other options: `--raw` saves the unprocessed ADC codes to a CSV, `--no-playback` skips the playback at the end.

### `tools/pico_to_whisperlive.py` – live speech-to-text

Streams the same processed audio to a running WhisperLive server and prints the transcript as you speak. When you stop, it saves the transcript to a text file.

```powershell
py software/tools/pico_to_whisperlive.py                    # auto-detect the Pico
py software/tools/pico_to_whisperlive.py --stats            # also print level/link stats
py software/tools/pico_to_whisperlive.py --save-wav sent.wav  # keep exactly what was sent
py software/tools/pico_to_whisperlive.py --out talk.txt     # choose the transcript file
py software/tools/pico_to_whisperlive.py --model base --lang en --gain 1
```

Useful options: `--port` (serial port), `--host` / `--server-port` (WhisperLive server), `--model` (`tiny`, `base`, `small`, ...), `--gain`, `--vad` (turn on server-side voice activity detection, off by default), `--seconds` (stop automatically).

---

## 3. Pipeline

<!-- Fill this section in: describe how the pieces in software/src fit together. -->

### Overview

_TODO: short description and diagram of the full data path (Pico firmware → USB → PC → text)._

### `src/serial_listener.py`

_TODO: packet format, framing and resynchronization, CRC check, sequence tracking and lost-frame counting, reconnect behavior, how other modules use it._

### Other modules

_TODO: add one subsection per file in `software/src`._

---

## 4. Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| `could not open port 'COMx': PermissionError(13, 'Access is denied.')` | Another program has the port open: an old script still running, a serial monitor (VS Code, Arduino IDE, Thonny, PuTTY), or a stale handle. Close it, or unplug and replug the Pico. The listener retries every second, so it connects on its own once the port is free. |
| `No Pico serial port found` | Plug the Pico in, or pass `--port COMx`. |
| `ModuleNotFoundError: software` | Run the script from the repository root (`py software/tools/...`). |
| Client error `WinError 10061` (connection refused) | The WhisperLive server is not running. Start it and wait for `server listening on 0.0.0.0:9090`. |
| Connected (`ready`), but no text | Make sure the server was started **without** `--raw_pcm_input`. Check the audio with `--save-wav` and play the WAV. Lower `--gain` if it clips. Try a larger `--model`. |
| Constant static, clipping when speaking | Check the level with `--stats`: speech should sit around -25 to -15 dBFS with `clip` at 0. Lower `--gain`, and check the analog front end. |
