# ESP32 Logic Analyzer: Firmware and Protocol

## 1. What this project is

An 8-channel logic analyzer built on an ESP32.

- The ESP32 samples 8 digital inputs at **5 MHz** using the I2S peripheral + DMA (no CPU per sample).
- It compresses the samples with **run-length encoding (RLE)**, wraps them in **packets** with a CRC, and sends them over **WiFi (TCP)** to a laptop.
- A reference Python decoder (`la_decode.py`) already reads the stream and can write a VCD waveform file.
- The desktop app in [`APP_CODE/`](../APP_CODE) displays the stream. This document describes the protocol, so you can also write your own receiver.

```
8 input pins -> I2S0 (slave, parallel/camera mode) -> DMA ring (8 x 4000 B)
  -> RLE encoder -> packetizer (header + CRC16) -> message buffer
  -> TCP server on the ESP32 (port 5000)  ==WiFi==>  receiver (PC app)
```

## 2. Folder layout

| Path | What it is |
|---|---|
| `src/main.cpp` | setup(): starts transport, clocks, I2S, DMA ring |
| `src/i2s_comm.cpp` | Pin routing, I2S config, sample clock (LEDC) and 10 kHz test signal |
| `src/dma_ring.cpp` | DMA descriptors, ISR, consumer task, overrun detection |
| `src/compress.cpp` | RLE encoder (also has the varint helpers) |
| `src/packet.cpp` | **Packet framing, CRC16, loss accounting (the "packaging" part)** |
| `src/stream.cpp` | Glue: samples -> RLE -> packets -> transport; heartbeat flush; STATS timing |
| `src/transport_wifi.cpp` | WiFi TCP server (station mode: joins your router or hotspot; or its own access point with `WIFI_AP_MODE 1`), with diagnostics on the serial monitor |
| `src/transport.cpp` | UART transport (only compiled when `USE_WIFI` is 0) |
| `include/config.h` | All settings (pins, sample rate, WiFi port/hostname) |
| `include/secrets.h` | WiFi SSID/password (you create it from `secrets.h.example`; git-ignored) |
| `include/packet.h` | **The wire format, documented in comments** |
| `la_decode.py` | **Reference decoder; start here for your own receiver** |
| `tools/host_test/` | PC-only tests for packet + RLE (no ESP32 needed) |
| `tools/sample_stream.bin` | A recorded stream with deliberate gaps, for offline app testing |

## 3. Running it (to get live data)

Hardware self-test needs two jumpers only:
- GPIO22 -> GPIO23 (sample clock loop)
- GPIO2 -> GPIO21 (10 kHz test square wave into CH0)

Real channels: CH0..CH7 = GPIO 21, 19, 18, 5, 4, 15, 13, 12. Common GND. **3.3 V only.** GPIO12 (CH7) is a strapping pin: do not drive it high at power-up or the board will not boot. GPIO2 (test output), GPIO5 (CH3) and GPIO15 (CH5) also influence boot, so keep strong external drivers off them while resetting.

Steps:
1. Copy `include/secrets.h.example` to `include/secrets.h` and set `WIFI_SSID` / `WIFI_PASS` (2.4 GHz network). `secrets.h` is git-ignored, so the password is never committed.
2. `pio run -t upload` (PlatformIO, board esp32dev, Arduino framework).
3. Open the serial monitor at 115200. Read: `[wifi] on the laptop: python la_decode.py tcp://192.168.x.y:5000`. The IP can change after a reset.
4. Laptop on the same WiFi: `python la_decode.py tcp://192.168.x.y:5000 --vcd out.vcd` (needs Python; no extra packages for TCP).
5. Healthy output once per second: `lost_buf=0 tx_dropped=0 crc_bad=0 lost_total=0`.

**Direct access-point mode (recommended when the router link is weak).** Set `WIFI_AP_MODE 1` in `config.h` (no `secrets.h` needed). The ESP32 then makes its own network, `WIFI_AP_SSID` (default `ESP32-LogicAnalyzer`, password `WIFI_AP_PASS`, default `logic1234`). Join it from the laptop (the laptop loses its internet while joined, unless it also has Ethernet) and connect the app to `192.168.4.1`, port 5000. With the board next to the laptop there is no router and no second wireless hop in the path, so the link is much stronger and steadier. The serial line then shows `stations 1` instead of `rssi`.

**No hardware?** Run `python la_decode.py tools/sample_stream.bin` to decode a recorded stream. A receiver can use the same file as a test input (it contains deliberate gaps).

## 4. The packet format (the "packaging" part)

