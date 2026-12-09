#include "packet_protocol.h"

/* Hardware-independent so it can be linked into host-side unit tests. */

_Static_assert(sizeof(audio_packet_t) == PACKET_MAX_WIRE_BYTES,
               "audio_packet_t must match the packed wire layout");
_Static_assert(PACKET_MAX_WIRE_BYTES <= UINT16_MAX,
               "packet must fit the 16-bit CRC length argument");

static void put_le16(uint8_t *dst, uint16_t value)
{
    dst[0] = (uint8_t)(value & 0xFFU);
    dst[1] = (uint8_t)(value >> 8);
}

uint16_t packet_crc16_xor(const uint8_t *data, uint16_t length)
{
    uint16_t crc = 0xFFFFU;

    if (data == NULL) {
        return crc;
    }

    for (uint16_t i = 0; i < length; ++i) {
        crc ^= (uint16_t)((uint16_t)data[i] << 8);
        for (int bit = 0; bit < 8; ++bit) {
            if (crc & 0x8000U) {
                crc = (uint16_t)((crc << 1) ^ 0x1021U);
            } else {
                crc = (uint16_t)(crc << 1);
            }
        }
    }
    return crc;
}

size_t packet_serialize(uint8_t *out, size_t out_capacity, uint16_t sequence,
                        const uint16_t *samples, uint16_t sample_count)
{
    if (out == NULL || (samples == NULL && sample_count != 0U) ||
        sample_count > FRAME_SIZE_SAMPLES) {
        return 0;
    }

    const uint16_t payload_bytes = (uint16_t)(sample_count * sizeof(uint16_t));
    const size_t total = PACKET_HEADER_BYTES + payload_bytes + PACKET_CRC_BYTES;
    if (out_capacity < total) {
        return 0;
    }

    put_le16(&out[0], (uint16_t)PACKET_MAGIC);
    put_le16(&out[2], sequence);
    put_le16(&out[4], payload_bytes);

    uint8_t *payload = &out[PACKET_HEADER_BYTES];
    for (uint16_t i = 0; i < sample_count; ++i) {
        put_le16(&payload[2U * i], samples[i]);
    }

    const uint16_t crc_span = (uint16_t)(PACKET_HEADER_BYTES + payload_bytes);
    put_le16(&out[crc_span], packet_crc16_xor(out, crc_span));

    return total;
}
