# ESP32 Instrument: handoff

For whoever works on this next. Setup and wiring are in the [README](../README.md).

## 1. Architecture
The ESP32 runs one mode at a time. The app asks for a mode; if it differs from the current one, the firmware saves it in RTC memory and **restarts**. This gives each mode a clean I2S/ADC setup and frees the RAM the other modes use. The app repeats its command until the board is back.

```
Analog:  ADC1 -> I2S DMA -> calibration to mV -> serial frames / text
Logic:   GPIO -> I2S0 parallel mode -> DMA ring -> RLE -> packets -> 64 KB queue -> UART
PC:      app.py (port and tabs) -> scope_ui.py | logic_ui.py
```
In logic mode, capture runs on core 1; UART transmit and command reading run on core 0.

## 2. Where things are
| File | Role |
|---|---|
| `firmware/src/main.cpp` | Mode switching and all scope modes |
| `firmware/src/i2s_comm.cpp`, `dma_ring.cpp` | Logic capture |
| `firmware/src/compress.cpp`, `packet.cpp`, `stream.cpp` | RLE and framing |
| `firmware/include/scope_config.h`, `config.h` | Scope and logic settings |
| `app/app.py` | Window, shared port, tab switching |
| `app/scope_ui.py`, `scope.py`, `slow.py`, `record.py` | Scope |
| `app/logic_ui.py`, `parser.py`, `timeline.py` | Logic display and decoding |
| `app/trigger.py`, `measurements.py`, `export.py` | Logic tools |

## 3. Serial protocol (921600 baud)
**PC to board:** `M<mode> <record_mask> <wave>\n`. Modes: 0 fast, 1 slow, 2 record, 3 self-test, 4 logic. `C<mask>\n` selects record mode with that channel mask. Mask bit 0 to 5 = GPIO32, 33, 34, 35, 36, 39.

**Board to PC** (little-endian):

| Mode | Format |
|---|---|
| Fast | `A5 5A`, burst u32, 16384 x u16 mV, checksum u8 |
| Slow | text lines `millis,mV` |
| Record | `A5 5B`, mask u8, sample index u32, 256 x u16, checksum u8. Low 12 bits mV, top 4 bits ADC channel |
| Self-test | text table |
| Logic | packets, below |

Scope checksums are the byte sum of everything after the two sync bytes.

**Logic packet:** `A5 5A`, type u8, flags u8, seq u16, len u16, payload, CRC-16/CCITT-FALSE over type through payload.
- DATA (type 1): start_sample u64, lost_before u32, then RLE events: state byte plus run length as a varint.
- STATS (type 2, every second): version u8, channels u8, then u32 values: sample_hz, produced, consumed, lost_buffers, max_proc_us, dropped packets, dropped samples.
- Flag `0x01`: samples were lost just before this packet. Lost samples are shown as unknown, never guessed.

The authoritative definition is `firmware/include/packet.h`.

## 4. Limits
- The UART carries about 92 KB/s. Fast-changing or noisy logic signals compress poorly and cause reported gaps.
- Fast scope mode captures bursts, with gaps between them.
- Only one program can hold the serial port.
- USB serial only. The earlier WiFi transport is not part of this project.
- `tools/la_decode.py` does not switch modes: put the board in logic mode with the app first, then close the app.

## 5. Verification status
- App, parser and C++ packet/RLE tests passed on the merged code (Linux, offscreen GUI).
- Firmware sources compiled against ESP32 Arduino 2.0.17 headers; no full link was done in that check. The board has since been flashed.
- Self-test, signal accuracy and long-run stability on hardware are **not yet recorded here**.

## 6. Next steps
1. Run the hardware self-test and both jumper tests; record the results above.
2. Add screenshots to the README.
3. Choose a licence before making the repository public.
