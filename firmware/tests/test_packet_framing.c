/*
 * Host-side unit tests for the USB CDC packet framing (no Pico SDK needed).
 *
 * Build and run from firmware/:
 *   cc -std=c11 -Wall -Wextra -Iinclude tests/test_packet_framing.c src/packet_protocol.c -o test_packet_framing
 *   ./test_packet_framing
 *
 * The reference parser below mirrors parse_packet() in
 * software/src/serial_listener.py, and the golden vectors were generated with
 * that Python implementation, so these tests also check firmware/host agreement.
 */
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "packet_protocol.h"

static int g_checks;
static int g_failures;

#define CHECK(cond)                                                          \
    do {                                                                     \
        g_checks++;                                                          \
        if (!(cond)) {                                                       \
            g_failures++;                                                    \
            fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);  \
        }                                                                    \
    } while (0)

#define CHECK_EQ_U(actual, expected)                                         \
    do {                                                                     \
        unsigned long a_ = (unsigned long)(actual);                          \
        unsigned long e_ = (unsigned long)(expected);                        \
        g_checks++;                                                          \
        if (a_ != e_) {                                                      \
            g_failures++;                                                    \
            fprintf(stderr, "FAIL %s:%d: %s == 0x%lX, expected 0x%lX\n",     \
                    __FILE__, __LINE__, #actual, a_, e_);                    \
        }                                                                    \
    } while (0)

/* ---------------------------------------------------------------------------
 * Reference host-side parser
 * ------------------------------------------------------------------------- */

typedef struct {
    uint16_t sequence;
    uint16_t sample_count;
    uint16_t samples[FRAME_SIZE_SAMPLES];
} parsed_packet_t;

static uint16_t get_le16(const uint8_t *src)
{
    return (uint16_t)(src[0] | (src[1] << 8));
}

/* Validate exactly one complete packet (same rules as parse_packet() in Python). */
static bool parse_packet(const uint8_t *data, size_t length, parsed_packet_t *out)
{
    if (length < PACKET_HEADER_BYTES + PACKET_CRC_BYTES) {
        return false;
    }
    const uint16_t magic = get_le16(&data[0]);
    const uint16_t sequence = get_le16(&data[2]);
    const uint16_t payload_length = get_le16(&data[4]);

    if (magic != PACKET_MAGIC || payload_length > PACKET_MAX_PAYLOAD_BYTES) {
        return false;
    }
    if ((payload_length % 2U) != 0U ||
        length != PACKET_HEADER_BYTES + payload_length + PACKET_CRC_BYTES) {
        return false;
    }
    const uint16_t crc_span = (uint16_t)(PACKET_HEADER_BYTES + payload_length);
    if (packet_crc16_xor(data, crc_span) != get_le16(&data[crc_span])) {
        return false;
    }

    out->sequence = sequence;
    out->sample_count = (uint16_t)(payload_length / 2U);
    for (uint16_t i = 0; i < out->sample_count; ++i) {
        out->samples[i] = get_le16(&data[PACKET_HEADER_BYTES + 2U * i]);
    }
    return true;
}

/*
 * Scan a byte stream, resynchronizing on the magic word. On any invalid
 * candidate, advance one byte and keep searching. Returns packets found.
 */
static size_t scan_stream(const uint8_t *stream, size_t length,
                          parsed_packet_t *out, size_t max_out)
{
    size_t found = 0;
    size_t pos = 0;

    while (pos + PACKET_HEADER_BYTES + PACKET_CRC_BYTES <= length && found < max_out) {
        if (get_le16(&stream[pos]) != PACKET_MAGIC) {
            pos++;
            continue;
        }
        const uint16_t payload_length = get_le16(&stream[pos + 4]);
        const size_t packet_length = PACKET_HEADER_BYTES + payload_length + PACKET_CRC_BYTES;
        if (payload_length > PACKET_MAX_PAYLOAD_BYTES || (payload_length % 2U) != 0U) {
            pos++;
            continue;
        }
        if (pos + packet_length > length) {
            break;  /* incomplete tail: wait for more bytes */
        }
        if (parse_packet(&stream[pos], packet_length, &out[found])) {
            found++;
            pos += packet_length;
        } else {
            pos++;
        }
    }
    return found;
}

/* ---------------------------------------------------------------------------
 * Tests
 * ------------------------------------------------------------------------- */

static void fill_ramp(uint16_t *samples, uint16_t count)
{
    for (uint16_t i = 0; i < count; ++i) {
        samples[i] = (uint16_t)((i * 13U) & 0x0FFFU);
    }
}

static void test_struct_layout(void)
{
    CHECK_EQ_U(sizeof(audio_packet_t), 648U);
    CHECK_EQ_U(PACKET_MAX_WIRE_BYTES, 648U);
    CHECK_EQ_U(offsetof(audio_packet_t, magic), 0U);
    CHECK_EQ_U(offsetof(audio_packet_t, sequence), 2U);
    CHECK_EQ_U(offsetof(audio_packet_t, payload_length), 4U);
    CHECK_EQ_U(offsetof(audio_packet_t, pcm_samples), PACKET_HEADER_BYTES);
    CHECK_EQ_U(offsetof(audio_packet_t, crc16_xor), PACKET_HEADER_BYTES + PACKET_MAX_PAYLOAD_BYTES);
}

static void test_crc_known_values(void)
{
    /* Standard CRC-16/CCITT-FALSE check value. */
    const uint8_t check[] = "123456789";
    CHECK_EQ_U(packet_crc16_xor(check, 9), 0x29B1U);
    CHECK_EQ_U(packet_crc16_xor(check, 0), 0xFFFFU);
}

static void test_golden_packet_matches_host(void)
{
    /* make_packet(7, (0, 2048, 4095)) from software/tests/test_packet_parser.py */
    const uint8_t expected[] = {
        0x55, 0xAA, 0x07, 0x00, 0x06, 0x00, 0x00, 0x00,
        0x00, 0x08, 0xFF, 0x0F, 0x25, 0x86,
    };
    const uint16_t samples[] = {0, 2048, 4095};
    uint8_t buf[PACKET_MAX_WIRE_BYTES];

    const size_t n = packet_serialize(buf, sizeof buf, 7, samples, 3);
    CHECK_EQ_U(n, sizeof expected);
    CHECK(memcmp(buf, expected, sizeof expected) == 0);
}

static void test_full_frame_round_trip(void)
{
    uint16_t samples[FRAME_SIZE_SAMPLES];
    uint8_t buf[PACKET_MAX_WIRE_BYTES];
    parsed_packet_t parsed;

    fill_ramp(samples, FRAME_SIZE_SAMPLES);
    const size_t n = packet_serialize(buf, sizeof buf, 0xFFFF, samples, FRAME_SIZE_SAMPLES);

    /* Sync word, sequence, payload length (bytes) and CRC on the wire. */
    CHECK_EQ_U(n, PACKET_MAX_WIRE_BYTES);
    CHECK_EQ_U(buf[0], 0x55U);
    CHECK_EQ_U(buf[1], 0xAAU);
    CHECK_EQ_U(get_le16(&buf[2]), 0xFFFFU);
    CHECK_EQ_U(get_le16(&buf[4]), FRAME_SIZE_SAMPLES * 2U);
    CHECK_EQ_U(get_le16(&buf[n - 2]), 0x1E47U);  /* golden value from Python */

    CHECK(parse_packet(buf, n, &parsed));
    CHECK_EQ_U(parsed.sequence, 0xFFFFU);
    CHECK_EQ_U(parsed.sample_count, FRAME_SIZE_SAMPLES);
    CHECK(memcmp(parsed.samples, samples, sizeof samples) == 0);

    /* Wire bytes must equal the packed struct on a little-endian host. */
    audio_packet_t pkt;
    memcpy(&pkt, buf, sizeof pkt);
    CHECK_EQ_U(pkt.magic, PACKET_MAGIC);
    CHECK_EQ_U(pkt.payload_length, PACKET_MAX_PAYLOAD_BYTES);
    CHECK_EQ_U(pkt.crc16_xor, 0x1E47U);
}

static void test_sequence_wraps(void)
{
    const uint16_t samples[] = {1, 2};
    uint8_t buf[PACKET_MAX_WIRE_BYTES];
    parsed_packet_t parsed;
    uint16_t sequence = 0xFFFE;

    for (int i = 0; i < 4; ++i) {
        const size_t n = packet_serialize(buf, sizeof buf, sequence, samples, 2);
        CHECK(parse_packet(buf, n, &parsed));
        CHECK_EQ_U(parsed.sequence, sequence);
        sequence++;
    }
    CHECK_EQ_U(sequence, 0x0002U);
}

static void test_every_single_bit_error_is_rejected(void)
{
    const uint16_t samples[] = {12, 34, 4095, 0};
    uint8_t buf[PACKET_MAX_WIRE_BYTES];
    parsed_packet_t parsed;

    const size_t n = packet_serialize(buf, sizeof buf, 42, samples, 4);
    CHECK(parse_packet(buf, n, &parsed));

    int accepted = 0;
    for (size_t byte = 0; byte < n; ++byte) {
        for (int bit = 0; bit < 8; ++bit) {
            buf[byte] ^= (uint8_t)(1U << bit);
            if (parse_packet(buf, n, &parsed)) {
                accepted++;
            }
            buf[byte] ^= (uint8_t)(1U << bit);
        }
    }
    CHECK_EQ_U(accepted, 0);
}

static void test_length_validation(void)
{
    const uint16_t samples[] = {12, 34};
    uint8_t buf[PACKET_MAX_WIRE_BYTES];
    parsed_packet_t parsed;

    const size_t n = packet_serialize(buf, sizeof buf, 1, samples, 2);
    CHECK_EQ_U(n, PACKET_HEADER_BYTES + 4U + PACKET_CRC_BYTES);
    CHECK(!parse_packet(buf, n - 1, &parsed));  /* truncated */
    CHECK(!parse_packet(buf, 4, &parsed));      /* shorter than header + CRC */

    /* Odd payload length, even with a valid CRC, must be rejected. */
    uint8_t odd[PACKET_MAX_WIRE_BYTES];
    memcpy(odd, buf, n);
    odd[4] = 3;
    const uint16_t crc = packet_crc16_xor(odd, PACKET_HEADER_BYTES + 3U);
    odd[PACKET_HEADER_BYTES + 3U] = (uint8_t)(crc & 0xFFU);
    odd[PACKET_HEADER_BYTES + 4U] = (uint8_t)(crc >> 8);
    CHECK(!parse_packet(odd, PACKET_HEADER_BYTES + 3U + PACKET_CRC_BYTES, &parsed));

    /* Empty payload is a valid frame. */
    CHECK_EQ_U(packet_serialize(buf, sizeof buf, 9, NULL, 0), PACKET_HEADER_BYTES + PACKET_CRC_BYTES);
    CHECK(parse_packet(buf, PACKET_HEADER_BYTES + PACKET_CRC_BYTES, &parsed));
    CHECK_EQ_U(parsed.sample_count, 0U);
}

static void test_serialize_rejects_bad_arguments(void)
{
    uint16_t samples[FRAME_SIZE_SAMPLES + 1] = {0};
    uint8_t buf[PACKET_MAX_WIRE_BYTES + 2];

    CHECK_EQ_U(packet_serialize(buf, sizeof buf, 0, samples, FRAME_SIZE_SAMPLES + 1), 0U);
    CHECK_EQ_U(packet_serialize(buf, PACKET_MAX_WIRE_BYTES - 1, 0, samples, FRAME_SIZE_SAMPLES), 0U);
    CHECK_EQ_U(packet_serialize(NULL, sizeof buf, 0, samples, 1), 0U);
    CHECK_EQ_U(packet_serialize(buf, sizeof buf, 0, NULL, 1), 0U);
}

static void test_stream_resynchronization(void)
{
    /* Room for the leading garbage below plus four full packets. */
    static uint8_t stream[16U + 4U * PACKET_MAX_WIRE_BYTES];
    static parsed_packet_t found[8];
    uint16_t samples[FRAME_SIZE_SAMPLES];
    size_t len = 0;

    fill_ramp(samples, FRAME_SIZE_SAMPLES);

    /* Leading garbage including a false sync word and a bogus length. */
    const uint8_t garbage[] = {0x00, 0x55, 0xAA, 0x13, 0x37, 0xFF, 0xFF, 0x55, 0x01};
    memcpy(&stream[len], garbage, sizeof garbage);
    len += sizeof garbage;

    len += packet_serialize(&stream[len], sizeof stream - len, 1, samples, FRAME_SIZE_SAMPLES);

    /* Packet 2 is corrupted in its payload and must be dropped. */
    const size_t corrupt_at = len + PACKET_HEADER_BYTES + 10U;
    len += packet_serialize(&stream[len], sizeof stream - len, 2, samples, FRAME_SIZE_SAMPLES);
    stream[corrupt_at] ^= 0x40U;

    len += packet_serialize(&stream[len], sizeof stream - len, 3, samples, FRAME_SIZE_SAMPLES);

    /* Trailing partial packet must not be reported. */
    const size_t before_tail = len;
    len += packet_serialize(&stream[len], sizeof stream - len, 4, samples, FRAME_SIZE_SAMPLES);
    const size_t truncated_len = before_tail + PACKET_MAX_WIRE_BYTES / 2U;

    size_t count = scan_stream(stream, truncated_len, found, 8);
    CHECK_EQ_U(count, 2U);
    CHECK_EQ_U(found[0].sequence, 1U);
    CHECK_EQ_U(found[1].sequence, 3U);
    CHECK(memcmp(found[1].samples, samples, sizeof samples) == 0);

    /* Once the remaining bytes arrive, packet 4 parses too. */
    count = scan_stream(stream, len, found, 8);
    CHECK_EQ_U(count, 3U);
    CHECK_EQ_U(found[2].sequence, 4U);
}

int main(void)
{
    test_struct_layout();
    test_crc_known_values();
    test_golden_packet_matches_host();
    test_full_frame_round_trip();
    test_sequence_wraps();
    test_every_single_bit_error_is_rejected();
    test_length_validation();
    test_serialize_rejects_bad_arguments();
    test_stream_resynchronization();

    if (g_failures != 0) {
        fprintf(stderr, "%d of %d checks FAILED\n", g_failures, g_checks);
        return 1;
    }
    printf("All %d packet framing checks passed\n", g_checks);
    return 0;
}
