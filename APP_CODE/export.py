#!/usr/bin/env python3
"""
Export utilities for ESP32 Logic Analyzer.
VCD (PulseView / GTKWave), CSV edge and gap lists, and raw-stream recording.

Gaps are written as unknown ('x' in VCD); nothing is ever invented for them,
and time before the capture started is also unknown.
"""

import csv
import heapq
import re
from dataclasses import dataclass
from typing import Iterator, List, Optional, TextIO, Tuple

from timeline import Timeline


@dataclass
class ExportOptions:
    """Options for export."""
    start_time_s: float = 0
    end_time_s: Optional[float] = None
    channels: Optional[List[int]] = None      # None = all
    include_gaps: bool = True
    timescale: str = "1ns"                    # VCD timescale
    channel_names: Optional[List[str]] = None  # user-defined channel labels


def _channels(timeline: Timeline, options: ExportOptions) -> List[int]:
    n = len(timeline.channel_timelines)
    chans = options.channels if options.channels is not None else range(n)
    return [c for c in chans if 0 <= c < n]


def _name(options: ExportOptions, ch: int) -> str:
    if options.channel_names and ch < len(options.channel_names):
        n = options.channel_names[ch].strip()
        if n:
            return n
    return f"CH{ch}"


def _vcd_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.\[\]-]", "_", name) or "ch"


def _vcd_id(index: int) -> str:
    """Printable-ASCII identifier, unique for any number of channels."""
    chars = [chr(c) for c in range(33, 127)]
    out = ""
    while True:
        out = chars[index % len(chars)] + out
        index = index // len(chars) - 1
        if index < 0:
            return out


_TS_RE = re.compile(r"^(1|10|100)\s*(s|ms|us|ns|ps|fs)$")
_TS_NS = {"s": 1e9, "ms": 1e6, "us": 1e3, "ns": 1.0, "ps": 1e-3, "fs": 1e-6}


def _timescale_ns(timescale: str) -> float:
    """Nanoseconds per VCD time unit, e.g. '10us' -> 10000.0.  Raises ValueError if invalid."""
    m = _TS_RE.match(timescale.strip())
    if not m:
        raise ValueError(f"invalid VCD timescale {timescale!r} (use e.g. 1ns, 10ns, 1us)")
    return int(m.group(1)) * _TS_NS[m.group(2)]


def _window(timeline: Timeline, options: ExportOptions) -> Tuple[int, int]:
    """Export window in samples, clipped to the retained capture."""
    p = timeline.sample_period_ns
    first, last = timeline._first_sample, timeline.end_sample()
    s0 = max(int(options.start_time_s * 1e9 / p), first)
    s1 = last if options.end_time_s is None else min(int(options.end_time_s * 1e9 / p), last)
    return s0, s1


def _unknown_at(timeline: Timeline, sample: int) -> bool:
    for g in timeline.get_gaps_in_range(int(sample * timeline.sample_period_ns),
                                        int((sample + 1) * timeline.sample_period_ns) + 1):
        if g.start_sample <= sample < g.end_sample:
            return True
    return False


