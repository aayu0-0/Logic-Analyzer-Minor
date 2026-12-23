#!/usr/bin/env python3
"""Continuous CSV recording and offline replay for the ESP32 Logic Analyzer.

Why this exists
---------------
The app keeps only a rolling window of edges in RAM (File > History Size).  A CSV recording
has no such limit: every edge and every gap is appended to the file as it arrives, so a long
capture can be replayed completely later, with no ESP32 attached.

File format (one self-describing CSV, UTF-8)
--------------------------------------------
Lines starting with ``#`` are comments.  Then a header row and data rows::

    kind,sample,time_ns,channel,value,end_sample,note
    H,,,,5000000,,                 sample rate in Hz (written first, again if it changes)
    S,2065000000,413000000000,,,,  first sample of the recording (board time; a recording started
                                   mid-run does not begin at 0)
    E,1234567,246913400,0,1,,      edge: channel 0 became 1 at sample 1234567
    G,1300000,260000000,,,1360000,reported
                                   gap: samples 1300000 .. 1359999 are unknown
    T,1400000,280000000,,,,        end of the recording (sample just past the last one)

``time_ns`` is derived (sample * 1e9 / sample_hz) and is there for spreadsheets; replay uses
the integer ``sample`` column so nothing is lost to rounding.  Every channel starts at 0 before
its first edge, exactly as in the live app.  A recording that was cut short (no ``T`` row) still
loads.  Size: roughly 26 bytes per edge, so a 10 kHz square wave is about 0.5 MB/s; the raw
stream recorder (File > Record Raw Stream) is about 10x smaller if you do not need a CSV.

Command line (no GUI needed)::

    python csv_recording.py capture.csv                  # print a summary
    python csv_recording.py capture.csv --vcd out.vcd    # convert for GTKWave / PulseView
    python csv_recording.py capture.csv --edges edges.csv --gaps gaps.csv
    python csv_recording.py capture.bin --to-csv capture.csv   # raw stream recording -> CSV
"""

import argparse
import csv
import sys
import time
from typing import List, Optional, Tuple

from export import ExportOptions, export_csv, export_csv_gaps, export_vcd
from parser import FrameParser
from timeline import Timeline, TimelineBuilder

FORMAT_TAG = "# ESP32 Logic Analyzer CSV v1"
COLUMNS = ["kind", "sample", "time_ns", "channel", "value", "end_sample", "note"]

_HISTORY_EDGES = 20_000      # the recorder's private decoder keeps only this many edges per channel
_FLUSH_S = 1.0               # flush to disk about once a second (a crash loses at most that)


