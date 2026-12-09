#include "dma_adc_driver.h"

#include <stddef.h>

#include "hardware/adc.h"
#include "hardware/clocks.h"
#include "hardware/dma.h"
#include "hardware/irq.h"
#include "hardware/sync.h"

/*
 * Ping-pong capture:
 *
 *   ADC FIFO --DREQ_ADC--> DMA ch A -> s_buffers[0] --chain--> DMA ch B -> s_buffers[1] --chain--> ch A ...
 *
 * Each channel moves FRAME_SIZE_SAMPLES halfwords and then triggers the other,
 * so sampling never pauses. When a channel finishes, DMA_IRQ_0 fires; the
 * handler re-arms that channel's write address (the transfer count reloads
 * automatically on re-trigger) and publishes the finished buffer to the main
 * loop.
 */

#if (ADC_CHANNEL < 0) || (ADC_CHANNEL > 3)
#error "ADC_CHANNEL must be 0-3 (GPIO26-GPIO29)"
#endif

#define ADC_GPIO_BASE 26U
#define DMA_ADC_IRQ DMA_IRQ_0
#define NUM_BUFFERS 2U

static uint16_t s_buffers[NUM_BUFFERS][FRAME_SIZE_SAMPLES] __attribute__((aligned(4)));
static int s_dma_channel[NUM_BUFFERS] = {-1, -1};
static uint32_t s_channel_mask;

static bool s_initialized;
static volatile bool s_running;
static volatile bool s_buffer_ready;
static volatile uint8_t s_ready_index;
static volatile uint32_t s_overrun_count;

static void __isr dma_adc_irq_handler(void)
{
    /* The IRQ line is shared, so only handle our channels. */
    const uint32_t pending = dma_hw->ints0 & s_channel_mask;
    if (pending == 0U) {
        return;
    }

    for (uint8_t i = 0; i < NUM_BUFFERS; ++i) {
        const uint channel = (uint)s_dma_channel[i];
        const uint32_t bit = 1U << channel;
        if ((pending & bit) == 0U) {
            continue;
        }

        dma_hw->ints0 = bit;  /* write-1-to-clear */

        /* The other channel is now filling; re-arm this one for its next turn. */
        dma_channel_set_write_addr(channel, s_buffers[i], false);

        if (s_buffer_ready) {
            s_overrun_count++;
        }
        s_ready_index = i;
        s_buffer_ready = true;
    }
}

static void configure_channel(uint8_t index)
{
    const uint channel = (uint)s_dma_channel[index];
    const uint partner = (uint)s_dma_channel[index ^ 1U];

    dma_channel_config cfg = dma_channel_get_default_config(channel);
    channel_config_set_transfer_data_size(&cfg, DMA_SIZE_16);
    channel_config_set_read_increment(&cfg, false);   /* always the ADC FIFO */
    channel_config_set_write_increment(&cfg, true);
    channel_config_set_dreq(&cfg, DREQ_ADC);
    channel_config_set_chain_to(&cfg, partner);

    dma_channel_configure(channel, &cfg, s_buffers[index], &adc_hw->fifo,
                          FRAME_SIZE_SAMPLES, false);
}

