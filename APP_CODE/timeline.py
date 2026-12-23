#!/usr/bin/env python3
"""
Timeline model for ESP32 Logic Analyzer.

Converts RLE events into per-channel edge lists with timestamps.
Handles gaps (unknown spans), board restarts, merging of equal neighbouring
events and a bounded rolling history so long live captures cannot exhaust RAM.

Storage
-------
Every channel keeps its edges in two compact parallel buffers
(``array('q')`` of absolute sample indices and a ``bytearray`` of levels,
9 bytes per edge).  ``ChannelTimeline.edges`` is a lazy read-only sequence
that builds ``Edge`` objects on demand, so existing code that iterates or
indexes ``.edges`` keeps working.  Range queries use bisect (O(log n)).
"""

from array import array
from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from enum import IntEnum
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np

DEFAULT_MAX_EDGES = 1_000_000   # per channel, ~9 MB per channel
DEFAULT_MAX_GAPS = 100_000


class SampleState(IntEnum):
    """State of a sample in the timeline."""
    LOW = 0
    HIGH = 1
    UNKNOWN = 2  # Gap/lost samples


@dataclass
class Edge:
    """A single edge (transition) on a channel."""
    time_ns: int       # Absolute time in nanoseconds
    level: int         # 0 or 1
    channel: int       # 0-7
    sample_index: int  # Absolute sample index

    def __lt__(self, other):
        return self.time_ns < other.time_ns


@dataclass
class Gap:
    """A gap (unknown span) in the timeline."""
    start_sample: int
    end_sample: int      # Exclusive
    start_time_ns: int
    end_time_ns: int     # Exclusive
    reason: str          # "reported", "unreported"


class _EdgeView(Sequence):
    """Read-only list-like view over a ChannelTimeline's compact storage."""
    __slots__ = ("_ct",)

    def __init__(self, ct: "ChannelTimeline"):
        self._ct = ct

    def __len__(self) -> int:
        return len(self._ct._samples)

    def __getitem__(self, i):
        n = len(self._ct._samples)
        if isinstance(i, slice):
            return [self._ct._make(j) for j in range(*i.indices(n))]
        if i < 0:
            i += n
        if not 0 <= i < n:
            raise IndexError("edge index out of range")
        return self._ct._make(i)

    def __bool__(self) -> bool:
        return len(self._ct._samples) > 0


class ChannelTimeline:
    """Edge history of a single channel (compact, bisect-searchable)."""

    def __init__(self, channel: int,
                 period_ns_fn: Optional[Callable[[], float]] = None,
                 initial_state: int = 0):
        self.channel = channel
        self.initial_state = initial_state   # level before the first stored edge
        self._samples = array("q")           # absolute sample index of each edge
        self._levels = bytearray()           # level after each edge
        self._period_ns = period_ns_fn or (lambda: 200.0)
        self.edges = _EdgeView(self)

    # -- construction -------------------------------------------------
    def _make(self, i: int) -> Edge:
        s = self._samples[i]
        return Edge(int(s * self._period_ns()), self._levels[i], self.channel, s)

    def append(self, sample: int, level: int) -> bool:
        """Append an edge; consecutive equal levels are merged (returns False)."""
        if self._levels and self._levels[-1] == level:
            return False
        self._samples.append(sample)
        self._levels.append(level)
        return True

    def add_edge(self, edge: Edge) -> None:
        """Compatibility helper: add an Edge object."""
        self.append(edge.sample_index, edge.level)

    # -- queries ------------------------------------------------------
    def __len__(self) -> int:
        return len(self._samples)

    def last_level(self) -> int:
        return self._levels[-1] if self._levels else self.initial_state

    def level_at(self, sample: int) -> int:
        """Level of the channel at ``sample`` (edge at ``sample`` included)."""
        i = bisect_right(self._samples, sample) - 1
        return self._levels[i] if i >= 0 else self.initial_state

    def get_state_at(self, sample_index: int, sample_period_ns: float = 0) -> int:
        return self.level_at(sample_index)

    def _range(self, start_sample: int, end_sample: int) -> Tuple[int, int]:
        return (bisect_left(self._samples, start_sample),
                bisect_left(self._samples, end_sample))

    def get_edges_in_range(self, start_sample: int, end_sample: int,
                           sample_period_ns: float = 0) -> List[Edge]:
        """Edges with start_sample <= index < end_sample."""
        lo, hi = self._range(start_sample, end_sample)
        return [self._make(i) for i in range(lo, hi)]

    def arrays(self, start_sample: int, end_sample: int):
        """(sample_indices int64, levels uint8) numpy arrays for the range."""
        lo, hi = self._range(start_sample, end_sample)
        samples = np.frombuffer(self._samples[lo:hi], dtype=np.int64) \
            if hi > lo else np.empty(0, dtype=np.int64)
        levels = np.frombuffer(bytes(self._levels[lo:hi]), dtype=np.uint8) \
            if hi > lo else np.empty(0, dtype=np.uint8)
        return samples, levels

    def trim_before(self, sample: int) -> int:
        """Drop edges older than ``sample``; returns how many were dropped."""
        k = bisect_left(self._samples, sample)
        if k <= 0:
            return 0
        self.initial_state = self._levels[k - 1]
        del self._samples[:k]
        del self._levels[:k]
        return k


