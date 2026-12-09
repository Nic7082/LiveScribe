# LiveScribe firmware

The firmware targets the Raspberry Pi Pico / RP2040 and uses the Raspberry Pi Pico C/C++ SDK. ADC acquisition and DMA buffering are isolated behind `include/dma_adc_driver.h`; audio frame settings live in `include/audio_config.h`.

## Build

Install the Pico SDK and supported ARM embedded toolchain, and set `PICO_SDK_PATH` to the SDK checkout. Then run:

```sh
mkdir build && cd build
cmake ..
make
```

`livescribe_fw.uf2` is generated in the build directory. USB stdio is enabled for the USB CDC data connection and UART stdio is disabled.

## Data path

The ADC samples GPIO26+`ADC_CHANNEL` at `SAMPLE_RATE_HZ`. Two DMA channels, chained to each other, fill two `FRAME_SIZE_SAMPLES` buffers in turn, so capture never pauses. Each finished buffer is sent as one binary packet over USB CDC (CRLF translation is turned off). The packet layout is documented in `include/packet_protocol.h` and matches `software/src/serial_listener.py`. If a buffer is overwritten before the main loop reads it, the sequence number skips ahead so the host can detect the gap.

## Host-side framing test

`tests/test_packet_framing.c` and `src/packet_protocol.c` build on a PC with no Pico SDK. From `firmware/`:

```sh
cc -std=c11 -Wall -Wextra -Iinclude tests/test_packet_framing.c src/packet_protocol.c -o test_packet_framing
./test_packet_framing
```