class CsvRecorder:
    """Decodes the raw byte stream and appends edges/gaps to a CSV file as they arrive.

    Same interface as ``RawRecorder`` (``write(bytes)``, ``close()``), so it can sit next to it
    in the receive loop.  It has its own parser and timeline, so it is independent of the
    window's capture/trigger state, and its memory use is bounded.
    """

    def __init__(self, path: str):
        self.path = path
        self.rows_written = 0
        self._f = open(path, "w", newline="", encoding="utf-8")
        self._w = csv.writer(self._f, lineterminator="\n")
        self._f.write(FORMAT_TAG + "\n")
        self._f.write("# kinds: H=sample rate, E=edge, G=gap (unknown samples), "
                      "T=end of recording; replay with: python csv_recording.py FILE\n")
        self._w.writerow(COLUMNS)
        self._builder = TimelineBuilder(max_edges=_HISTORY_EDGES)
        self._parser = FrameParser()
        self._parser.on("data", self._on_data)
        self._parser.on("stats", self._builder.handle_stats_frame)
        self._written_to = 0                 # everything before this sample is already in the file
        self._started = False
        self._hz: Optional[int] = None
        self._last_flush = time.monotonic()

    # -- input ----------------------------------------------------------------------
    def write(self, data: bytes) -> None:
        """Feed raw bytes from the ESP32 (any chunking)."""
        if self._f:
            self._parser.feed(data)
            now = time.monotonic()
            if now - self._last_flush >= _FLUSH_S:
                self._f.flush()
                self._last_flush = now

    def resync(self) -> None:
        """Call after a reconnect: the next DATA frame is a new baseline."""
        self._parser.resync()

    # -- output ---------------------------------------------------------------------
    def _on_data(self, frame) -> None:
        self._builder.handle_data_frame(frame)
        self._flush_new()

    def _row(self, row: list) -> None:
        self._w.writerow(row)
        self.rows_written += 1

    def _flush_new(self) -> None:
        tl = self._builder.timeline
        if tl.sample_hz != self._hz:
            self._hz = tl.sample_hz
            self._row(["H", "", "", "", self._hz, "", ""])
        lo, end = self._written_to, tl.end_sample()
        p = tl.sample_period_ns
        if not self._started:
            self._started = True
            self._row(["S", tl._origin_sample, int(tl._origin_sample * p), "", "", "", ""])
        rows: List[Tuple[int, int, list]] = []
        # New edges are exactly those at or after the end of the previous frame.
        for ch, ct in enumerate(tl.channel_timelines):
            samples, levels = ct.arrays(lo, end)
            for s, lv in zip(samples.tolist(), levels.tolist()):
                rows.append((s, 1, ["E", s, int(s * p), ch, lv, "", ""]))
        # New gaps start at or after it too; the list is ordered, so stop at the first old one.
        for g in reversed(tl.gaps):
            if g.start_sample < lo:
                break
            rows.append((g.start_sample, 0,
                         ["G", g.start_sample, int(g.start_sample * p), "", "", g.end_sample, g.reason]))
        rows.sort(key=lambda r: (r[0], r[1]))        # by time; a gap before edges at the same sample
        for _, _, row in rows:
            self._row(row)
        self._written_to = end

    def close(self) -> None:
        if self._f:
            tl = self._builder.timeline
            end = tl.end_sample()
            self._row(["T", end, int(end * tl.sample_period_ns), "", "", "", ""])
            self._f.close()
            self._f = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


# ---------------------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------------------

def import_csv(path: str) -> Timeline:
    """Rebuild a complete (unlimited-history) Timeline from a CSV file.

    Accepts a recording written by ``CsvRecorder`` and, for convenience, the plain edge list
    written by File > Export CSV (Edges) (that format has no gaps and no end marker).
    Raises ValueError for anything else.
    """
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(line for line in f if not line.startswith("#"))
        header = next(reader, None)
        if not header:
            raise ValueError("the file is empty")
        head = [h.strip().lower() for h in header]
        if head[0] == "kind":
            return _from_recording(reader)
        if {"channel", "level", "sample_index"} <= set(head):
            return _from_edge_export(reader, head)
    raise ValueError("not an ESP32 Logic Analyzer CSV (expected a CSV recording or an edge export)")


def _new_timeline() -> Timeline:
    return Timeline(sample_hz=5_000_000, max_edges=0, max_gaps=0)   # 0 = unlimited


def _finish(tl: Timeline, gaps: List[Tuple[int, int, str]], end: int, start: Optional[int] = None) -> Timeline:
    """Common tail: gaps, initial levels, and the bookkeeping the viewer relies on."""
    first = None
    for ct in tl.channel_timelines:
        if len(ct):
            ct.initial_state = 1 - ct._levels[0]            # edges alternate, so the level before the first is its opposite
            first = ct._samples[0] if first is None else min(first, ct._samples[0])
            end = max(end, ct._samples[-1] + 1)
    for start, stop, reason in sorted(gaps):
        if stop > start:
            tl.add_gap(start, stop - start, reason)
            first = start if first is None else min(first, start)
            end = max(end, stop)
    if start is not None:                                    # the recording says exactly where it began
        first = start if first is None else min(first, start)
    tl._attached = True
    tl._current_sample = end
    tl._origin_sample = tl._first_sample = first or 0
    return tl


