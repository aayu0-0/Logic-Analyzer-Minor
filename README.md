# ESP32 Instrument

A small bench instrument on a single ESP32: an **analog scope** and an **8-channel, 5 MHz logic analyzer**, controlled from one desktop app over USB. One firmware, one app, no re-flashing to switch.

## Features
**Analog scope:** fast (200 kS/s bursts), slow (1 kS/s continuous), record (1 to 6 channels to disk) and self-test modes, with a 100 Hz test sine.

**Logic analyzer:** DMA capture, run-length compression, CRC-checked packets, visible gaps for lost samples, trigger, cursors, measurements, VCD and CSV export.

## Requirements
- ESP32 DevKit V1 (DOIT) and a USB data cable
- Python 3.10 or newer
- [PlatformIO](https://platformio.org/) to flash the firmware

## Quick start
```bash
cd firmware
pio run -t upload

cd ../app
pip install -r requirements.txt
python app.py
```
Pick the port, click **Connect**, and choose a tab. Close any serial monitor first.
No board? Use **File > Open Demo Stream** in the Logic analyzer tab.

**Windows executable:** run `app/build_exe.bat`; the result is `app/dist/ESP32Instrument.exe`.

## Wiring
> Inputs are **3.3 V only**. Always share ground with the circuit under test.

| Use | Connection |
|---|---|
| Scope, fast and slow | GPIO34 |
| Scope, record | GPIO32, 33, 34, 35, 36, 39 |
| Scope test wave and self-test | jumper GPIO25 to GPIO34 |
| Logic sample clock (always needed) | jumper GPIO22 to GPIO23 |
| Logic CH0 to CH7 | GPIO21, 19, 18, 5, 4, 15, 13, 12 |
| Logic test signal, 10 kHz | jumper GPIO2 to GPIO21 |

GPIO12 must not be high at power-up. Do not drive GPIO2, 5 or 15 hard during reset.

## Layout
| Path | Contents |
|---|---|
| `firmware/` | PlatformIO project |
| `app/` | PyQt6 desktop app and its tests |
| `tools/` | Command-line logic decoder and C++ host tests |
| `docs/HANDOFF.md` | Design and protocol notes |

## Tests
```bash
cd app
python test_parser.py
python test_timeline.py
python test_features.py
python test_gui.py
python test_app.py      # Linux/macOS only (simulated board)
```
```bash
cd tools/host_test
g++ -std=c++17 -I../../firmware/include test_rle.cpp ../../firmware/src/compress.cpp -o test_rle && ./test_rle
g++ -std=c++17 -I../../firmware/include test_packet.cpp ../../firmware/src/packet.cpp ../../firmware/src/compress.cpp -o test_packet && ./test_packet
```
