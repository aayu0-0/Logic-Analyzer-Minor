#include "packet.h"
#include "compress.h"
#include <string.h>

// CRC-16/CCITT-FALSE, table driven (poly 0x1021): about 8x faster than the bitwise loop,
// which matters because it runs on the capture consumer task for every packet.
static const uint16_t kCrcTab[256] = {
  0x0000, 0x1021, 0x2042, 0x3063, 0x4084, 0x50A5, 0x60C6, 0x70E7,
  0x8108, 0x9129, 0xA14A, 0xB16B, 0xC18C, 0xD1AD, 0xE1CE, 0xF1EF,
  0x1231, 0x0210, 0x3273, 0x2252, 0x52B5, 0x4294, 0x72F7, 0x62D6,
  0x9339, 0x8318, 0xB37B, 0xA35A, 0xD3BD, 0xC39C, 0xF3FF, 0xE3DE,
  0x2462, 0x3443, 0x0420, 0x1401, 0x64E6, 0x74C7, 0x44A4, 0x5485,
  0xA56A, 0xB54B, 0x8528, 0x9509, 0xE5EE, 0xF5CF, 0xC5AC, 0xD58D,
  0x3653, 0x2672, 0x1611, 0x0630, 0x76D7, 0x66F6, 0x5695, 0x46B4,
  0xB75B, 0xA77A, 0x9719, 0x8738, 0xF7DF, 0xE7FE, 0xD79D, 0xC7BC,
  0x48C4, 0x58E5, 0x6886, 0x78A7, 0x0840, 0x1861, 0x2802, 0x3823,
  0xC9CC, 0xD9ED, 0xE98E, 0xF9AF, 0x8948, 0x9969, 0xA90A, 0xB92B,
  0x5AF5, 0x4AD4, 0x7AB7, 0x6A96, 0x1A71, 0x0A50, 0x3A33, 0x2A12,
  0xDBFD, 0xCBDC, 0xFBBF, 0xEB9E, 0x9B79, 0x8B58, 0xBB3B, 0xAB1A,
  0x6CA6, 0x7C87, 0x4CE4, 0x5CC5, 0x2C22, 0x3C03, 0x0C60, 0x1C41,
  0xEDAE, 0xFD8F, 0xCDEC, 0xDDCD, 0xAD2A, 0xBD0B, 0x8D68, 0x9D49,
  0x7E97, 0x6EB6, 0x5ED5, 0x4EF4, 0x3E13, 0x2E32, 0x1E51, 0x0E70,
  0xFF9F, 0xEFBE, 0xDFDD, 0xCFFC, 0xBF1B, 0xAF3A, 0x9F59, 0x8F78,
  0x9188, 0x81A9, 0xB1CA, 0xA1EB, 0xD10C, 0xC12D, 0xF14E, 0xE16F,
  0x1080, 0x00A1, 0x30C2, 0x20E3, 0x5004, 0x4025, 0x7046, 0x6067,
  0x83B9, 0x9398, 0xA3FB, 0xB3DA, 0xC33D, 0xD31C, 0xE37F, 0xF35E,
  0x02B1, 0x1290, 0x22F3, 0x32D2, 0x4235, 0x5214, 0x6277, 0x7256,
  0xB5EA, 0xA5CB, 0x95A8, 0x8589, 0xF56E, 0xE54F, 0xD52C, 0xC50D,
  0x34E2, 0x24C3, 0x14A0, 0x0481, 0x7466, 0x6447, 0x5424, 0x4405,
  0xA7DB, 0xB7FA, 0x8799, 0x97B8, 0xE75F, 0xF77E, 0xC71D, 0xD73C,
  0x26D3, 0x36F2, 0x0691, 0x16B0, 0x6657, 0x7676, 0x4615, 0x5634,
  0xD94C, 0xC96D, 0xF90E, 0xE92F, 0x99C8, 0x89E9, 0xB98A, 0xA9AB,
  0x5844, 0x4865, 0x7806, 0x6827, 0x18C0, 0x08E1, 0x3882, 0x28A3,
  0xCB7D, 0xDB5C, 0xEB3F, 0xFB1E, 0x8BF9, 0x9BD8, 0xABBB, 0xBB9A,
  0x4A75, 0x5A54, 0x6A37, 0x7A16, 0x0AF1, 0x1AD0, 0x2AB3, 0x3A92,
  0xFD2E, 0xED0F, 0xDD6C, 0xCD4D, 0xBDAA, 0xAD8B, 0x9DE8, 0x8DC9,
  0x7C26, 0x6C07, 0x5C64, 0x4C45, 0x3CA2, 0x2C83, 0x1CE0, 0x0CC1,
  0xEF1F, 0xFF3E, 0xCF5D, 0xDF7C, 0xAF9B, 0xBFBA, 0x8FD9, 0x9FF8,
  0x6E17, 0x7E36, 0x4E55, 0x5E74, 0x2E93, 0x3EB2, 0x0ED1, 0x1EF0
};

