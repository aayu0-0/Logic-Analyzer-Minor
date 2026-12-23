#!/usr/bin/env python3
"""Rebuild a captured waveform from a CSV recording, sample by sample.

Standalone: needs only Python 3.8+ and numpy (matplotlib is optional, for --plot).
It does not import any other file of this project, so you can copy it next to a CSV on any
computer.  The CSV comes from File > Record CSV While Connected (see csv_recording.py for the
format).

    python recreate_waveform.py capture.csv                        # summary + measurements
    python recreate_waveform.py capture.csv --window 0 0.002 --plot wave.png   # seconds from the recording start
    python recreate_waveform.py capture.csv --window 0 0.01 --samples wave.npy

In the rebuilt array, row i is sample i of the window and column c is channel c:
0 / 1 = the level, -1 = unknown (the packet carrying it was lost).

As a library:
    rec = load("capture.csv")
    w   = rebuild(rec, 0, 100_000)       # shape (100000, 8), values 0 / 1 / -1
"""
import argparse
import csv
import sys
from dataclasses import dataclass, field
from typing import Dict, List, Tuple

import numpy as np

CHANNELS = 8


@dataclass
class Recording:
    sample_hz: int = 5_000_000
    start: int = 0                                         # first sample recorded (board time: a recording usually begins mid-run)
    end: int = 0                                           # sample just past the last one recorded
    edges: Dict[int, Tuple[np.ndarray, np.ndarray]] = field(default_factory=dict)   # ch -> (samples, levels)
    gaps: List[Tuple[int, int]] = field(default_factory=list)                        # [start, end) unknown


def load(path: str) -> Recording:
    """Read a CSV recording written by the logic analyzer app."""
    rec = Recording()
    marker = None
    samples: Dict[int, List[int]] = {}
    levels: Dict[int, List[int]] = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = csv.reader(line for line in f if not line.startswith("#"))
        header = next(rows, None)
        if not header or header[0].strip().lower() != "kind":
            raise ValueError("not a CSV recording (first column must be 'kind')")
        for row in rows:
            if not row:
                continue
            kind = row[0]
            if kind == "E":                                  # edge: channel row[3] became row[4] at sample row[1]
                ch = int(row[3])
                samples.setdefault(ch, []).append(int(row[1]))
                levels.setdefault(ch, []).append(int(row[4]))
            elif kind == "G":                                # gap: samples row[1] .. row[5]-1 are unknown
                rec.gaps.append((int(row[1]), int(row[5])))
            elif kind == "S":                                # where the recording began
                marker = int(row[1])
            elif kind == "H":                                # sample rate
                rec.sample_hz = int(row[4])
            elif kind == "T":                                # end of recording
                rec.end = max(rec.end, int(row[1]))
    for ch in samples:
        rec.edges[ch] = (np.array(samples[ch], dtype=np.int64), np.array(levels[ch], dtype=np.uint8))
        rec.end = max(rec.end, int(samples[ch][-1]) + 1)
    for _, stop in rec.gaps:
        rec.end = max(rec.end, stop)
    rec.gaps.sort()
    firsts = [int(s[0]) for s, _ in rec.edges.values()] + [g0 for g0, _ in rec.gaps]
    if marker is not None:
        firsts.append(marker)
    rec.start = min(firsts) if firsts else 0               # older files have no S row: use the first edge or gap
    return rec


def rebuild(rec: Recording, start: int, stop: int) -> np.ndarray:
    """Levels of samples [start, stop) for all channels: shape (stop-start, 8) of int8 (0, 1 or -1)."""
    pos = np.arange(start, stop, dtype=np.int64)
    out = np.zeros((stop - start, CHANNELS), dtype=np.int8)
    for ch, (s, lv) in rec.edges.items():
        if ch >= CHANNELS:
            continue
        idx = np.searchsorted(s, pos, side="right") - 1          # last edge at or before each sample
        before_first = 1 - int(lv[0])                            # edges alternate, so the level before the first one
        out[:, ch] = np.where(idx >= 0, lv[np.clip(idx, 0, None)], before_first)
    for g0, g1 in rec.gaps:                                      # lost samples are unknown, not 0
        a, b = max(g0, start) - start, min(g1, stop) - start
        if a < b:
            out[a:b, :] = -1
    return out