The TCP connection is a plain byte stream of back-to-back frames. All multi-byte fields are **little-endian**. There is no text on the stream in WiFi mode.

### 4.1 Frame

| Offset | Size | Field | Meaning |
|---|---|---|---|
| 0 | 1 | sync0 | `0xA5` |
| 1 | 1 | sync1 | `0x5A` |
| 2 | 1 | type | `1` = DATA, `2` = STATS |
| 3 | 1 | flags | bit0 (`0x01`) = GAP: samples were lost right before this packet |
| 4 | 2 | seq | increments by 1 per frame built (wraps at 65535) |
| 6 | 2 | len | payload length in bytes (max 12 + 1024 = 1036) |
| 8 | len | payload | depends on type |
| 8+len | 2 | crc16 | CRC-16/CCITT-FALSE (poly `0x1021`, init `0xFFFF`, no reflection) over bytes **[2 .. end of payload]** (type, flags, seq, len, payload; **not** the two sync bytes) |

Total frame size = 8 + len + 2. Maximum frame = 1046 bytes.

### 4.2 DATA payload (type 1)

| Offset | Size | Field |
|---|---|---|
| 0 | 8 | `start_sample` u64: index (since the board started) of the first sample of the first event |
| 8 | 4 | `lost_before` u32: samples lost between the previous packet and this one (already counted inside `start_sample`) |
| 12 | n | RLE events, whole events only |

Time of sample `i` = `i / sample_hz` seconds (5 MHz -> 200 ns per sample). `sample_hz` comes from the STATS frame (default 5,000,000).

### 4.3 RLE event

```
[state byte][run length as varint]
```
- **State byte**: bit `i` is the level of channel `CHi` (bit0 = CH0 = GPIO21 ... bit7 = CH7 = GPIO12).
- **Run length**: how many consecutive samples held that state.
- **Varint**: 7 bits per byte, little-endian, top bit set means another byte follows (max 4 bytes, max run 0x0FFFFFFF).
- Samples of an event cover indices `pos .. pos+run-1`, then `pos += run`.
- Two neighbouring events can have the **same** state (the firmware flushes a pending run every 20 ms as a heartbeat, and splits very long runs). Merge them when drawing.

### 4.4 STATS payload (type 2, 30 bytes, sent about once per second)

| Offset | Size | Field |
|---|---|---|
| 0 | 1 | version (1) |
| 1 | 1 | channels (8) |
| 2 | 4 | sample_hz |
| 6 | 4 | produced (DMA buffers filled) |
| 10 | 4 | consumed (buffers processed) |
| 14 | 4 | lost_buffers (DMA overruns on the ESP32) |
| 18 | 4 | max_proc_us (worst processing time per buffer) |
| 22 | 4 | tx_drop_pkts (packets the ESP32 could not queue) |
| 26 | 4 | tx_drop_samples (samples inside those packets) |

### 4.5 Worked example (generated by the real firmware code)

DATA frame, events: state `0x01` for 3 samples, then state `0x00` for 200 samples (`200` encodes as varint `C8 01`):

```
A5 5A 01 00 00 00 11 00   header: type=1 flags=0 seq=0 len=17
00 00 00 00 00 00 00 00   start_sample = 0
00 00 00 00               lost_before  = 0
01 03                     state 0x01, run 3
00 C8 01                  state 0x00, run 200
4E F3                     CRC16 = 0xF34E (stored little-endian)
```

STATS frame (sample_hz=5,000,000, 8 ch, produced=100, consumed=99, max_proc_us=646):

```
A5 5A 02 00 01 00 1E 00 01 08 40 4B 4C 00 64 00 00 00 63 00 00 00 00 00 00 00 86 02 00 00 00 00 00 00 00 00 00 00 19 27
```

Both frames decode with `la_decode.py` with `crc_bad=0`.

## 5. Receiver rules (what an app must do)

1. **Resync.** Search the buffer for `A5 5A`. Read `len`; if `len` > 1036 it is not a real header, so skip one byte and search again. Wait until the full frame has arrived.
2. **CRC.** Compute CRC16 over bytes `[2 .. 8+len)`. On mismatch, count `crc_bad`, drop one byte, resync. (Over WiFi/TCP this should be zero; the CRC matters for UART and for safety.)
3. **Sequence.** If `seq != expected`, frames were lost; report how many.
4. **Join mid-run.** The board keeps counting while no client is connected. The first DATA frame you see sets the baseline: `pos = start_sample - lost_before`. Do not treat earlier samples as lost.
5. **Gaps.** Before applying a DATA frame, if `start_sample != pos + lost_before`, extra samples are missing (a lost frame). Total gap = `lost_before` + that extra. Draw the gap as **unknown** (shown as `x` in the VCD) and never invent data. Then set `pos = start_sample` and walk the events.
6. **Board restart.** If `start_sample < pos` the board rebooted and the counter went back to 0. Start a new capture (or continue the timeline with an offset, as the decoder does).
7. **Reconnect.** If the TCP connection drops, retry every couple of seconds and re-baseline on the next frame.
8. **Idle line.** A line that never changes still produces data about every 20 ms because of the heartbeat flush, so silence for much longer than that means something is wrong.

