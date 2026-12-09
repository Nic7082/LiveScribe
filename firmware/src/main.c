#include <stdio.h>

#include "pico/stdlib.h"
#include "pico/stdio_usb.h"

#include "dma_adc_driver.h"
#include "packet_protocol.h"

/*
 * Streams each completed ping-pong buffer as one binary packet over USB CDC.
 * Frames are contiguous (non-overlapping) blocks of FRAME_SIZE_SAMPLES; the
 * host applies HOP_SIZE_SAMPLES overlap during STFT framing.
 *
 * The sequence number counts captured frames: when the DMA driver reports an
 * overrun (a buffer overwritten before we read it), the sequence skips ahead
 * so the host can detect the gap.
 */

static uint8_t s_tx_buffer[PACKET_MAX_WIRE_BYTES];

static void usb_write_packet(const uint8_t *data, size_t length)
{
    /* Only send while a host has the CDC port open; otherwise drop the frame. */
    if (!stdio_usb_connected()) {
        return;
    }
    fwrite(data, 1, length, stdout);
    fflush(stdout);
}

int main(void)
{
    stdio_init_all();

    /* Raw binary stream: never turn 0x0A bytes into CR LF. */
    stdio_set_translate_crlf(&stdio_usb, false);

    if (!dma_adc_init()) {
        return 1;
    }

    dma_adc_start();

    uint16_t sequence = 0;
    uint32_t overruns_seen = dma_adc_get_overrun_count();

    while (true) {
        const uint16_t *samples = dma_adc_get_completed_buffer(NULL);
        if (samples == NULL) {
            tight_loop_contents();
            continue;
        }

        /* Account for frames the driver dropped since the last packet. */
        const uint32_t overruns = dma_adc_get_overrun_count();
        sequence = (uint16_t)(sequence + (uint16_t)(overruns - overruns_seen));
        overruns_seen = overruns;

        /* Copies the samples out of the DMA buffer before it is refilled. */
        const size_t length = packet_serialize(s_tx_buffer, sizeof s_tx_buffer, sequence,
                                               samples, FRAME_SIZE_SAMPLES);
        sequence++;

        if (length != 0U) {
            usb_write_packet(s_tx_buffer, length);
        }
    }
}