bool dma_adc_init(void)
{
    if (s_initialized) {
        return true;
    }

    /* ADC: single channel, free-running at SAMPLE_RATE_HZ, one DREQ per sample. */
    adc_init();
    adc_gpio_init(ADC_GPIO_BASE + ADC_CHANNEL);
    adc_select_input(ADC_CHANNEL);
    adc_fifo_setup(true,    /* write conversions to the FIFO */
                   true,    /* raise DREQ when data is available */
                   1,       /* DREQ threshold: 1 sample */
                   false,   /* no error flag in bit 15: keep samples 0..4095 */
                   false);  /* keep full 12-bit samples (no byte shift) */

    /* Conversion period is (1 + div) ADC clock cycles; minimum is 96 cycles. */
    const float clkdiv = (float)clock_get_hz(clk_adc) / (float)SAMPLE_RATE_HZ - 1.0f;
    if (clkdiv < 95.0f) {
        return false;
    }
    adc_set_clkdiv(clkdiv);

    /* DMA: claim two channels without panicking if none are free. */
    for (uint8_t i = 0; i < NUM_BUFFERS; ++i) {
        s_dma_channel[i] = dma_claim_unused_channel(false);
        if (s_dma_channel[i] < 0) {
            for (uint8_t j = 0; j < i; ++j) {
                dma_channel_unclaim((uint)s_dma_channel[j]);
                s_dma_channel[j] = -1;
            }
            return false;
        }
    }
    s_channel_mask = (1U << (uint)s_dma_channel[0]) | (1U << (uint)s_dma_channel[1]);

    configure_channel(0);
    configure_channel(1);

    /* IRQ: completion of either channel raises DMA_IRQ_0. */
    dma_hw->ints0 = s_channel_mask;
    irq_add_shared_handler(DMA_ADC_IRQ, dma_adc_irq_handler,
                           PICO_SHARED_IRQ_HANDLER_DEFAULT_ORDER_PRIORITY);
    irq_set_enabled(DMA_ADC_IRQ, true);

    s_initialized = true;
    return true;
}

void dma_adc_start(void)
{
    if (!s_initialized || s_running) {
        return;
    }

    /* Rebuild both channels: dma_adc_stop() breaks the chain links. */
    configure_channel(0);
    configure_channel(1);

    const uint32_t irq_state = save_and_disable_interrupts();
    s_buffer_ready = false;
    s_ready_index = 0;
    restore_interrupts(irq_state);

    dma_hw->ints0 = s_channel_mask;
    dma_channel_set_irq0_enabled((uint)s_dma_channel[0], true);
    dma_channel_set_irq0_enabled((uint)s_dma_channel[1], true);

    adc_select_input(ADC_CHANNEL);
    adc_fifo_drain();

    /* Arm channel A first so it is waiting on DREQ before the first conversion. */
    dma_channel_start((uint)s_dma_channel[0]);
    s_running = true;
    adc_run(true);
}

void dma_adc_stop(void)
{
    if (!s_initialized) {
        return;
    }

    adc_run(false);

    /* Mask IRQs first: an aborted channel can still raise one (RP2040-E13). */
    dma_channel_set_irq0_enabled((uint)s_dma_channel[0], false);
    dma_channel_set_irq0_enabled((uint)s_dma_channel[1], false);

    /* Break the chain (CTRL only) so aborting one channel cannot trigger the other. */
    for (uint8_t i = 0; i < NUM_BUFFERS; ++i) {
        const uint channel = (uint)s_dma_channel[i];
        dma_channel_config cfg = dma_get_channel_config(channel);
        channel_config_set_chain_to(&cfg, channel);
        dma_channel_set_config(channel, &cfg, false);
    }

    dma_hw->abort = s_channel_mask;
    while (dma_hw->abort & s_channel_mask) {
        tight_loop_contents();
    }
    dma_hw->ints0 = s_channel_mask;

    adc_fifo_drain();

    const uint32_t irq_state = save_and_disable_interrupts();
    s_buffer_ready = false;
    s_running = false;
    restore_interrupts(irq_state);
}

const uint16_t *dma_adc_get_completed_buffer(uint8_t *buffer_index)
{
    const uint32_t irq_state = save_and_disable_interrupts();
    const bool ready = s_buffer_ready;
    const uint8_t index = s_ready_index;
    s_buffer_ready = false;
    restore_interrupts(irq_state);

    if (!ready) {
        return NULL;
    }
    if (buffer_index != NULL) {
        *buffer_index = index;
    }
    return s_buffers[index];
}

uint32_t dma_adc_get_overrun_count(void)
{
    return s_overrun_count;
}
