#!/usr/bin/env python3
"""
Measurement utilities for ESP32 Logic Analyzer.
Frequency, period, duty cycle, pulse widths, edge counts and cursor measurements.

Gaps are unknown time: they are excluded from duty-cycle and pulse-width
figures, and a period that spans a gap is never used.
"""

from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np

from timeline import Timeline, Gap


@dataclass
class ChannelMeasurements:
    """Measurements for a single channel."""
    channel: int
    edge_count: int = 0
    frequency_hz: Optional[float] = None
    period_s: Optional[float] = None
    duty_cycle_pct: Optional[float] = None
    high_time_s: Optional[float] = None       # total known time spent high
    low_time_s: Optional[float] = None        # total known time spent low
    rising_edges: int = 0
    falling_edges: int = 0
    high_pulse_s: Optional[float] = None      # mean width of complete high pulses
    low_pulse_s: Optional[float] = None       # mean width of complete low pulses

    def to_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class CursorMeasurement:
    """Measurement between two cursors."""
    cursor_a_time_s: float
    cursor_b_time_s: float
    delta_time_s: float
    delta_time_ns: int
    frequency_hz: Optional[float] = None       # 1 / delta
    edges_between: int = 0
    rising_between: int = 0
    falling_between: int = 0

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def _window_samples(timeline: Timeline, start_s: float,
                    end_s: Optional[float]) -> Tuple[int, int]:
    p = timeline.sample_period_ns
    first = timeline._first_sample
    last = timeline.end_sample()
    s0 = max(int(start_s * 1e9 / p), first)
    s1 = last if end_s is None else min(int(end_s * 1e9 / p), last)
    return s0, s1


def measure_channel(timeline: Timeline, channel: int,
                    start_time_s: float = 0,
                    end_time_s: Optional[float] = None) -> ChannelMeasurements:
    """Measure one channel over [start_time_s, end_time_s]."""
    res = ChannelMeasurements(channel=channel)
    ct = timeline.channel_timelines[channel]
    p_s = timeline.sample_period_ns / 1e9
    s0, s1 = _window_samples(timeline, start_time_s, end_time_s)
    if s1 <= s0:
        return res

    samples, levels = ct.arrays(s0, s1)
    n = len(samples)
    res.edge_count = n
    res.rising_edges = int(np.sum(levels == 1))
    res.falling_edges = int(np.sum(levels == 0))
    if n == 0:
        # Constant level over the whole window, minus any lost (unknown) time
        lvl = ct.level_at(s0)
        lost = 0
        for g in timeline.get_gaps_in_range(int(s0 * timeline.sample_period_ns),
                                            int(s1 * timeline.sample_period_ns)):
            lost += max(0, min(g.end_sample, s1) - max(g.start_sample, s0))
        total = max(0, (s1 - s0) - lost) * p_s
        if total <= 0:                           # window lies entirely inside a gap
            return res
        res.high_time_s = total if lvl else None
        res.low_time_s = None if lvl else total
        res.duty_cycle_pct = 100.0 if lvl else 0.0
        return res

    # Segments: [s0, e0) [e0, e1) ... [e_{n-1}, s1) with the level of each
    bounds = np.concatenate(([s0], samples, [s1])).astype(np.float64)
    seg_levels = np.concatenate(([ct.level_at(s0 - 1)], levels)).astype(np.int8)
    dur = np.diff(bounds)
    known = dur.copy()
    clean = np.ones(len(dur), dtype=bool)        # usable as a complete pulse

    # Subtract gaps (unknown time) and invalidate segments touching them
    gaps = timeline.get_gaps_in_range(int(s0 * timeline.sample_period_ns),
                                      int(s1 * timeline.sample_period_ns))
    gap_ends = set()
    for g in gaps:
        g0, g1 = max(g.start_sample, s0), min(g.end_sample, s1)
        gap_ends.add(g.end_sample)
        i0 = max(int(np.searchsorted(bounds, g0, side="right")) - 1, 0)
        i1 = min(int(np.searchsorted(bounds, g1, side="left")), len(dur))
        for i in range(i0, i1):
            ov = min(bounds[i + 1], g1) - max(bounds[i], g0)
            if ov > 0:
                known[i] -= ov
                clean[i] = False
    for i in range(len(dur)):
        if int(bounds[i]) in gap_ends:           # starts on an artefact edge
            clean[i] = False
    clean[0] = False                             # first/last segments are truncated
    clean[-1] = False

    hi = seg_levels == 1
    high_time = float(known[hi].sum()) * p_s
    low_time = float(known[~hi].sum()) * p_s
    total = high_time + low_time
    res.high_time_s = high_time if high_time > 0 else None
    res.low_time_s = low_time if low_time > 0 else None
    res.duty_cycle_pct = (high_time / total * 100.0) if total > 0 else None

    hp = dur[clean & hi]
    lp = dur[clean & ~hi]
    res.high_pulse_s = float(hp.mean()) * p_s if len(hp) else None
    res.low_pulse_s = float(lp.mean()) * p_s if len(lp) else None

    # Period/frequency from consecutive rising edges (never across a gap)
    rise = samples[levels == 1].astype(np.float64)
    if len(rise) >= 2:
        valid = []
        for a, b in zip(rise[:-1], rise[1:]):
            bad = any(g.start_sample < b and g.end_sample > a for g in gaps) \
                or int(a) in gap_ends or int(b) in gap_ends
            if not bad:
                valid.append(b - a)
        if valid:
            period = float(np.mean(valid)) * p_s
            if period > 0:
                res.period_s = period
                res.frequency_hz = 1.0 / period
    return res