Reference implementation: `la_decode.py` (`Decoder.feed` and `Decoder._frame`).

## 6. Limits

- 8 channels, 5 MHz sample rate, 3.3 V inputs.
- WiFi bandwidth is the real limit. A 10 kHz signal is tiny (about 100 frames per second); fast, busy signals produce far more RLE data. Watch `tx_dropped` in the STATS frame: if it rises, WiFi cannot keep up and the app will see gaps.
- The TCP server accepts one client at a time.
- The firmware does not trigger. It streams continuously; any trigger logic has to be done in the app on the decoded stream.
- `out.vcd` files grow fast (about 16 MB for a short run). Do not leave VCD writing on for long.
- Capture index is a 64-bit sample counter. At 5 MHz it never overflows in practice.

## 7. Troubleshooting

| Symptom | Likely cause |
|---|---|
| Cannot connect (timeout, WinError 10065/10051) | Laptop is not on the same network as the ESP32, or the router has client isolation on |
| IP changed | The ESP32 got a new address after a reset; read the serial monitor line again |
| `connect timeout` on the serial monitor | Wrong SSID/password or a 5 GHz-only network |
| `tx_dropped` rising | WiFi too slow for the signal rate; fewer/slower signals or move closer to the router |
| `tx_dropped` rising in bursts, gaps of 0.1 to 1 s | Socket stalls (a WiFi retransmission fills lwIP's small send buffer). Read the serial line `[wifi] tx ... max write ... queue peak ... rssi ...` every 5 s, see the table below |
| `[board] restarted` | Board reset; the serial monitor prints `reset_reason=N` at boot (1 power-on, 3 software, 4 panic, 5/6/7 watchdog, 9 brownout) |
| CH3 / CH5 read high with nothing attached | GPIO5 and GPIO15 have pull-ups at boot; connect real signals |

### Reading the `[wifi]` diagnostics line

Printed every 5 s, whether or not anything was sent, e.g. `[wifi] client, tx 55000 B/s, max write 420 ms, writes>100ms 3, queue peak 85%, rssi -62 dBm, dma 2500 buf/s, heap min 61 KB`.

| What you see | Meaning | What to do |
|---|---|---|
| `max write` in the hundreds of ms or more, `queue peak` near 100% | The socket stalls; the queue (about 1.7 s at 55 KB/s) overflows when a stall is longer | Improve the WiFi path (below). If it is still too long, the real fix is a larger lwIP TCP send buffer, which needs a rebuilt SDK (pioarduino `custom_sdkconfig`) |
| `rssi` worse than -70 dBm | Weak radio link, so frequent retransmissions | Move the ESP32 closer to the router, use a clear 2.4 GHz channel (1, 6 or 11) |
| `dma` far below 2500 buf/s (plus a `[dma] only N of 2500 sample buffers/s` line), `tx` tiny, `queue peak` 0% | **The data stops at the ESP32, not on WiFi.** The sample clock is not reaching the I2S input, so the stream dies while the socket is healthy | Re-seat the GPIO22 to GPIO23 jumper (a loose jumper is the usual cause), check the USB cable and power, or set `CLK_LOOPBACK 1` in `config.h` to feed the clock inside the chip and drop the jumper |
| `max write` small, `queue peak` low, but `tx_dropped` still rises | The drops are not on the socket | Check the app side and the serial log for `client disconnected` |
| `heap min` under about 20 KB | The queue is too large for free memory | Lower `TX_QUEUE_BYTES` or raise `TX_QUEUE_RESERVE` in `config.h` |
| `[wifi] slow write: N ms` lines | A single write took over 500 ms | Same as the first row; note the time of day and whether the laptop was busy |

Ways to cut the stalls: put the laptop on Ethernet (otherwise every packet crosses the air twice), keep the ESP32 close to the router, turn off power saving on the laptop's WiFi adapter, and avoid phone hotspots. `WIFI_FORCE_HT20` (default on) restricts the ESP32 to a 20 MHz channel, which is usually more stable on a crowded 2.4 GHz band.