class Timeline:
    """
    Complete timeline model for all channels.
    Handles RLE event decoding, gap tracking, restarts and history trimming.
    """

    def __init__(self, sample_hz: int = 5_000_000, channels: int = 8,
                 max_edges: int = DEFAULT_MAX_EDGES,
                 max_gaps: int = DEFAULT_MAX_GAPS):
        self.sample_hz = sample_hz
        self.channels = channels
        self.max_edges = max_edges      # per channel; 0 = unlimited
        self.max_gaps = max_gaps
        self.reset()

    # -- basic properties --------------------------------------------
    @property
    def sample_period_ns(self) -> float:
        return 1e9 / self.sample_hz

    def _period(self) -> float:
        return self.sample_period_ns

    def reset(self):
        """Reset timeline for a new capture."""
        self.channel_timelines = [ChannelTimeline(i, self._period)
                                  for i in range(self.channels)]
        self.gaps: List[Gap] = []
        self.restarts: List[int] = []          # absolute sample of each restart
        self._current_sample = 0               # position within current board run
        self._base_sample = 0                  # samples from earlier board runs
        self._last_state: Optional[int] = 0    # last known state byte
        self._attached = False                 # first frame received
        self._origin_sample = 0                # where this capture began (never trimmed)
        self._first_sample = 0                 # start of retained history
        self.trimmed_edges = 0

    def end_sample(self) -> int:
        """Absolute sample index just past the last processed sample."""
        return self._base_sample + self._current_sample

    def set_sample_hz(self, hz: int):
        """Change the sample rate (STATS frame) and refresh stored gap times."""
        if hz <= 0 or hz == self.sample_hz:
            return
        self.sample_hz = hz
        p = self.sample_period_ns
        for g in self.gaps:
            g.start_time_ns = int(g.start_sample * p)
            g.end_time_ns = int(g.end_sample * p)

    # -- stream events -----------------------------------------------
    def attach(self, start_sample: int, lost_before: int):
        """Called when first DATA frame arrives (mid-stream join)."""
        self._attached = True
        self._current_sample = max(0, start_sample - lost_before)
        self._base_sample = 0
        self._last_state = None
        self._origin_sample = self._first_sample = self._current_sample

    def handle_restart(self, old_pos: int, new_start: int):
        """Handle board restart (sample index went backwards)."""
        self.restarts.append(self._base_sample + self._current_sample)
        self._base_sample += self._current_sample
        self._current_sample = 0
        self._last_state = None

    def add_gap(self, start_sample: int, count: int, reason: str):
        """Record a gap of ``count`` samples starting at ``start_sample``
        (relative to the current board run)."""
        abs_start = self._base_sample + start_sample
        abs_end = abs_start + count
        p = self.sample_period_ns
        self.gaps.append(Gap(
            start_sample=abs_start, end_sample=abs_end,
            start_time_ns=int(abs_start * p), end_time_ns=int(abs_end * p),
            reason=reason))
        self._last_state = None  # unknown state after a gap
        if self.max_gaps and len(self.gaps) > self.max_gaps:
            drop = len(self.gaps) // 2
            horizon = self.gaps[drop - 1].end_sample
            del self.gaps[:drop]
            self._trim_to(horizon)

    def process_events(self, events: bytes, start_sample: int):
        """
        Apply RLE events to the channel timelines.

        Args:
            events: raw RLE event bytes (state byte + varint run length each)
            start_sample: sample index of the first event, relative to the
                          current board run
        """
        pos = self._base_sample + start_sample
        nch = self.channels
        cts = self.channel_timelines
        mask = (1 << nch) - 1

        # Previous state per channel = level after each channel's last edge.
        prev = 0
        for ch in range(nch):
            prev |= cts[ch].last_level() << ch

        data = events
        n = len(data)
        i = 0
        total = 0
        last_state = self._last_state
        while i + 1 < n:
            state = data[i]
            j = i + 1
            run = 0
            shift = 0
            done = False
            lim = i + 6                      # state byte + at most 5 varint bytes
            while j < n and j < lim:
                b = data[j]
                j += 1
                run |= (b & 0x7F) << shift
                if not b & 0x80:
                    done = True
                    break
                shift += 7
            if not done:
                break                        # truncated event: ignore the rest
            if run:
                changed = (state ^ prev) & mask
                if changed:
                    prev = state & mask
                    while changed:                       # visit only the changed bits
                        low = changed & -changed
                        ch = low.bit_length() - 1
                        ct = cts[ch]
                        ct._samples.append(pos)          # level differs from the last
                        ct._levels.append((state >> ch) & 1)   # edge by construction
                        changed ^= low
                pos += run
                total += run
            last_state = state
            i = j

        self._current_sample = start_sample + total
        self._last_state = last_state
        self._maybe_trim()

    # -- history trimming ---------------------------------------------
    def _maybe_trim(self):
        cap = self.max_edges
        if not cap:
            return
        limit = int(cap * 1.1)
        horizon = None
        for ct in self.channel_timelines:
            n = len(ct._samples)
            if n > limit:
                h = ct._samples[n - cap]
                horizon = h if horizon is None else max(horizon, h)
        if horizon is not None:
            self._trim_to(horizon)

    def _trim_to(self, horizon: int):
        """Drop all history older than absolute sample ``horizon``."""
        for ct in self.channel_timelines:
            self.trimmed_edges += ct.trim_before(horizon)
        k = bisect_right(self.gaps, horizon, key=lambda g: g.end_sample)
        if k:
            del self.gaps[:k]
        if horizon > self._first_sample:
            self._first_sample = horizon

    # -- queries ------------------------------------------------------
    def _to_sample(self, t_ns: float) -> int:
        return int(t_ns / self.sample_period_ns)

    def get_channel_edges(self, channel: int, start_time_ns: int = 0,
                          end_time_ns: Optional[int] = None) -> List[Edge]:
        """Edges of a channel within [start, end) in nanoseconds."""
        s = self._to_sample(start_time_ns)
        e = self.end_sample() if end_time_ns is None else self._to_sample(end_time_ns)
        return self.channel_timelines[channel].get_edges_in_range(s, e)

    def get_all_edges(self, start_time_ns: int = 0,
                      end_time_ns: Optional[int] = None) -> Dict[int, List[Edge]]:
        return {ch: self.get_channel_edges(ch, start_time_ns, end_time_ns)
                for ch in range(self.channels)}

    def level_at_time(self, channel: int, time_ns: float) -> int:
        return self.channel_timelines[channel].level_at(self._to_sample(time_ns))

    def get_gaps_in_range(self, start_time_ns: int = 0,
                          end_time_ns: Optional[int] = None) -> List[Gap]:
        """Gaps overlapping [start, end) in nanoseconds."""
        s = self._to_sample(start_time_ns)
        e = self.end_sample() if end_time_ns is None else self._to_sample(end_time_ns)
        lo = bisect_right(self.gaps, s, key=lambda g: g.end_sample)
        out = []
        for g in self.gaps[lo:]:
            if g.start_sample >= e:
                break
            out.append(g)
        return out

    def get_time_range(self) -> Tuple[int, int]:
        """(start, end) of the retained capture in nanoseconds."""
        end = self.end_sample()
        if end <= self._first_sample and not self.gaps:
            return (0, 0)
        p = self.sample_period_ns
        return (int(self._first_sample * p), int(end * p))

    def get_duration_ns(self) -> int:
        start, end = self.get_time_range()
        return end - start

    def get_sample_count(self) -> int:
        """Total number of samples processed (absolute end index)."""
        return self.end_sample()

    def get_edge_count(self) -> int:
        return sum(len(ct) for ct in self.channel_timelines)


