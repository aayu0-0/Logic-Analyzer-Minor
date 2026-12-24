#!/usr/bin/env python3
"""Live plot and CSV log for the ESP32 ADC streamer (GPIO34).

    python scope.py COM5                 # or /dev/ttyUSB0
    python scope.py COM5 --csv log.csv
"""
import argparse
import struct
import sys

RATE_HZ = 200000        # must match the firmware
N = 16384               # samples per burst; must match the firmware
FRAME = 6 + 2 * N + 1


def parse(buf: bytearray):
    """Consume complete frames from buf, return [(burst_number, (mv, ...)), ...]."""
    out = []
    while True:
        i = buf.find(b"\xa5\x5a")
        if i < 0:
            del buf[:-1]            # keep a possible first sync byte
            return out
        del buf[:i]
        if len(buf) < FRAME:
            return out
        if sum(buf[2:FRAME - 1]) & 0xFF != buf[FRAME - 1]:
            del buf[:1]             # bad frame, resync
            continue
        idx, *mv = struct.unpack_from(f"<I{N}H", buf, 2)
        out.append((idx, tuple(mv)))
        del buf[:FRAME]


def frequency(volts):
    """Frequency from rising edges through the mid level, with hysteresis."""
    if not volts:
        return None
    lo, hi = min(volts), max(volts)
    if hi - lo < 0.3:
        return None                 # flat or noise only
    upper, lower = lo + 0.6 * (hi - lo), lo + 0.4 * (hi - lo)
    edges, armed = [], False
    for i, v in enumerate(volts):
        if v < lower:
            armed = True
        elif armed and v > upper:
            edges.append(i)
            armed = False
    if len(edges) < 2:
        return None
    return (len(edges) - 1) * RATE_HZ / (edges[-1] - edges[0])


def trigger_index(volts):
    """Index of the first rising edge through mid level, or 0 if the signal is flat."""
    lo, hi = min(volts), max(volts)
    if hi - lo < 0.3:
        return 0
    armed = False
    for i, v in enumerate(volts):
        if v < lo + 0.4 * (hi - lo):
            armed = True
        elif armed and v > lo + 0.6 * (hi - lo):
            return i
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("port")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--csv")
    ap.add_argument("--ppr", type=int, help="pulses per revolution, to show rpm")
    args = ap.parse_args()

    import serial
    import pyqtgraph as pg
    from pyqtgraph.Qt import QtCore

    ser = serial.Serial(args.port, args.baud, timeout=0)
    log = open(args.csv, "w") if args.csv else None
    if log:
        log.write("burst,time_s,gpio34_V\n")

    app = pg.mkQApp("ESP32 ADC Scope")
    win = pg.PlotWidget()
    win.setLabel("left", "Voltage", units="V")
    win.setLabel("bottom", "Time from trigger", units="s")
    win.setYRange(0, 3.3)
    curve = win.plot(pen="y")
    curve.setDownsampling(auto=True, method="peak")
    curve.setClipToView(True)

    buf = bytearray()
    paused = False

    def toggle():
        nonlocal paused
        paused = not paused

    pg.QtGui.QShortcut(pg.QtGui.QKeySequence("Space"), win, toggle)

    def update():
        buf.extend(ser.read(ser.in_waiting or 1))
        for num, mv in parse(buf):
            if paused:
                continue
            volts = [m / 1000 for m in mv]
            zero = trigger_index(volts)
            curve.setData([(i - zero) / RATE_HZ for i in range(N)], volts)
            hz = frequency(volts)
            title = f"burst {num}" if hz is None else f"burst {num}: {hz:.1f} Hz"
            if hz is not None and args.ppr:
                title += f", {hz * 60 / args.ppr:.0f} rpm"
            win.setTitle(title + "   (Space = pause)")
            if log:
                log.writelines(f"{num},{i / RATE_HZ:.6f},{v:.3f}\n" for i, v in enumerate(volts))

    timer = QtCore.QTimer()
    timer.timeout.connect(update)
    timer.start(50)
    win.show()
    app.exec()
    ser.close()
    if log:
        log.close()


if __name__ == "__main__":
    sys.exit(main())
