#!/usr/bin/env python3
"""One window for every mode of the ESP32 scope.   Shown as the "Analog scope" tab of app.py.

Pick the mode in the window; the board switches by itself, no re-upload.
Wheel or drag = left/right only.   Shift+wheel = up/down only.
Ctrl+wheel = change time/div.      V/div and time/div set the resolution.
Space = pause, F = back to live view, A = show all time.
Recordings are deleted on close or restart unless "Keep recordings" is ticked.
"""
import os
import sys
import time
from array import array
from bisect import bisect_left

import numpy as np
import pyqtgraph as pg
import serial
from pyqtgraph.Qt import QtCore, QtWidgets
from serial.tools import list_ports

import record
import scope
from slow import Counter

FAST, SLOW, RECORD, SELFTEST = range(4)

# seconds per division (10 divisions across), 1-2-5 steps
TDIVS = [m * 10.0 ** e for e in range(-5, 1) for m in (1, 2, 5)][2:]
VDIVS = [0.05, 0.1, 0.2, 0.5, 1.0]      # volts per division (7 divisions high)
DEFAULT_TDIV = {FAST: 5e-3, SLOW: 2.0, RECORD: 10e-3}
SMOOTH = [1, 5, 21, 101]                # median filter width, samples


def label(value, unit):
    if value < 1e-3:
        return f"{value * 1e6:g} \u00b5{unit}/div"
    if value < 1:
        return f"{value * 1e3:g} m{unit}/div"
    return f"{value:g} {unit}/div"