# --- Timeline Builder (applies the receiver rules to parser frames) ---------

class TimelineBuilder:
    """
    Builds a Timeline from parser DATA/STATS frames.

    Implements the receiver rules from PROTOCOL.md section 5: mid-stream join,
    reported and unreported gaps, board restarts.  A gap always covers the
    samples that were lost *before* the frame's start_sample.
    """

    def __init__(self, sample_hz: int = 5_000_000, channels: int = 8,
                 max_edges: int = DEFAULT_MAX_EDGES):
        self.timeline = Timeline(sample_hz=sample_hz, channels=channels,
                                 max_edges=max_edges)

    def reset(self):
        self.timeline.reset()

    def handle_data_frame(self, frame) -> None:
        from parser import DataFrame
        if not isinstance(frame, DataFrame):
            return

        tl = self.timeline
        start = frame.start_sample
        lost = frame.lost_before

        if not tl._attached:
            tl.attach(start, lost)                    # baseline: pos = start - lost
        elif start < tl._current_sample:
            tl.handle_restart(tl._current_sample, start)

        pos = tl._current_sample
        extra = start - pos - lost                    # hole the board did not describe
        if extra > 0:
            tl.add_gap(pos, extra, "unreported")
            pos += extra
        if lost > 0:
            tl.add_gap(pos, lost, "reported")

        tl._current_sample = start
        tl.process_events(frame.events, start)

    def handle_stats_frame(self, frame) -> None:
        from parser import StatsFrame
        if not isinstance(frame, StatsFrame):
            return
        tl = self.timeline
        tl.set_sample_hz(frame.sample_hz)
        if frame.channels > 0:
            tl.channels = min(frame.channels, len(tl.channel_timelines))

    def get_timeline(self) -> Timeline:
        return self.timeline


# --- Demo ------------------------------------------------------------------

if __name__ == "__main__":
    from parser import FrameParser, decode_file
    import os

    stream_path = os.path.join(os.path.dirname(__file__), "stream.bin")
    if os.path.exists(stream_path):
        parser = FrameParser()
        builder = TimelineBuilder()
        parser.on('data', builder.handle_data_frame)
        parser.on('stats', builder.handle_stats_frame)
        decode_file(stream_path, parser)
        timeline = builder.get_timeline()

        print(f"Sample rate: {timeline.sample_hz} Hz")
        print(f"Total samples: {timeline.get_sample_count()}")
        print(f"Duration: {timeline.get_duration_ns() / 1e9:.3f} seconds")
        print(f"Gaps: {len(timeline.gaps)}  Restarts: {len(timeline.restarts)}")
        for ch in range(8):
            edges = timeline.channel_timelines[ch].edges
            print(f"CH{ch}: {len(edges)} edges")
        for gap in timeline.gaps:
            print(f"  gap {gap.start_time_ns/1e6:.1f}-{gap.end_time_ns/1e6:.1f} ms "
                  f"({gap.end_sample - gap.start_sample} samples, {gap.reason})")
