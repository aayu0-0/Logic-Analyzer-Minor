# ESP32 Logic Analyzer - Desktop Application

PyQt6 + PyQtGraph viewer for the 8-channel, 5 MHz ESP32 logic analyzer. It captures live over
WiFi (TCP) or UART, or replays a recorded stream file.

## Features

- **Live capture** over TCP (WiFi) or serial (UART), with automatic reconnect
- **Run / Stop**: Run starts a fresh capture, Stop freezes it (the link stays open)
- **Follow live data**: the view tracks the newest samples; any manual pan/zoom turns it off
- **Software trigger** (single-shot): rising / falling / either edge on any channel, with
  pre-trigger history and a configurable post-trigger time; capture stops and the view centres
  on the trigger marker
- **Cursors A/B** (press `C`): drag them for time delta, 1/delta frequency, levels at A and B and
  edge counts per channel
- **Measurements** (Ctrl+M): frequency, period, duty cycle, mean high/low pulse width, edge counts
  over the visible range. Gaps are excluded; a period that spans a gap is never used
- **Channel names**: rename channels in the side panel; names appear on the axis, in the trigger
  selector and in VCD/CSV exports
- **Gaps shown as unknown**: lost samples are drawn as opaque bands, never as signal
- **Raw recording**: *File > Record Raw Stream* writes the exact bytes received; replay it later
  with *File > Open Stream* or `la_decode.py`
- **CSV recording**: *File > Record CSV While Connected* appends every edge and every gap to a CSV
  as it arrives, with no history limit (about 0.5 MB/s for a 10 kHz square wave, so roughly 10x
  the raw recording). Replay it with no ESP32 attached via *File > Open CSV Recording*, or from the
  command line: `python csv_recording.py capture.csv --vcd out.vcd` (also `--edges`, `--gaps`).
  The format is documented at the top of `csv_recording.py`; it opens in Excel or pandas
  (`pd.read_csv(path, comment="#")`). *Open CSV Recording* also reads the plain edge list from
  *Export CSV (Edges)*
- **Export**: VCD (PulseView / GTKWave), CSV edge list, CSV gap list
- **Bounded memory**: a rolling history (default 1 M edges per channel, about 9 MB per channel)
  keeps long captures from exhausting RAM. Change it in *Capture > History Size*
- **Dense signals stay readable**: when more than 3000 edges per channel are in view the trace is
  drawn decimated (status bar says so); zoom in for exact edges

## Installation

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

On Linux you may also need the system Qt/XCB libraries (e.g. `sudo apt install libxcb-cursor0`).

## Usage

```bash
python main.py                 # empty window; use the Connection menu or File > Open
python main.py capture.bin     # open a recorded stream directly
```

`run.sh` / `run.bat` create the venv and start the app.

### Live capture

1. Flash the firmware (`../ESP_CODE`, see `ESP_CODE/PROTOCOL.md`). Read the IP on the serial monitor.
2. *Connection > Connect* (Ctrl+Shift+C). TCP: the IP printed on the ESP32 serial monitor (or `esp32-la.local`) and port 5000.
   Serial: pick the port and baud (default 921600; firmware built with `USE_WIFI 0`).
3. Capture starts automatically. The stats panel shows link health; sample rate, buffers and
   dropped packets come from the firmware's once-per-second STATS frame.
4. Press **Space** (or the Run button) to stop / start a new capture.

### No hardware?

*File > Open Demo Stream* loads `stream.bin` (10 deliberate gaps, 3,352,000 samples).

### Self-test with two jumpers

GPIO22 to GPIO23 and GPIO2 to GPIO21 (CH0): CH0 should show a 10 kHz square wave
(100 us period, 50 % duty) at about 100 frames/s.

## Keyboard

| Key | Action |
|---|---|
| Space | Run / Stop |
| C | Show / hide cursors |
| F | Fit all |
| Ctrl+M | Measurements |
| Ctrl+O | Open stream file |
| Ctrl+Shift+C | Connect |

## How it works

```
 TCPSource / SerialSource  (background thread: only reads bytes)
            |  queue.Queue  (bounded: a slow GUI back-pressures the TCP socket)
            v
 GUI thread, QTimer ~30 Hz:  FrameParser -> TimelineBuilder -> Timeline -> WaveformView
                              (resync, CRC)   (gaps, restarts)  (compact edges)
```

The reader thread never touches the parser or any widget, so no locking is needed and the GUI
cannot freeze on the network. The trigger is evaluated per DATA frame.

Gap rule: a frame's `lost_before` samples, plus any hole between the previous frame's end and its
`start_sample`, are the unknown span **before** that frame's `start_sample`.

## Files

| File | Purpose |
|---|---|
| `main.py` | Window, waveform view, panels, live pump, trigger/cursor UI |
| `parser.py` | Frame parser (resync, CRC16, gaps) and the TCP / serial sources |
| `timeline.py` | Compact per-channel edge storage, gaps, restarts, history trimming |
| `trigger.py` | Software trigger |
| `measurements.py` | Frequency, duty, pulse widths, cursor measurements |
| `export.py` | VCD, CSV, raw stream recorder |
| `csv_recording.py` | Continuous CSV recorder, offline CSV replay, and a small command-line converter |
| `test_csv_recording.py` | CSV recording replays to exactly the same timeline as decoding the raw stream |
| `test_roundtrip.py` | Firmware C++ stream decoded by this app and compared sample by sample (needs g++) |
| `waveform_viewer.py` | Deprecated standalone viewer (superseded by `main.py`), kept for reference |
| `stream.bin` | Recorded demo stream with deliberate gaps |

## Tests

```bash
python test_parser.py && python test_timeline.py && python test_features.py && python test_csv_recording.py && python test_roundtrip.py   # roundtrip needs g++
QT_QPA_PLATFORM=offscreen python test_gui.py     # end-to-end, simulated ESP32 on localhost
```

`test_gui.py` starts a fake ESP32 on a local TCP socket and checks that live capture does not
block the GUI, reaches the waveform, survives Stop/Run, reconnects, triggers and records. It is
skipped if PyQt6 is not installed.

## Troubleshooting

- **Cannot connect**: same WiFi as the ESP32 (2.4 GHz)? IP correct (it can change after a reset)?
  Only one client can be connected at a time: close `la_decode.py` first.
- **"Connected, but no data"**: the firmware sends a heartbeat about every 20 ms; silence for
  2 s means the firmware has stalled or the link is half-open.
- **Orange counters** (lost buffers, TX dropped, missing frames): the link or the signal rate is
  too high for the transport; the affected spans appear as gaps.
- **No waveform**: press Fit All (F); check the channel boxes are ticked.
- **Serial option fails**: `pip install pyserial`.
