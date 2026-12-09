#ifndef LIVESCRIBE_PACKET_PROTOCOL_H
#define LIVESCRIBE_PACKET_PROTOCOL_H

#include <stddef.h>
#include <stdint.h>

#include "audio_config.h"

/*
 * Wire format (all fields little-endian, no padding):
 *
 *   offset  size  field
 *   0       2     magic           0xAA55 -> bytes 0x55, 0xAA
 *   2       2     sequence        increments per captured frame, wraps at 0xFFFF
 *   4       2     payload_length  payload size in BYTES (2 * sample count)
 *   6       N     pcm_samples     unsigned 12-bit ADC codes stored as uint16
 *   6+N     2     crc16           CRC-16/CCITT-FALSE over bytes [0, 6+N)
 *
 * Must stay in sync with software/src/serial_listener.py.
 */

#define PACKET_MAGIC 0xAA55U
#define PACKET_HEADER_BYTES 6U
#define PACKET_CRC_BYTES 2U
#define PACKET_MAX_PAYLOAD_BYTES (FRAME_SIZE_SAMPLES * sizeof(uint16_t))
#define PACKET_MAX_WIRE_BYTES (PACKET_HEADER_BYTES + PACKET_MAX_PAYLOAD_BYTES + PACKET_CRC_BYTES)

#pragma pack(push, 1)
typedef struct {
    uint16_t magic;
    uint16_t sequence;
    uint16_t payload_length;
    uint16_t pcm_samples[FRAME_SIZE_SAMPLES];
    uint16_t crc16_xor;
} audio_packet_t;
#pragma pack(pop)

/*
 * CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF, no reflection, no final XOR).
 * The "_xor" name is kept to match crc16_xor() in the host parser.
 */
uint16_t packet_crc16_xor(const uint8_t *data, uint16_t length);

/*
 * Serialize one packet into `out` using the wire format above.
 * Returns the number of bytes written, or 0 if the arguments are invalid
 * (NULL pointers, sample_count > FRAME_SIZE_SAMPLES, or out_capacity too small).
 */
size_t packet_serialize(uint8_t *out, size_t out_capacity, uint16_t sequence,
                        const uint16_t *samples, uint16_t sample_count);

#endif
