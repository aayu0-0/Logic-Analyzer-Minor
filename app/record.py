#!/usr/bin/env python3
"""Continuous recorder for record mode, 1 to 6 channels.

    python record.py COM5                      # tick the channels in the window
    python record.py --open capture_*.bin      # view saved channels

Drag or scroll to look back and zoom. F = follow live data, A = show everything.
One file per channel: raw little-endian uint16 millivolts, 65535 = lost sample.
Changing the channel selection starts new files.
"""
import argparse
import os
import queue
import re
import struct
import threading
import time

import numpy as np

PINS = (32, 33, 34, 35, 36, 39)
ADC_CH = (4, 5, 6, 7, 0, 3)  # ADC1 channel for each pin
N = 256
FRAME = 7 + 2 * N + 1
DETAIL = 400_000             # longer views use the 1 ms overview
GAP = 65535


def total_rate(mask):        # must match the firmware
    return 20000 if bin(mask).count("1") == 1 else 40000


def parse(buf: bytearray):
    """Return [(mask, index, samples), ...] and consume them from buf."""
    out = []
    while True:
        i = buf.find(b"\xa5\x5b")
        if i < 0:
            del buf[:-1]
            return out
        del buf[:i]
        if len(buf) < FRAME:
            return out
        if sum(buf[2:FRAME - 1]) & 0xFF != buf[FRAME - 1]:
            del buf[:1]
            continue
        mask, idx = struct.unpack_from("<BI", buf, 2)
        out.append((mask, idx, np.frombuffer(bytes(buf[7:FRAME - 1]), "<u2")))
        del buf[:FRAME]