uint16_t pkt_crc16(const uint8_t *d, size_t n) {
  uint16_t crc = 0xFFFF;
  while (n--) crc = (uint16_t)((crc << 8) ^ kCrcTab[(uint8_t)((crc >> 8) ^ *d++)]);
  return crc;
}

static inline void put16(uint8_t *o, uint16_t v) { o[0] = v; o[1] = v >> 8; }
static inline void put32(uint8_t *o, uint32_t v) { for (int i = 0; i < 4; i++) o[i] = v >> (8 * i); }
static inline void put64(uint8_t *o, uint64_t v) { for (int i = 0; i < 8; i++) o[i] = (uint8_t)(v >> (8 * i)); }

void pkt_init(Packetizer *p, pkt_send_fn send, void *ctx) {
  memset(p, 0, sizeof *p);
  p->send = send;
  p->ctx  = ctx;
}

// Fill in header + CRC around a payload that already sits at buf[PKT_HDR_BYTES..]
static size_t finish_frame(Packetizer *p, uint8_t type, uint8_t flags, size_t payload_len) {
  uint8_t *f = p->buf;
  f[0] = PKT_SYNC0; f[1] = PKT_SYNC1;
  f[2] = type;      f[3] = flags;
  put16(f + 4, p->seq++);
  put16(f + 6, (uint16_t)payload_len);
  size_t end = PKT_HDR_BYTES + payload_len;
  put16(f + end, pkt_crc16(f + 2, end - 2));
  return end + PKT_CRC_BYTES;
}

static void close_packet(Packetizer *p, uint64_t samples_in_pkt) {
  if (!p->open) return;
  uint8_t *pl = p->buf + PKT_HDR_BYTES;
  put64(pl, p->pkt_start);
  put32(pl + 8, p->pkt_lost);
  size_t n = finish_frame(p, PKT_DATA, p->pkt_lost ? PKT_F_GAP : 0, PKT_DATA_HDR + p->ev_len);

  if (!p->send(p->buf, n, p->ctx)) {
    // Transport full: this block of samples is gone. Fold it (and any loss it carried)
    // into the loss we report in the next packet; start_sample stays continuous.
    p->drop_pkts++;
    p->drop_samples += (uint32_t)samples_in_pkt;
    p->pending_lost += p->pkt_lost + (uint32_t)samples_in_pkt;
  }
  p->open   = false;
  p->ev_len = 0;
}

// samples covered by the open packet = next_sample - (pkt_start), kept via next_sample
void pkt_add_events(Packetizer *p, const uint8_t *ev, size_t len) {
  size_t pos = 0;
  while (pos < len) {
    uint8_t  v;
    uint32_t run;
    size_t used = rle_decode_event(ev + pos, len - pos, &v, &run);
    if (!used) break;                                   // partial event: should never happen

    if (p->open && p->ev_len + used > PKT_EVENTS_MAX)
      close_packet(p, p->next_sample - p->pkt_start);

    if (!p->open) {
      p->open      = true;
      p->pkt_start = p->next_sample;
      p->pkt_lost  = p->pending_lost;
      p->pending_lost = 0;
      p->ev_len    = 0;
    }
    memcpy(p->buf + PKT_HDR_BYTES + PKT_DATA_HDR + p->ev_len, ev + pos, used);
    p->ev_len     += used;
    p->next_sample += run;
    pos += used;
  }
}

void pkt_add_lost(Packetizer *p, uint32_t samples) {
  if (!samples) return;
  pkt_flush(p);
  p->pending_lost += samples;
  p->next_sample  += samples;
}

void pkt_flush(Packetizer *p) {
  if (p->open) close_packet(p, p->next_sample - p->pkt_start);
}

// STATS payload: ver u8 | channels u8 | sample_hz u32 | produced u32 | consumed u32 |
//                lost_buffers u32 | max_proc_us u32 | tx_drop_pkts u32 | tx_drop_samples u32
void pkt_send_stats(Packetizer *p, const PktStats *s) {
  // Building the stats frame reuses buf, so the open DATA packet must go out first.
  pkt_flush(p);
  uint8_t *pl = p->buf + PKT_HDR_BYTES;
  pl[0] = 1;
  pl[1] = s->channels;
  put32(pl + 2,  s->sample_hz);
  put32(pl + 6,  s->produced);
  put32(pl + 10, s->consumed);
  put32(pl + 14, s->lost_buffers);
  put32(pl + 18, s->max_proc_us);
  put32(pl + 22, p->drop_pkts);
  put32(pl + 26, p->drop_samples);
  size_t n = finish_frame(p, PKT_STATS, 0, 30);
  p->send(p->buf, n, p->ctx);                           // stats loss is harmless
}
