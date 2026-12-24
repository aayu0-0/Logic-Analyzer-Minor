#!/usr/bin/env python3
"""Plot with full history and pulse counter for slow mode.   python slow.py COM5

Drag or scroll to look back and zoom. F = follow live data, A = show everything.
"""
import argparse
from array import array


class Counter:
    """Counts rising edges with hysteresis (volts)."""

    def __init__(self, low=1.0, high=2.0):
        self.low, self.high = low, high
        self.count, self.armed = 0, False

    def add(self, v):
        if v < self.low:
            self.armed = True
        elif self.armed and v > self.high:
            self.count += 1
            self.armed = False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("port")
    ap.add_argument("--low", type=float, default=1.0)
    ap.add_argument("--high", type=float, default=2.0)
    ap.add_argument("--csv")
    args = ap.parse_args()

    import numpy as np
    import serial
    import pyqtgraph as pg
    from pyqtgraph.Qt import QtCore

    ser = serial.Serial(args.port, 921600, timeout=0)
    log = open(args.csv, "w") if args.csv else None
    if log:
        log.write("time_ms,gpio34_mV\n")

    app = pg.mkQApp("ESP32 slow mode")
    win = pg.PlotWidget()
    win.setLabel("left", "Voltage", units="V")
    win.setLabel("bottom", "Time", units="s")
    win.setYRange(0, 3.3)
    for level in (args.low, args.high):
        win.addLine(y=level, pen=pg.mkPen("gray", style=QtCore.Qt.PenStyle.DashLine))
    curve = win.plot(pen="y")
    curve.setDownsampling(auto=True, method="peak")
    curve.setClipToView(True)

    times, data = array("d"), array("f")   # whole session, about 43 MB per hour
    follow, offset = True, 0.0

    def stop_following(*_):
        nonlocal follow
        follow = False

    def go_live():
        nonlocal follow
        follow = True
        win.setYRange(0, 3.3)

    def show_all():
        stop_following()
        win.autoRange()

    win.getViewBox().sigRangeChangedManually.connect(stop_following)
    keys = [pg.QtGui.QShortcut(pg.QtGui.QKeySequence(k), win, fn)
            for k, fn in (("F", go_live), ("A", show_all))]
    counter = Counter(args.low, args.high)
    buf = bytearray()

    def update():
        nonlocal offset
        buf.extend(ser.read(ser.in_waiting or 1))
        *lines, rest = buf.split(b"\n")
        buf[:] = rest
        for line in lines:
            try:
                ms, mv = map(int, line.split(b","))
            except ValueError:
                continue                    # partial or boot text
            sec = ms / 1000 + offset
            if times and sec < times[-1]:         # board restarted: keep history
                offset += times[-1] - sec
                sec = times[-1]
            times.append(sec)
            data.append(mv / 1000)
            counter.add(mv / 1000)
            if log:
                log.write(f"{ms},{mv}\n")
        if lines and times:
            curve.setData(np.array(times), np.array(data))
            if follow:
                win.setXRange(max(times[0], times[-1] - 20), times[-1], padding=0)
        now = f"{data[-1]:.2f} V" if data else "waiting"
        win.setTitle(f"{now}   pulses: {counter.count}")

    timer = QtCore.QTimer()
    timer.timeout.connect(update)
    timer.start(50)
    win.show()
    app.exec()
    ser.close()
    if log:
        log.close()


if __name__ == "__main__":
    main()