def smooth(v, width):
    """Median filter: removes spikes, keeps edges sharp. Display only."""
    if width < 2 or len(v) < width or len(v) > record.DETAIL:
        return v
    padded = np.pad(v, width // 2, mode="edge")
    windows = np.lib.stride_tricks.sliding_window_view(padded, width)
    return np.concatenate([np.median(windows[i:i + 20000], axis=1)
                           for i in range(0, len(v), 20000)])


class ScopeView(pg.ViewBox):
    """The mouse moves one axis at a time and never zooms freely."""
    panX = QtCore.Signal(float)     # fraction of the visible width
    panY = QtCore.Signal(int)       # wheel notches
    zoomX = QtCore.Signal(int)

    def __init__(self):
        super().__init__(enableMenu=False)

    def wheelEvent(self, ev, axis=None):
        ev.accept()
        step = 1 if ev.delta() > 0 else -1
        mods = ev.modifiers()
        if mods & QtCore.Qt.KeyboardModifier.ControlModifier:
            self.zoomX.emit(-step)
        elif mods & QtCore.Qt.KeyboardModifier.ShiftModifier:
            self.panY.emit(step)
        else:
            self.panX.emit(-0.1 * step)

    def mouseDragEvent(self, ev, axis=None):
        ev.accept()
        if ev.button() == QtCore.Qt.MouseButton.LeftButton:
            self.panX.emit((ev.lastPos().x() - ev.pos().x()) / max(self.width(), 1))


class App(QtWidgets.QWidget):
    def __init__(self, port=None):
        super().__init__()
        self.ser, self.log, self.channels = None, None, {}
        self.buf = bytearray()
        self.sent = 0.0

        layout = QtWidgets.QVBoxLayout(self)
        top = QtWidgets.QHBoxLayout()
        layout.addLayout(top)
        self.ports = QtWidgets.QComboBox()
        self.scanned = 0.0
        self.port_arg = port
        self.refresh_ports(port)
        self.connect_btn = QtWidgets.QPushButton("Connect")
        self.mode = QtWidgets.QComboBox()
        self.mode.addItems(["Fast (200 kS/s bursts)", "Slow (1 kS/s)", "Record (1-6 channels)",
                            "Self-test (jumper 25-34)"])
        self.wave = QtWidgets.QCheckBox("Test wave on GPIO25")
        self.csv = QtWidgets.QCheckBox("Save CSV (fast/slow)")
        self.keep = QtWidgets.QCheckBox("Keep recordings")
        for w in (self.ports, self.connect_btn, self.mode, self.wave, self.csv, self.keep):
            top.addWidget(w)
        top.addStretch()

        self.tdiv = QtWidgets.QComboBox()
        for t in TDIVS:
            self.tdiv.addItem(label(t, "s"), t)
        self.vdiv = QtWidgets.QComboBox()
        for v in VDIVS:
            self.vdiv.addItem(label(v, "V"), v)
        self.vdiv.setCurrentIndex(VDIVS.index(0.5))
        self.filter = QtWidgets.QComboBox()
        for w in SMOOTH:
            self.filter.addItem("Filter off" if w == 1 else f"Filter {w} samples", w)
        self.scale_bar = QtWidgets.QWidget()
        bar = QtWidgets.QHBoxLayout(self.scale_bar)
        bar.setContentsMargins(0, 0, 0, 0)
        for w in (QtWidgets.QLabel("Time"), self.tdiv, QtWidgets.QLabel("Volts"), self.vdiv,
                  self.filter,
                  QtWidgets.QLabel("Wheel: left/right   Shift+wheel: up/down   Ctrl+wheel: time/div")):
            bar.addWidget(w)
        bar.addStretch()
        layout.addWidget(self.scale_bar)

        row = QtWidgets.QHBoxLayout()
        layout.addLayout(row)
        self.boxes = []
        for i, pin in enumerate(record.PINS):
            box = QtWidgets.QCheckBox(f"GPIO{pin}")
            box.setChecked(i == 2)
            box.toggled.connect(self.channels_changed)
            row.addWidget(box)
            self.boxes.append(box)
        row.addStretch()

        self.status = QtWidgets.QLabel("COM not connected")
        layout.addWidget(self.status)
        view = ScopeView()
        self.plot = pg.PlotWidget(viewBox=view)
        self.plot.hideButtons()
        self.plot.showGrid(x=True, y=True, alpha=0.3)
        view.panX.connect(self.pan_x)
        view.panY.connect(self.pan_y)
        view.zoomX.connect(self.zoom_x)
        self.v_low = -0.1
        self.plot.addLegend()
        self.plot.setLabel("left", "Voltage", units="V")
        self.plot.setLabel("bottom", "Time", units="s")
        layout.addWidget(self.plot)
        self.text = QtWidgets.QPlainTextEdit(readOnly=True)
        self.text.setStyleSheet("font-family: monospace")
        layout.addWidget(self.text)

        self.tdiv.currentIndexChanged.connect(self.tdiv_changed)
        self.vdiv.currentIndexChanged.connect(self.vdiv_changed)
        self.filter.currentIndexChanged.connect(self.redraw)
        self.connect_btn.clicked.connect(self.toggle_port)
        self.mode.currentIndexChanged.connect(self.reset)
        self.csv.toggled.connect(self.open_log)
        self.wave.toggled.connect(lambda _: self.send())
        self.keys = [pg.QtGui.QShortcut(pg.QtGui.QKeySequence(k), self, fn)
                     for k, fn in (("Space", self.pause), ("F", self.live), ("A", self.show_all))]
        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self.update_data)
        self.timer.start(50)
        self.reset()

    def refresh_ports(self, select=None):
        """Keep the port list current, so a board plugged in later shows up."""
        self.scanned = time.time()
        found = [p.device for p in list_ports.comports()]
        if self.port_arg and self.port_arg not in found:
            found.append(self.port_arg)
        if found != [self.ports.itemText(i) for i in range(self.ports.count())]:
            current = select or self.ports.currentText()
            self.ports.clear()
            self.ports.addItems(found)
            if current in found:
                self.ports.setCurrentText(current)
        elif select:
            self.ports.setCurrentText(select)

    def mask(self):
        return sum(1 << i for i, b in enumerate(self.boxes) if b.isChecked())

    def toggle_port(self):
        if self.ser:
            self.disconnect_port()
            return
        self.refresh_ports()
        name = self.ports.currentText()
        if not name:
            self.not_connected("No COM port found. Plug in the ESP32.")
            return
        try:
            ser = serial.Serial(timeout=0, write_timeout=0.5)
            ser.port, ser.baudrate = name, 921600
            ser.dtr = ser.rts = False      # do not reset the board on open
            ser.open()
            self.ser = ser
        except (OSError, ValueError) as e:
            self.not_connected(f"Could not open {name}. Check the cable and close any serial monitor.\n\n{e}")
            return
        self.connect_btn.setText("Disconnect")
        self.reset()

    def not_connected(self, detail):
        self.status.setText("COM not connected")
        QtWidgets.QMessageBox.warning(self, "COM not connected", detail)

    def disconnect_port(self, message="COM not connected"):
        if self.ser:
            try:
                self.ser.close()
            except OSError:
                pass
            self.ser = None
        self.connect_btn.setText("Connect")
        self.status.setText(message)

    def send(self):
        """Tell the board what we want. Repeated, because it reboots on a mode change."""
        if not self.ser:
            return
        try:
            self.ser.write(b"M%d %d %d\n" % (self.mode.currentIndex(), self.mask(),
                                             self.wave.isChecked()))
        except OSError:  # includes SerialException: cable pulled
            self.disconnect_port("COM not connected (connection lost)")
        self.sent = time.time()

    def reset(self, *_):
        """Fresh plot and buffers for the selected mode."""
        mode = self.mode.currentIndex()
        self.close_channels()
        self.plot.clear()
        self.text.clear()
        self.buf.clear()
        self.times, self.data = array("d"), array("f")
        self.counter, self.expected = Counter(), None
        self.paused, self.follow, self.dirty = False, True, False
        for box in self.boxes:
            box.setVisible(mode == RECORD)
        self.plot.setVisible(mode != SELFTEST)
        self.scale_bar.setVisible(mode != SELFTEST)
        self.volts, self.zero = None, 0
        self.text.setVisible(mode == SELFTEST)
        self.plot.disableAutoRange()
        self.status.setText("Waiting for data" if self.ser else "COM not connected")

        if mode == RECORD:
            picked = [i for i in range(6) if self.mask() >> i & 1]
            rate = record.total_rate(self.mask()) / len(picked)
            stamp = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}"
            for i in picked:
                curve = self.plot.plot(pen=pg.intColor(i, 6), name=f"GPIO{record.PINS[i]}")
                if self.ser:  # files are only created while connected
                    path = f"capture_{stamp}_gpio{record.PINS[i]}_{int(rate)}hz.bin"
                    self.channels[i] = (record.Store(path, "wb", rate), curve)
        else:
            self.curve = self.plot.plot(pen="y")
            self.curve.setDownsampling(auto=True, method="peak")
            self.curve.setClipToView(True)
        for item in self.plot.listDataItems():
            item.setDownsampling(auto=True, method="peak")
        if mode != SELFTEST:
            self.tdiv.blockSignals(True)
            self.tdiv.setCurrentIndex(TDIVS.index(min(TDIVS, key=lambda t: abs(t - DEFAULT_TDIV[mode]))))
            self.tdiv.blockSignals(False)
            self.apply_y()
            self.home_x()
        self.open_log()
        self.send()

    def close_channels(self):
        """Close the capture files and delete them, unless they are to be kept."""
        for store, _ in self.channels.values():
            store.file.close()
            if not self.keep.isChecked():
                try:
                    os.remove(store.path)
                except OSError:
                    pass            # e.g. held open by another program
        self.channels = {}

    def channels_changed(self):
        if not self.mask():
            self.boxes[2].setChecked(True)  # keep at least one channel
        elif self.mode.currentIndex() == RECORD:
            self.reset()

    def open_log(self, *_):
        if self.log:
            self.log.close()
            self.log = None
        mode = self.mode.currentIndex()
        if self.csv.isChecked() and mode in (FAST, SLOW):
            name = "fast" if mode == FAST else "slow"
            self.log = open(f"{name}_{time.strftime('%Y%m%d_%H%M%S')}.csv", "w")
            self.log.write("burst,time_s,gpio34_V\n" if mode == FAST else "time_ms,gpio34_mV\n")

    # ---- view: Y is fixed by V/div, X is set by time/div ----
    def end_time(self):
        if self.mode.currentIndex() == SLOW:
            return self.times[-1] if self.times else 0.0
        return max((s.count / s.rate for s, _ in self.channels.values()), default=0.0)

    def bounds(self):
        """First and last time that has data."""
        mode = self.mode.currentIndex()
        if mode == FAST:
            return -self.zero / scope.RATE_HZ, (scope.N - self.zero) / scope.RATE_HZ
        start = self.times[0] if mode == SLOW and self.times else 0.0
        return start, self.end_time()

    def set_x(self, left, span):
        lo, hi = self.bounds()
        left = max(lo, min(left, hi - span))     # no scrolling past the data
        self.plot.setXRange(left, left + span, padding=0)

    def home_x(self):
        """Live view: trigger near the left (fast), newest data at the right (others)."""
        t = self.tdiv.currentData()
        self.plot.getAxis("bottom").setTickSpacing(t, t / 5)
        if self.mode.currentIndex() == FAST:
            self.plot.setXRange(-t, 9 * t, padding=0)
        else:
            left = max(self.bounds()[0], self.end_time() - 10 * t)
            self.plot.setXRange(left, left + 10 * t, padding=0)
        self.dirty = True

    def apply_y(self):
        v = self.vdiv.currentData()
        self.plot.getAxis("left").setTickSpacing(v, v / 5)
        self.plot.setYRange(self.v_low, self.v_low + 7 * v, padding=0)

    def clamp_low(self, low):
        v = self.vdiv.currentData()
        return max(-0.2 * v, min(low, max(-0.2 * v, 3.5 - 7 * v)))

    def pan_x(self, fraction):
        a, b = self.plot.viewRange()[0]
        if self.mode.currentIndex() != FAST:
            self.follow = False
        self.set_x(a + fraction * (b - a), b - a)
        self.dirty = True
        if self.mode.currentIndex() == SLOW:
            self.draw_slow()

    def pan_y(self, notches):
        self.v_low = self.clamp_low(self.v_low + notches * self.vdiv.currentData() / 2)
        self.apply_y()

    def zoom_x(self, step):
        self.tdiv.setCurrentIndex(max(0, min(self.tdiv.currentIndex() + step, len(TDIVS) - 1)))

    def tdiv_changed(self, *_):
        t = self.tdiv.currentData()
        if self.follow and not self.paused:
            self.home_x()
        else:                                   # looking back: zoom about the centre
            a, b = self.plot.viewRange()[0]
            self.plot.getAxis("bottom").setTickSpacing(t, t / 5)
            self.set_x((a + b) / 2 - 5 * t, 10 * t)
        self.redraw()

    def vdiv_changed(self, *_):
        a, b = self.plot.viewRange()[1]
        v = self.vdiv.currentData()
        self.v_low = self.clamp_low((a + b) / 2 - 3.5 * v)
        self.apply_y()

    def redraw(self, *_):
        mode = self.mode.currentIndex()
        if mode == FAST:
            self.draw_fast()
        elif mode == SLOW:
            self.draw_slow()
        elif mode == RECORD:
            self.draw_record()

    def draw_fast(self):
        if self.volts is not None:
            self.curve.setData((np.arange(scope.N) - self.zero) / scope.RATE_HZ,
                               smooth(self.volts, self.filter.currentData()))

    def draw_slow(self):
        if not self.times:
            return
        a, b = self.plot.viewRange()[0]
        i = max(0, bisect_left(self.times, a) - 1)
        j = bisect_left(self.times, b) + 1
        self.curve.setData(np.array(self.times[i:j]),
                           smooth(np.array(self.data[i:j]), self.filter.currentData()))

    def draw_record(self):
        a, b = self.plot.viewRange()[0]
        for store, curve in self.channels.values():
            t, v = store.view(a, b)
            if (b - a) * store.rate <= record.DETAIL:
                v = smooth(v, self.filter.currentData())
            curve.setData(t, v, connect="finite")
        self.dirty = False

    def pause(self):
        self.paused = not self.paused
        if not self.paused:
            self.live()
        else:
            self.follow = False

    def live(self):
        self.paused, self.follow = False, True
        self.v_low = self.clamp_low(-0.1)
        self.apply_y()
        self.home_x()
        self.redraw()

    def show_all(self):
        if self.mode.currentIndex() == SELFTEST:
            return
        self.follow = False
        lo, hi = self.bounds()
        self.plot.getAxis("bottom").setTickSpacing()    # automatic ticks
        self.plot.setXRange(lo, hi if hi > lo else lo + 1, padding=0)
        self.redraw()

    def update_data(self):
        if not self.ser:
            if time.time() - self.scanned > 1:
                self.refresh_ports()
            return
        if time.time() - self.sent > 0.5:
            self.send()
        if not self.ser:
            return
        try:
            self.buf.extend(self.ser.read(self.ser.in_waiting or 1))
        except OSError:
            self.disconnect_port("COM not connected (connection lost)")
            return
        (self.fast, self.slow, self.record, self.selftest)[self.mode.currentIndex()]()

    def fast(self):
        for num, mv in scope.parse(self.buf):
            if self.paused:
                continue
            volts = [m / 1000 for m in mv]
            self.volts = np.array(volts)
            # trigger on the filtered wave so a spike cannot move the picture
            clean = smooth(self.volts, self.filter.currentData()).tolist()
            self.zero = scope.trigger_index(clean)
            self.draw_fast()
            hz = scope.frequency(clean)
            self.status.setText(f"burst {num}" + ("" if hz is None else f": {hz:.1f} Hz"))
            if self.log:
                self.log.writelines(f"{num},{i / scope.RATE_HZ:.6f},{v:.3f}\n"
                                    for i, v in enumerate(volts))

    def lines(self):
        *lines, rest = self.buf.split(b"\n")
        self.buf[:] = rest[-4096:]
        return lines

    def slow(self):
        new = False
        for line in self.lines():
            try:
                ms, mv = map(int, line.split(b","))
            except ValueError:
                continue
            sec = ms / 1000
            if self.times and sec < self.times[-1]:  # board restarted
                self.times, self.data = array("d"), array("f")
            self.times.append(sec)
            self.data.append(mv / 1000)
            self.counter.add(mv / 1000)
            new = True
            if self.log:
                self.log.write(f"{ms},{mv}\n")
        if new:
            if self.follow:
                self.home_x()
                self.draw_slow()
            self.status.setText(f"{self.data[-1]:.2f} V   pulses: {self.counter.count}")

    def record(self):
        new = False
        for mask, idx, x in record.parse(self.buf):
            if mask != self.mask():
                continue
            lost = 0
            if self.expected is not None and 0 < idx - self.expected < 400_000:
                lost = idx - self.expected
            self.expected = idx + record.N
            for i, (store, _) in self.channels.items():
                if lost:
                    store.add(np.full(lost // len(self.channels), record.GAP, "<u2"))
                store.add(x[x >> 12 == record.ADC_CH[i]] & 0x0FFF)
            new = True
        if not self.channels:
            return
        end = max(s.count / s.rate for s, _ in self.channels.values())
        if new and self.follow:
            self.home_x()
        if self.dirty:
            self.draw_record()
        if new:
            self.status.setText(f"recording: {end:.1f} s")

    def selftest(self):
        for line in self.lines():
            line = line.decode("ascii", "ignore").rstrip()
            if line.startswith(("code", " ", "SELF")):
                self.text.appendPlainText(line)
                self.status.setText("Self-test running")

    def closeEvent(self, event):
        self.disconnect_port()
        self.close_channels()
        if self.log:
            self.log.close()
        event.accept()