def measure_all_channels(timeline: Timeline, start_time_s: float = 0,
                         end_time_s: Optional[float] = None) -> List[ChannelMeasurements]:
    """Measure every channel."""
    return [measure_channel(timeline, ch, start_time_s, end_time_s)
            for ch in range(len(timeline.channel_timelines))]


def measure_cursor_delta(timeline: Timeline, channel: int,
                         cursor_a_s: float, cursor_b_s: float) -> CursorMeasurement:
    """Time between two cursors and the edges of ``channel`` between them."""
    lo, hi = sorted((cursor_a_s, cursor_b_s))
    delta_s = hi - lo
    edges = timeline.get_channel_edges(channel, int(lo * 1e9), int(hi * 1e9))
    return CursorMeasurement(
        cursor_a_time_s=cursor_a_s,
        cursor_b_time_s=cursor_b_s,
        delta_time_s=delta_s,
        delta_time_ns=int(round(delta_s * 1e9)),
        frequency_hz=(1.0 / delta_s) if delta_s > 0 else None,
        edges_between=len(edges),
        rising_between=sum(1 for e in edges if e.level == 1),
        falling_between=sum(1 for e in edges if e.level == 0),
    )


def measure_gap_duration(gap: Gap) -> Tuple[float, int]:
    """Gap duration in seconds and nanoseconds."""
    duration_ns = gap.end_time_ns - gap.start_time_ns
    return duration_ns / 1e9, duration_ns


if __name__ == "__main__":
    from parser import FrameParser, decode_file
    from timeline import TimelineBuilder
    import os

    parser = FrameParser()
    builder = TimelineBuilder()
    parser.on('data', builder.handle_data_frame)
    parser.on('stats', builder.handle_stats_frame)
    path = os.path.join(os.path.dirname(__file__), "stream.bin")
    if os.path.exists(path):
        decode_file(path, parser)
        for m in measure_all_channels(builder.get_timeline()):
            f = f"{m.frequency_hz:.1f} Hz" if m.frequency_hz else "n/a"
            d = f"{m.duty_cycle_pct:.1f} %" if m.duty_cycle_pct is not None else "n/a"
            print(f"CH{m.channel}: edges={m.edge_count} freq={f} duty={d}")