def measure(rec: Recording, ch: int, start: int, stop: int):
    """(frequency Hz, duty %, periods used) from complete rising-to-rising periods inside the window."""
    if ch not in rec.edges:
        return None
    s, lv = rec.edges[ch]
    keep = (s >= start) & (s < stop)
    s, lv = s[keep], lv[keep]
    rises, falls = s[lv == 1], s[lv == 0]
    periods, highs = [], []
    for a, b in zip(rises[:-1], rises[1:]):
        if any(g0 < b and g1 > a for g0, g1 in rec.gaps):        # skip periods that touch lost data
            continue
        f = falls[(falls > a) & (falls < b)]
        if len(f):
            periods.append(b - a)
            highs.append(f[0] - a)
    if not periods:
        return None
    p = float(np.mean(periods))
    return rec.sample_hz / p, 100.0 * float(np.mean(highs)) / p, len(periods)


def plot(rec: Recording, start: int, stop: int, path: str) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    w = rebuild(rec, start, stop)
    t = (np.arange(start, stop) - start) / rec.sample_hz * 1e3               # milliseconds from the window start
    fig, ax = plt.subplots(figsize=(11, 5))
    for ch in range(CHANNELS):
        y = np.where(w[:, ch] < 0, np.nan, w[:, ch]) * 0.7 + ch
        ax.step(t, y, where="post", linewidth=1)
    for g0, g1 in rec.gaps:
        if g1 > start and g0 < stop:
            ax.axvspan((max(g0, start) - start) / rec.sample_hz * 1e3, (min(g1, stop) - start) / rec.sample_hz * 1e3,
                       color="grey", alpha=0.35, label="lost (unknown)")
    ax.set_yticks([c + 0.35 for c in range(CHANNELS)])
    ax.set_yticklabels([f"CH{c}" for c in range(CHANNELS)])
    ax.set_xlabel(f"time (ms) from board time {start / rec.sample_hz:,.4f} s")
    ax.set_title(f"Rebuilt from CSV: samples {start:,} to {stop:,} at {rec.sample_hz / 1e6:g} MHz")
    h, l = ax.get_legend_handles_labels()
    if h:
        ax.legend(h[:1], l[:1], loc="upper right")
    fig.tight_layout()
    fig.savefig(path, dpi=110)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Rebuild a waveform from a CSV recording.")
    ap.add_argument("csv")
    ap.add_argument("--window", nargs=2, type=float, metavar=("START_S", "STOP_S"),
                    help="time window in seconds FROM THE START OF THE RECORDING (default: the first 2 ms)")
    ap.add_argument("--plot", metavar="PNG", help="save a picture of the window")
    ap.add_argument("--samples", metavar="NPY", help="save the rebuilt (samples x 8) array of the window")
    args = ap.parse_args(argv)
    try:
        rec = load(args.csv)
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    lost = sum(b - a for a, b in rec.gaps)
    length = (rec.end - rec.start) / rec.sample_hz
    print(f"{args.csv}: {rec.sample_hz:,} Hz, {rec.end - rec.start:,} samples = {length:.4f} s long, "
          f"{sum(len(s) for s, _ in rec.edges.values()):,} edges, {len(rec.gaps)} gaps ({lost:,} samples unknown)")
    print(f"  recording starts at board time {rec.start / rec.sample_hz:,.4f} s (the ESP32 had been running that long)")
    t0, t1 = args.window if args.window else (0.0, 0.002)
    start = rec.start + max(0, int(round(t0 * rec.sample_hz)))
    stop = min(rec.end, rec.start + int(round(t1 * rec.sample_hz)))
    if stop <= start:
        print(f"error: empty window: the recording is only {length:.4f} s long, "
              f"so --window must lie between 0 and {length:.4f}", file=sys.stderr)
        return 1
    for ch in sorted(rec.edges):
        m = measure(rec, ch, start, stop)
        print(f"  CH{ch}: " + (f"{m[0]:,.1f} Hz, duty {m[1]:.1f}% ({m[2]} periods)" if m else
                               f"{len(rec.edges[ch][0])} edge(s), no complete period in the window"))
    if args.samples:
        np.save(args.samples, rebuild(rec, start, stop))
        print(f"wrote {args.samples}")
    if args.plot:
        plot(rec, start, stop, args.plot)
        print(f"wrote {args.plot}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
