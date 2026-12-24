#!/usr/bin/env python3
"""
Software trigger for the ESP32 Logic Analyzer.

The firmware streams continuously and has no trigger of its own, so the
trigger runs on the decoded stream.  The timeline keeps a rolling history, so
everything before the trigger point is the pre-trigger data; capture then
continues for ``post_trigger_s`` seconds and stops (single-shot).
"""

from bisect import bisect_right
from dataclasses import dataclass
from typing import Optional

from timeline import Timeline

EDGE_MODES = ("rising", "falling", "either")


@dataclass
class TriggerConfig:
    enabled: bool = False
    channel: int = 0
    edge: str = "rising"            # 'rising' | 'falling' | 'either'
    post_trigger_s: float = 0.005   # how long to keep capturing after the trigger


class Trigger:
    """Scans newly decoded edges of one channel for the trigger condition."""

    def __init__(self, config: Optional[TriggerConfig] = None):
        self.config = config or TriggerConfig()
        self.reset()

    def reset(self):
        """Re-arm: forget any previous trigger."""
        self.triggered = False
        self.trigger_sample: Optional[int] = None   # absolute sample index
        self._scanned_to = -1                       # last edge sample already examined

    def trigger_time_s(self, timeline: Timeline) -> Optional[float]:
        if self.trigger_sample is None:
            return None
        return self.trigger_sample * timeline.sample_period_ns / 1e9

    def poll(self, timeline: Timeline) -> bool:
        """Examine new edges.  Returns True the moment the trigger fires."""
        cfg = self.config
        if not cfg.enabled or self.triggered:
            return False
        if not 0 <= cfg.channel < len(timeline.channel_timelines):
            return False

        ct = timeline.channel_timelines[cfg.channel]
        samples, levels = ct._samples, ct._levels
        lo = bisect_right(samples, self._scanned_to)
        n = len(samples)
        if lo >= n:
            return False

        # Edges that sit exactly at the start of the capture or at the end of a
        # gap are artefacts of "state unknown before this point", not real
        # transitions, so they must not trigger.
        gap_ends = set()
        for g in reversed(timeline.gaps):
            if g.end_sample <= self._scanned_to:
                break
            gap_ends.add(g.end_sample)
        origin = timeline._origin_sample

        for i in range(lo, n):
            s = samples[i]
            lvl = levels[i]
            self._scanned_to = s
            if s <= origin or s in gap_ends:
                continue
            if (cfg.edge == "either"
                    or (cfg.edge == "rising" and lvl == 1)
                    or (cfg.edge == "falling" and lvl == 0)):
                self.triggered = True
                self.trigger_sample = s
                return True
        return False

    def capture_complete(self, timeline: Timeline) -> bool:
        """True once enough post-trigger data has been captured."""
        if not self.triggered or self.trigger_sample is None:
            return False
        post = int(self.config.post_trigger_s * timeline.sample_hz)
        return timeline.end_sample() >= self.trigger_sample + post
