# LiveScribe – Firmware

Firmware for the Raspberry Pi Pico (RP2040). It samples the microphone on the ADC at 16 kHz and streams the audio to the PC over USB as checksummed binary packets. On the PC, [`software/src/serial_listener.py`](../software/src/serial_listener.py) reads them.

```
firmware/
├── CMakeLists.txt           # build config (top lines are managed by the Pico VS Code extension)
├── pico_sdk_import.cmake
├── include/
│   ├── audio_config.h       # sample rate, frame size, ADC input
│   ├── dma_adc_driver.h     # ADC + DMA capture API
│   └── packet_protocol.h    # wire format and CRC
└── src/
    ├── main.c               # main loop: take finished buffers, packetize, send over USB
    ├── dma_adc_driver.c     # free-running ADC into ping-pong DMA buffers
    └── packet_protocol.c    # packet serialization and CRC-16
```

---

## 1. Build

The project is set up for the **Raspberry Pi Pico VS Code extension**, which installs the SDK (2.3.1), the ARM toolchain, Ninja and picotool under `%USERPROFILE%\.pico-sdk`. Don't edit the block marked `DO NOT EDIT` at the top of `CMakeLists.txt`: the extension uses it to find those tools.

### With VS Code (recommended)

1. Install the **Raspberry Pi Pico** extension.
2. Open the `firmware/` folder itself in VS Code, not the repository root, so the extension finds `CMakeLists.txt`.
3. Run **Compile Project**, from the extension's sidebar or with **Terminal → Run Build Task** (Ctrl+Shift+B).

The output is `firmware/build/livescribe_fw.uf2`.

### From the command line

You need the Pico SDK, `arm-none-eabi-gcc`, CMake and Ninja on your `PATH`, with `PICO_SDK_PATH` set to the SDK folder.

```powershell
# from: LiveScribe/firmware/
cmake -S . -B build -G Ninja
cmake --build build
```

The `build/` folder and `*.uf2` files are git-ignored.

## 2. Flash

**Drag and drop:**
1. Hold **BOOTSEL** on the Pico while plugging it in. It appears as a USB drive called `RPI-RP2`.
2. Copy `build/livescribe_fw.uf2` onto that drive. The Pico reboots and starts streaming.

**From VS Code:** run **Run Project**. It uses `picotool load -fx`, which reboots a running Pico into the bootloader for you, so you don't need to press BOOTSEL.

## 3. Check it works

The firmware sends nothing until a program opens the USB serial port. To confirm audio is arriving, record a short clip:

```powershell
# from: LiveScribe/
py software/tools/listen_to_pico.py --seconds 5
```

The per-second statistics should show about 16000 samples/s, with `crc_err` and `lost` at 0. See [`software/README.md`](../software/README.md) for the full pipeline.

---

## 4. How it works

### Capture (`dma_adc_driver.c`)

```
ADC FIFO ─DREQ─► DMA ch A ─► buffer 0 ─chain─► DMA ch B ─► buffer 1 ─chain─► ch A ...
```

- **ADC:** free-running on one input. The clock divider is set from the 48 MHz ADC clock (48 MHz / 16 kHz − 1 = 2999), and each conversion raises a DMA request.
- **Ping-pong DMA:** two DMA channels each move 320 samples into their own buffer and then start the other channel. Sampling never pauses, and the CPU isn't involved in moving samples.
- **Buffer hand-off:** when a buffer is full, the `DMA_IRQ_0` handler re-arms that channel and passes the finished buffer to the main loop.
- **Overruns:** the main loop must take each buffer within one frame (20 ms) before it is overwritten. If it doesn't, the overrun counter goes up.

### Streaming (`main.c`)

- The main loop waits for a finished buffer, packs it into a packet and writes it to USB CDC.
- CR/LF translation is turned off so binary data passes through unchanged.
- Packets are only sent while a host has the port open. The PC software sets DTR for this, and frames are dropped otherwise.
- For each overrun, the sequence number skips ahead by one. The PC sees the gap, counts it as lost frames and fills it with silence, so the audio timing stays correct.

### Packet format (`packet_protocol.h`)

All fields are little-endian with no padding. Each packet is 648 bytes for a full frame.

| Offset | Size | Field |
|---|---|---|
| 0 | 2 | magic `0xAA55` (bytes `55 AA`) |
| 2 | 2 | sequence number, +1 per captured frame, wraps at 0xFFFF |
| 4 | 2 | payload length in bytes (640 = 320 samples × 2) |
| 6 | 640 | 12-bit ADC codes (0–4095), one per uint16 |
| 646 | 2 | CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF) over bytes 0–645 |

At 50 packets/s that is about 32 KB/s, well within USB full speed.

**This format must match [`software/src/serial_listener.py`](../software/src/serial_listener.py).** If you change it here, change it there too.

## 5. Configuration (`audio_config.h`)

| Setting | Value | Notes |
|---|---|---|
| `SAMPLE_RATE_HZ` | 16000 | Must equal `SAMPLE_RATE_HZ` in `software/src/config.py`. Whisper expects 16 kHz. |
| `FRAME_SIZE_SAMPLES` | 320 | 20 ms per packet. Must equal `FRAME_SIZE_SAMPLES` in `software/src/config.py` (it sets the host's maximum payload). |
| `ADC_CHANNEL` | 0 | ADC input 0–3 = GPIO26–29. Input 0 is **GPIO26**, where the analog front end connects. |
| `HOP_SIZE_SAMPLES` | 160 | Not used by the firmware or the current PC software (the denoiser uses its own 256-sample hop). |

After changing any of these, rebuild and reflash.