class Store:
    """Full data on disk; a small min/max overview in RAM."""

    def __init__(self, path, mode, rate):
        self.path, self.count = path, 0
        self.rate, self.step = rate, max(2, round(rate / 1000))
        self.file = open(path, mode)
        self.over = np.empty(1 << 16, "<u2")
        self.used = 0
        self.rest = np.empty(0, "<u2")

    def add(self, x, write=True):
        if write:
            self.file.write(x.tobytes())
        self.count += len(x)
        x = np.concatenate((self.rest, x))
        n = len(x) // self.step
        self.rest = x[n * self.step:]
        if not n:
            return
        block = x[:n * self.step].reshape(n, self.step)
        while self.used + 2 * n > len(self.over):
            self.over = np.resize(self.over, 2 * len(self.over))
        self.over[self.used:self.used + 2 * n:2] = block.min(axis=1)
        self.over[self.used + 1:self.used + 2 * n:2] = block.max(axis=1)
        self.used += 2 * n

    def view(self, t0, t1):
        """(time_s, volts) for the visible range."""
        a = max(0, int(t0 * self.rate))
        b = min(self.count, int(t1 * self.rate) + 1)
        if b <= a:
            return np.empty(0), np.empty(0)
        if b - a <= DETAIL:
            self.file.flush()
            y = np.fromfile(self.path, "<u2", count=b - a, offset=2 * a)
            t = (a + np.arange(len(y))) / self.rate
        else:
            i, j = a // self.step * 2, min(self.used, b // self.step * 2)
            y = self.over[i:j]
            t = (i // 2 + np.arange(j - i) // 2) * self.step / self.rate
        v = y / 1000.0
        v[y == GAP] = np.nan
        return t, v


def reader(ser, q, stop, want):
    buf, expected, mask, asked = bytearray(), None, None, time.time()
    while not stop.is_set():
        # Repeat the request until the board obeys (it reboots when the port opens).
        if mask != want[0] and time.time() - asked > 0.5:
            ser.write(b"C%d\n" % want[0])
            asked = time.time()
        buf.extend(ser.read(2048))
        for mask, idx, x in parse(buf):
            if mask != want[0]:
                expected = None
                continue
            lost = 0
            if expected is not None and 0 < idx - expected < 400_000:
                lost = idx - expected
            expected = idx + N
            q.put((mask, lost, x))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("port", nargs="?")
    ap.add_argument("--open", dest="paths", nargs="+")
    args = ap.parse_args()
    if not args.port and not args.paths:
        ap.error("give a serial port or --open FILES")

    import pyqtgraph as pg
    from pyqtgraph.Qt import QtCore, QtWidgets

    app = pg.mkQApp("ESP32 recorder")
    root = QtWidgets.QWidget()
    layout = QtWidgets.QVBoxLayout(root)
    row = QtWidgets.QHBoxLayout()
    win = pg.PlotWidget()
    layout.addLayout(row)
    layout.addWidget(win)
    win.addLegend()
    win.setLabel("left", "Voltage", units="V")
    win.setLabel("bottom", "Time", units="s")
    win.setYRange(0, 3.3)

    q, stop = queue.Queue(), threading.Event()
    want = [1 << 2]                     # GPIO34
    channels = {}                       # pin index -> (Store, curve)
    follow, dirty = not args.paths, True

    def add_channel(i, path, mode, rate):
        curve = win.plot(pen=pg.intColor(i, 6), name=f"GPIO{PINS[i]}")
        curve.setDownsampling(auto=True, method="peak")
        channels[i] = (Store(path, mode, rate), curve)

    def close_channels():
        for store, curve in channels.values():
            store.file.close()
            win.removeItem(curve)
        channels.clear()

    def start(mask):
        close_channels()
        want[0] = mask
        picked = [i for i in range(6) if mask >> i & 1]
        rate = total_rate(mask) / len(picked)
        stamp = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}"
        for i in picked:
            add_channel(i, f"capture_{stamp}_gpio{PINS[i]}_{int(rate)}hz.bin", "wb", rate)

    def toggled():
        mask = sum(1 << i for i, b in enumerate(boxes) if b.isChecked())
        if not mask:                    # keep at least one channel
            boxes[2].setChecked(True)
        elif mask != want[0]:
            start(mask)
            go_live()

    def manual(*_):
        nonlocal follow, dirty
        follow, dirty = False, True

    def go_live():
        nonlocal follow, dirty
        follow, dirty = not args.paths, True

    def end_time():
        return max((s.count / s.rate for s, _ in channels.values()), default=0)

    def show_all():
        manual()
        win.setXRange(0, end_time() or 1)

    boxes = []
    if args.paths:
        for n, path in enumerate(args.paths):
            m = re.search(r"gpio(\d+)_(\d+)hz", os.path.basename(path))
            i, rate = (PINS.index(int(m[1])), float(m[2])) if m else (n % 6, 20000.0)
            add_channel(i, path, "rb", rate)
            store = channels[i][0]
            store.add(np.fromfile(path, "<u2"), write=False)
        win.setXRange(0, end_time() or 1)
    else:
        import serial
        for i, pin in enumerate(PINS):
            box = QtWidgets.QCheckBox(f"GPIO{pin}")
            box.setChecked(i == 2)
            box.toggled.connect(toggled)
            row.addWidget(box)
            boxes.append(box)
        ser = serial.Serial(args.port, 921600, timeout=0.05)
        start(want[0])
        thread = threading.Thread(target=reader, args=(ser, q, stop, want), daemon=True)
        thread.start()

    win.getViewBox().sigRangeChangedManually.connect(manual)
    keys = [pg.QtGui.QShortcut(pg.QtGui.QKeySequence(k), root, fn)
            for k, fn in (("F", go_live), ("A", show_all))]

    def update():
        nonlocal dirty
        new = False
        while not q.empty():
            mask, lost, x = q.get()
            if mask != want[0]:
                continue
            for i, (store, _) in channels.items():
                if lost:
                    store.add(np.full(lost // len(channels), GAP, "<u2"))
                store.add(x[x >> 12 == ADC_CH[i]] & 0x0FFF)
            new = True
        if new and follow:
            end = end_time()
            win.setXRange(max(0, end - 5), end, padding=0)
        if dirty or (new and follow):
            for store, curve in channels.values():
                curve.setData(*store.view(*win.viewRange()[0]), connect="finite")
            dirty = False
        root.setWindowTitle(f"ESP32 recorder: {end_time():.1f} s")

    timer = QtCore.QTimer()
    timer.timeout.connect(update)
    timer.start(100)
    root.resize(1000, 600)
    root.show()
    app.exec()

    stop.set()
    if args.port:
        thread.join(1)
        ser.close()
    close_channels()


if __name__ == "__main__":
    main()
