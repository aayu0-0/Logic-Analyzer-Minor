# ESP32 Logic Analyzer (Minor Project)

An 8-channel, 5 MHz logic analyzer built on an ESP32, with a PC application for live viewing.

```
8 inputs -> ESP32 I2S + DMA (5 MHz) -> RLE compression -> CRC-checked packets
         -> WiFi (TCP) or UART -> Python/PyQt6 app: waveforms, gaps, trigger, measurements, export
```

## Repository

| Folder | Contents |
|---|---|
| [`ESP_CODE/`](ESP_CODE) | Firmware (PlatformIO, Arduino framework), reference decoder `la_decode.py`, protocol specification in [`PROTOCOL.md`](ESP_CODE/PROTOCOL.md), host-side C++ tests |
| [`APP_CODE/`](APP_CODE) | Desktop application, with its own [README](APP_CODE/README.md) and tests |

## Hardware

- ESP32 dev board (`esp32dev`), common ground with the circuit under test, **3.3 V logic only**
- Channels CH0..CH7 on GPIO 21, 19, 18, 5, 4, 15, 13, 12
- Self-test with two jumpers: GPIO22 to GPIO23, and GPIO2 to GPIO21 (10 kHz test signal on CH0)
- GPIO12 (CH7) must not be driven high at power-up (strapping pin, board will not boot). GPIO2 (test output), GPIO5 (CH3) and GPIO15 (CH5) also influence boot: keep strong external drivers off them while resetting

## Quick start

**Firmware**

```bash
cd ESP_CODE
cp include/secrets.h.example include/secrets.h     # then edit: WIFI_SSID / WIFI_PASS
pio run -t upload
pio device monitor                                  # prints the IP address
```

`secrets.h` is git-ignored. For UART instead of WiFi set `USE_WIFI 0` in `include/config.h`.

**Application**

```bash
cd APP_CODE                                         # Python 3.10 or newer
./run.sh                                            # Windows: run.bat (creates .venv, installs requirements)
# or by hand: pip install -r requirements.txt && python main.py
# then Connection > Connect, enter the IP
```

No hardware? *File > Open Demo Stream*.

## Key design points

- **Lossless-aware protocol**: every frame carries a sequence number and a count of samples lost before it, so drops are reported and the app draws them as unknown time rather than signal.
- **RLE compression** keeps typical bus signals far below the link bandwidth.
- **Threaded receiver**: a reader thread feeds a queue; the GUI thread parses and draws, so the UI never blocks on the network, and a slow GUI back-pressures the socket.
- **Bounded memory**: compact edge storage (9 bytes per edge) with a rolling history cap.
- **Direct link**: `WIFI_AP_MODE 1` in `ESP_CODE/include/config.h` makes the ESP32 its own WiFi network (join `ESP32-LogicAnalyzer`, connect the app to `192.168.4.1`): no router, steadier than a weak router link.
- **Long captures**: *File > Record CSV While Connected* (or *Record Raw Stream*) writes every edge to disk with no history limit; replay offline with *File > Open CSV Recording*, or convert without the GUI: `python csv_recording.py capture.csv --vcd out.vcd`.

## Testing

```bash
# application (parser, timeline, trigger, measurements, export, threaded sources, GUI end-to-end)
cd APP_CODE
python test_parser.py && python test_timeline.py && python test_features.py && python test_csv_recording.py && python test_roundtrip.py
QT_QPA_PLATFORM=offscreen python test_gui.py

# firmware logic on the host
cd ../ESP_CODE/tools/host_test
g++ -std=c++17 -O2 -I../../include test_rle.cpp ../../src/compress.cpp -o test_rle && ./test_rle
g++ -std=c++17 -O2 -I../../include test_packet.cpp ../../src/packet.cpp ../../src/compress.cpp -o test_packet && ./test_packet
```

Reference decode of the bundled recording (`ESP_CODE/tools/sample_stream.bin`): 140 frames, 3,352,000 samples, 152,000 lost in 10 reported gaps, 0 CRC errors.

## License

MIT. See [LICENSE](LICENSE).