def export_vcd(timeline: Timeline, output: TextIO,
               options: Optional[ExportOptions] = None) -> None:
    """Write the timeline as a VCD file (PulseView / GTKWave / Surfer)."""
    options = options or ExportOptions()
    chans = _channels(timeline, options)
    p = timeline.sample_period_ns
    s0, s1 = _window(timeline, options)
    ids = {ch: _vcd_id(i) for i, ch in enumerate(chans)}
    unit_ns = _timescale_ns(options.timescale)

    output.write(f"$timescale {options.timescale.strip()} $end\n")
    output.write("$scope module logic_analyzer $end\n")
    for ch in chans:
        output.write(f"$var wire 1 {ids[ch]} {_vcd_name(_name(options, ch))} $end\n")
    output.write("$upscope $end\n$enddefinitions $end\n")

    def t_ns(sample: int) -> int:             # real time in ns (used for timeline queries)
        return int(sample * p)

    def vt(sample: int) -> int:               # time in VCD units (what gets written)
        return int(sample * p / unit_ns)

    if s1 <= s0:
        output.write("#0\n$dumpvars\n")
        for ch in chans:
            output.write(f"x{ids[ch]}\n")
        output.write("$end\n")
        return

    # Merge per-channel edge streams and gap markers in time order.
    def edge_stream(ch: int) -> Iterator[Tuple[int, int, int, str]]:
        samples, levels = timeline.channel_timelines[ch].arrays(s0 + 1, s1)
        for s, lv in zip(samples.tolist(), levels.tolist()):
            yield (s, 1, ch, str(lv))

    def gap_stream() -> Iterator[Tuple[int, int, int, str]]:
        for g in timeline.get_gaps_in_range(t_ns(s0), t_ns(s1)):
            if g.start_sample > s0:
                for ch in chans:
                    yield (g.start_sample, 0, ch, "x")
            if s0 < g.end_sample < s1:
                for ch in chans:
                    lvl = timeline.channel_timelines[ch].level_at(g.end_sample)
                    yield (g.end_sample, 2, ch, str(lvl))

    # Values at the window start; anything earlier is unknown.
    unknown0 = _unknown_at(timeline, s0)
    last = {}
    output.write("#0\n$dumpvars\n")
    if vt(s0) > 0:
        for ch in chans:
            output.write(f"x{ids[ch]}\n")
        output.write(f"$end\n#{vt(s0)}\n")
        for ch in chans:
            v = "x" if unknown0 else str(timeline.channel_timelines[ch].level_at(s0))
            output.write(f"{v}{ids[ch]}\n")
            last[ch] = v
    else:
        for ch in chans:
            v = "x" if unknown0 else str(timeline.channel_timelines[ch].level_at(s0))
            output.write(f"{v}{ids[ch]}\n")
            last[ch] = v
        output.write("$end\n")

    streams = [edge_stream(ch) for ch in chans]
    if options.include_gaps:
        streams.append(gap_stream())
    cur_t = None
    for sample, _prio, ch, val in heapq.merge(*streams):
        if last.get(ch) == val:
            continue
        if sample != cur_t:
            output.write(f"#{vt(sample)}\n")
            cur_t = sample
        output.write(f"{val}{ids[ch]}\n")
        last[ch] = val
    output.write(f"#{vt(s1)}\n")             # end-of-capture marker


def export_csv(timeline: Timeline, output: TextIO,
               options: Optional[ExportOptions] = None) -> None:
    """Edge list. Columns: time_ns, time_s, channel, level, sample_index, channel_name."""
    options = options or ExportOptions()
    p = timeline.sample_period_ns
    s0, s1 = _window(timeline, options)

    writer = csv.writer(output)
    writer.writerow(['time_ns', 'time_s', 'channel', 'level', 'sample_index', 'channel_name'])
    for ch in _channels(timeline, options):
        name = _name(options, ch)
        samples, levels = timeline.channel_timelines[ch].arrays(s0, s1)
        for s, lv in zip(samples.tolist(), levels.tolist()):
            t = int(s * p)
            writer.writerow([t, f"{t / 1e9:.9f}", ch, lv, s, name])


def export_csv_gaps(timeline: Timeline, output: TextIO,
                    options: Optional[ExportOptions] = None) -> None:
    """Gap list. Columns: start_ns, start_s, end_ns, end_s, duration_ns, duration_s, reason."""
    options = options or ExportOptions()
    p = timeline.sample_period_ns
    s0, s1 = _window(timeline, options)

    writer = csv.writer(output)
    writer.writerow(['start_ns', 'start_s', 'end_ns', 'end_s',
                     'duration_ns', 'duration_s', 'reason'])
    for gap in timeline.get_gaps_in_range(int(s0 * p), int(s1 * p)):
        writer.writerow([
            gap.start_time_ns, f"{gap.start_time_ns / 1e9:.9f}",
            gap.end_time_ns, f"{gap.end_time_ns / 1e9:.9f}",
            gap.end_time_ns - gap.start_time_ns,
            f"{(gap.end_time_ns - gap.start_time_ns) / 1e9:.9f}",
            gap.reason,
        ])


class RawRecorder:
    """Writes the exact bytes received from the ESP32 to a file.

    The file is a normal stream capture: File > Open Stream (or la_decode.py)
    replays it, including gaps and sequence numbers.
    """

    def __init__(self, path: str):
        self.path = path
        self._f = open(path, "wb")
        self.bytes_written = 0

    def write(self, data: bytes) -> None:
        if self._f:
            self._f.write(data)
            self.bytes_written += len(data)

    def close(self) -> None:
        if self._f:
            self._f.close()
            self._f = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


if __name__ == "__main__":
    import io
    import os
    from parser import FrameParser, decode_file
    from timeline import TimelineBuilder

    parser = FrameParser()
    builder = TimelineBuilder()
    parser.on('data', builder.handle_data_frame)
    path = os.path.join(os.path.dirname(__file__), "stream.bin")
    if os.path.exists(path):
        decode_file(path, parser)
        buf = io.StringIO()
        export_vcd(builder.get_timeline(), buf, ExportOptions(end_time_s=0.001))
        print(buf.getvalue()[:600])
