#ifndef LIVESCRIBE_DMA_ADC_DRIVER_H
#define LIVESCRIBE_DMA_ADC_DRIVER_H

#include <stdbool.h>
#include <stdint.h>

#include "audio_config.h"

/*
 * Free-running ADC capture into two ping-pong buffers of FRAME_SIZE_SAMPLES
 * 12-bit samples each, at SAMPLE_RATE_HZ, on ADC input ADC_CHANNEL.
 */

/* Claim DMA channels and configure the ADC, DMA and IRQ. Returns false on failure. */
bool dma_adc_init(void);

/* Start (or restart) capture. No-op if already running or not initialized. */
void dma_adc_start(void);

/* Stop the ADC and both DMA channels and discard any pending buffer. */
void dma_adc_stop(void);

/*
 * Return the most recently completed buffer (FRAME_SIZE_SAMPLES samples) and
 * optionally its ping-pong index (0 or 1), or NULL if no new buffer is ready.
 * Each completed buffer is returned at most once. The caller must finish
 * reading it within one frame period (FRAME_SIZE_SAMPLES / SAMPLE_RATE_HZ),
 * after which DMA starts overwriting it.
 */
const uint16_t *dma_adc_get_completed_buffer(uint8_t *buffer_index);

/* Number of completed buffers overwritten before they were consumed. */
uint32_t dma_adc_get_overrun_count(void);

#endif