def _from_recording(reader) -> Timeline:
    tl = _new_timeline()
    nch = len(tl.channel_timelines)
    gaps: List[Tuple[int, int, str]] = []
    end = 0
    start: Optional[int] = None
    for n, row in enumerate(reader, start=2):
        if not row or not row[0]:
            continue
        kind = row[0]
        try:
            if kind == "S":
                start = int(row[1])
            elif kind == "E":
                ch = int(row[3])
                if not 0 <= ch < nch:
                    raise ValueError(f"channel {ch} out of range")
                tl.channel_timelines[ch].append(int(row[1]), int(row[4]))
            elif kind == "G":
                gaps.append((int(row[1]), int(row[5]), row[6] if len(row) > 6 and row[6] else "reported"))
            elif kind == "H":
                tl.set_sample_hz(int(row[4]))
            elif kind == "T":
                end = max(end, int(row[1]))
        except (ValueError, IndexError) as e:
            raise ValueError(f"bad row {n} ({','.join(row)}): {e}") from None
    return _finish(tl, gaps, end, start)


def _from_edge_export(reader, head: List[str]) -> Timeline:
    ci, li, si = head.index("channel"), head.index("level"), head.index("sample_index")
    ti = head.index("time_ns") if "time_ns" in head else None
    tl = _new_timeline()
    nch = len(tl.channel_timelines)
    best_s, best_t = 0, 0
    for n, row in enumerate(reader, start=2):
        if not row:
            continue
        try:
            ch, lv, s = int(row[ci]), int(row[li]), int(row[si])
            if not 0 <= ch < nch:
                raise ValueError(f"channel {ch} out of range")
            tl.channel_timelines[ch].append(s, lv)
            if ti is not None and s > best_s:
                best_s, best_t = s, int(row[ti])
        except (ValueError, IndexError) as e:
            raise ValueError(f"bad row {n} ({','.join(row)}): {e}") from None
    if best_s > 0 and best_t > 0:                            # recover the sample rate from time/sample
        tl.set_sample_hz(round(best_s * 1e9 / best_t))
    return _finish(tl, [], 0)


def stream_to_csv(stream_path: str, csv_path: str) -> int:
    """Decode a raw stream (File > Record Raw Stream) into a CSV recording; returns the rows written."""
    rec = CsvRecorder(csv_path)
    try:
        with open(stream_path, "rb") as f:
            while True:
                chunk = f.read(1 << 16)
                if not chunk:
                    break
                rec.write(chunk)
    finally:
        rec.close()
    return rec.rows_written


def _looks_like_csv(path: str) -> bool:
    with open(path, "rb") as f:
        return f.read(8).startswith((b"#", b"kind", b"\xef\xbb\xbf"))


# ---------------------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------------------

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Replay a CSV recording offline and convert it.")
    ap.add_argument("csv", help="CSV recording (or edge export), or a raw stream .bin together with --to-csv")
    ap.add_argument("--to-csv", metavar="FILE",
                    help="the input is a raw stream (.bin): write it out as a CSV recording first")
    ap.add_argument("--vcd", metavar="FILE", help="write a VCD for GTKWave / PulseView")
    ap.add_argument("--edges", metavar="FILE", help="write the edge list CSV")
    ap.add_argument("--gaps", metavar="FILE", help="write the gap list CSV")
    args = ap.parse_args(argv)
    try:
        if not _looks_like_csv(args.csv):
            if not args.to_csv:
                print("error: this looks like a raw stream (.bin); add  --to-csv OUT.csv  to convert it",
                      file=sys.stderr)
                return 1
            print(f"decoded {args.csv} -> {args.to_csv} ({stream_to_csv(args.csv, args.to_csv):,} rows)")
            args.csv = args.to_csv
        tl = import_csv(args.csv)
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    start_ns, end_ns = tl.get_time_range()
    lost = sum(g.end_sample - g.start_sample for g in tl.gaps)
    print(f"{args.csv}: {tl.sample_hz:,} Hz, {tl.get_edge_count():,} edges, "
          f"{len(tl.gaps)} gaps ({lost:,} samples unknown), "
          f"{(end_ns - start_ns) / 1e9:.3f} s from {start_ns / 1e9:.3f} s")
    opts = ExportOptions()
    for path, fn in ((args.vcd, export_vcd), (args.edges, export_csv), (args.gaps, export_csv_gaps)):
        if path:
            with open(path, "w", newline="", encoding="utf-8") as out:
                fn(tl, out, opts)
            print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
