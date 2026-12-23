#!/usr/bin/env python3
"""Tests for trigger, measurements, export and the threaded stream sources."""

import io
import os
import queue
import socket
import threading
import time
import unittest

from parser import FrameParser, TCPSource, DataFrame
from timeline import Timeline, TimelineBuilder
from trigger import Trigger, TriggerConfig
from measurements import measure_channel, measure_cursor_delta
from export import export_vcd, export_csv, export_csv_gaps, ExportOptions, RawRecorder

HERE = os.path.dirname(os.path.abspath(__file__))
STREAM = os.path.join(HERE, "stream.bin")


def read_stream():
    with open(STREAM, "rb") as f:
        return f.read()


def events(*pairs):
    out = bytearray()
    for state, run in pairs:
        out.append(state)
        while run >= 0x80:
            out.append((run & 0x7F) | 0x80)
            run >>= 7
        out.append(run)
    return bytes(out)


def frame(seq, start, ev, lost=0):
    return DataFrame(seq=seq, flags=0, start_sample=start, lost_before=lost, events=ev)


class TestTrigger(unittest.TestCase):
    def build(self, *frames):
        b = TimelineBuilder()
        for f in frames:
            b.handle_data_frame(f)
        return b.timeline

    def test_rising_edge_triggers_but_initial_high_does_not(self):
        # Channel starts high: that "edge" at the capture start is an artefact
        tl = self.build(frame(0, 0, events((1, 100), (0, 100), (1, 100))))
        trig = Trigger(TriggerConfig(enabled=True, channel=0, edge="rising"))
        self.assertTrue(trig.poll(tl))
        self.assertEqual(trig.trigger_sample, 200)       # not sample 0

    def test_falling_and_either(self):
        tl = self.build(frame(0, 0, events((1, 100), (0, 100))))
        t = Trigger(TriggerConfig(enabled=True, edge="falling"))
        self.assertTrue(t.poll(tl))
        self.assertEqual(t.trigger_sample, 100)
        t2 = Trigger(TriggerConfig(enabled=True, edge="either"))
        self.assertTrue(t2.poll(tl))
        self.assertEqual(t2.trigger_sample, 100)

    def test_edge_at_end_of_gap_is_not_a_trigger(self):
        tl = self.build(frame(0, 0, events((0, 100))),
                        frame(1, 200, events((1, 100)), lost=100))
        t = Trigger(TriggerConfig(enabled=True, edge="rising"))
        self.assertFalse(t.poll(tl))                     # level change hidden in the gap

    def test_incremental_polling_and_post_trigger(self):
        b = TimelineBuilder()
        b.handle_data_frame(frame(0, 0, events((0, 1000))))
        trig = Trigger(TriggerConfig(enabled=True, edge="rising", post_trigger_s=0.001))
        self.assertFalse(trig.poll(b.timeline))
        b.handle_data_frame(frame(1, 1000, events((1, 10), (0, 10))))
        self.assertTrue(trig.poll(b.timeline))
        self.assertEqual(trig.trigger_sample, 1000)
        self.assertFalse(trig.capture_complete(b.timeline))   # 1 ms = 5000 samples
        b.handle_data_frame(frame(2, 1020, events((0, 6000))))
        self.assertTrue(trig.capture_complete(b.timeline))

    def test_disabled_never_fires(self):
        tl = self.build(frame(0, 0, events((0, 10), (1, 10))))
        self.assertFalse(Trigger(TriggerConfig(enabled=False)).poll(tl))


class TestMeasurements(unittest.TestCase):
    def square_timeline(self, periods=100, high=60, low=40, gap=None):
        b = TimelineBuilder()
        ev = events(*([(1, high), (0, low)] * periods))
        b.handle_data_frame(frame(0, 0, ev))
        return b.timeline

    def test_frequency_duty_and_pulses(self):
        tl = self.square_timeline()                 # period 100 samples = 20 us
        m = measure_channel(tl, 0)
        self.assertAlmostEqual(m.frequency_hz, 50_000, delta=1)
        self.assertAlmostEqual(m.duty_cycle_pct, 60.0, delta=0.5)
        self.assertAlmostEqual(m.high_pulse_s, 60 * 200e-9, delta=1e-9)
        self.assertAlmostEqual(m.low_pulse_s, 40 * 200e-9, delta=1e-9)

    def test_window_starting_mid_capture_uses_the_right_initial_level(self):
        tl = self.square_timeline()
        # window starts 10 samples into a LOW phase (samples 60..99 are low)
        t0 = 70 * 200e-9
        m = measure_channel(tl, 0, t0, t0 + 20 * 200e-9)
        self.assertEqual(m.edge_count, 0)
        self.assertEqual(m.duty_cycle_pct, 0.0)

    def test_gaps_are_excluded_from_duty_and_period(self):
        b = TimelineBuilder()
        b.handle_data_frame(frame(0, 0, events(*([(1, 60), (0, 40)] * 10))))
        # 1000 samples lost, then the signal continues
        b.handle_data_frame(frame(1, 2000, events(*([(1, 60), (0, 40)] * 10)), lost=1000))
        m = measure_channel(b.timeline, 0)
        self.assertAlmostEqual(m.duty_cycle_pct, 60.0, delta=1.0)
        self.assertAlmostEqual(m.frequency_hz, 50_000, delta=500)

    def test_window_without_edges_still_excludes_gaps(self):
        # constant high, 1000 samples lost in the middle, no edge anywhere after sample 0
        b = TimelineBuilder()
        b.handle_data_frame(frame(0, 0, events((1, 100))))
        b.handle_data_frame(frame(1, 1100, events((1, 100)), lost=1000))
        m = measure_channel(b.timeline, 0, 10 * 200e-9)           # samples 10..1200
        self.assertEqual(m.edge_count, 0)
        self.assertAlmostEqual(m.high_time_s, 190 * 200e-9, delta=1e-9)   # not 1190 samples
        self.assertAlmostEqual(m.duty_cycle_pct, 100.0, delta=0.01)
        # window entirely inside the gap: nothing is known, so nothing is reported
        m = measure_channel(b.timeline, 0, 200 * 200e-9, 900 * 200e-9)
        self.assertIsNone(m.high_time_s)
        self.assertIsNone(m.low_time_s)
        self.assertIsNone(m.duty_cycle_pct)

    def test_cursor_measurement(self):
        tl = self.square_timeline()
        c = measure_cursor_delta(tl, 0, 0.0, 100 * 200e-9)
        self.assertEqual(c.delta_time_ns, 20_000)
        self.assertAlmostEqual(c.frequency_hz, 50_000, delta=1)
        self.assertEqual(c.rising_between, 1)
        self.assertEqual(c.falling_between, 1)


class TestExport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        p = FrameParser()
        cls.builder = TimelineBuilder()
        p.on('data', cls.builder.handle_data_frame)
        p.on('stats', cls.builder.handle_stats_frame)
        p.feed(read_stream())
        cls.tl = cls.builder.timeline

    def test_vcd_is_well_formed_and_marks_gaps_unknown(self):
        buf = io.StringIO()
        export_vcd(self.tl, buf, ExportOptions(channel_names=["clk", "my sig", "", "", "", "", "", ""]))
        text = buf.getvalue()
        self.assertIn("$var wire 1 ! clk $end", text)
        self.assertIn("my_sig", text)                       # no spaces in VCD names
        stamps = [int(l[1:]) for l in text.splitlines() if l.startswith("#")]
        self.assertEqual(stamps, sorted(set(stamps)))       # strictly increasing
        # capture starts at sample 0, so every 'x' line belongs to a gap (8 channels each)
        self.assertEqual(sum(1 for l in text.splitlines() if l.startswith("x")),
                         len(self.tl.gaps) * 8)

    def test_vcd_gap_window_is_x_for_every_channel(self):
        g = self.tl.gaps[0]
        buf = io.StringIO()
        export_vcd(self.tl, buf)
        lines = buf.getvalue().splitlines()
        i = lines.index(f"#{g.start_time_ns}")
        self.assertEqual({l[0] for l in lines[i + 1:i + 9]}, {"x"})

    def test_vcd_before_capture_start_is_unknown(self):
        tl = Timeline()
        tl.attach(1000, 0)
        tl.process_events(events((1, 100), (0, 100)), 1000)
        buf = io.StringIO()
        export_vcd(tl, buf)
        lines = buf.getvalue().splitlines()
        i = lines.index("$dumpvars")
        self.assertTrue(all(l.startswith("x") for l in lines[i + 1:i + 9]))

    def test_vcd_timescale_is_honoured(self):
        tl = Timeline()
        tl.attach(0, 0)
        tl.process_events(events((1, 5), (0, 5)), 0)            # edges at sample 0 and 5 (= 1000 ns)
        def stamps(ts):
            buf = io.StringIO()
            export_vcd(tl, buf, ExportOptions(timescale=ts))
            return [int(l[1:]) for l in buf.getvalue().splitlines() if l.startswith("#")]
        self.assertEqual(stamps("1ns"), [0, 1000, 2000])
        self.assertEqual(stamps("1us"), [0, 1, 2])
        self.assertEqual(stamps("10ns"), [0, 100, 200])
        with self.assertRaises(ValueError):
            stamps("2ms")

    def test_csv_edges_and_gaps(self):
        buf = io.StringIO()
        export_csv(self.tl, buf)
        rows = buf.getvalue().strip().splitlines()
        self.assertEqual(rows[0], "time_ns,time_s,channel,level,sample_index,channel_name")
        self.assertEqual(len(rows) - 1, sum(len(c) for c in self.tl.channel_timelines))
        buf = io.StringIO()
        export_csv_gaps(self.tl, buf)
        self.assertEqual(len(buf.getvalue().strip().splitlines()) - 1, 10)

    def test_raw_recorder_roundtrip(self):
        import tempfile
        raw = read_stream()
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "rec.bin")
            with RawRecorder(path) as r:
                for i in range(0, len(raw), 700):
                    r.write(raw[i:i + 700])
            self.assertEqual(r.bytes_written, len(raw))
            self.assertEqual(open(path, "rb").read(), raw)
            p = FrameParser()
            p.feed(open(path, "rb").read())
            self.assertEqual(p.stats.frames, 140)


class FakeESP:
    """Minimal stand-in for the firmware's TCP server."""

    def __init__(self, payloads, chunk=1000, delay=0.0, close_after=False):
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(5)
        self.port = self.srv.getsockname()[1]
        self.payloads, self.chunk, self.delay = list(payloads), chunk, delay
        self.close_after = close_after
        self.connections = 0
        self._t = threading.Thread(target=self._serve, daemon=True)
        self._t.start()

    def _serve(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            self.connections += 1
            data = self.payloads[min(self.connections - 1, len(self.payloads) - 1)]
            try:
                for i in range(0, len(data), self.chunk):
                    c.sendall(data[i:i + self.chunk])
                    if self.delay:
                        time.sleep(self.delay)
                if self.close_after:
                    c.close()
                else:
                    time.sleep(30)
            except OSError:
                pass

    def close(self):
        self.srv.close()


def drain(src, want_bytes, timeout=5.0):
    got = bytearray()
    kinds = []
    end = time.time() + timeout
    while time.time() < end and len(got) < want_bytes:
        try:
            item = src.queue.get(timeout=0.1)
        except queue.Empty:
            continue
        kinds.append(item[0])
        if item[0] == 'data':
            got += item[1]
    return bytes(got), kinds


class TestTCPSource(unittest.TestCase):
    def test_receives_whole_stream_off_the_calling_thread(self):
        raw = read_stream()
        esp = FakeESP([raw])
        src = TCPSource("127.0.0.1", esp.port)
        t0 = time.time()
        src.start()
        self.assertLess(time.time() - t0, 0.5)               # start() must not block
        got, kinds = drain(src, len(raw))
        src.stop(); esp.close()
        self.assertEqual(got, raw)
        self.assertEqual(kinds[0], 'connected')

    def test_reconnects_after_the_link_drops(self):
        raw = read_stream()
        esp = FakeESP([raw], close_after=True)
        src = TCPSource("127.0.0.1", esp.port)
        src.RECONNECT_DELAY = 0.2
        src.start()
        got, kinds = drain(src, len(raw) * 2, timeout=6)
        src.stop(); esp.close()
        self.assertGreaterEqual(esp.connections, 2)
        self.assertGreaterEqual(kinds.count('connected'), 2)
        self.assertIn('closed', kinds)

    def test_unreachable_host_reports_status_and_keeps_trying(self):
        s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
        src = TCPSource("127.0.0.1", port)
        src.RECONNECT_DELAY = 0.1
        src.start()
        time.sleep(0.6)
        src.stop()
        kinds = []
        while not src.queue.empty():
            kinds.append(src.queue.get_nowait()[0])
        self.assertGreaterEqual(kinds.count('status'), 2)

    def test_discard_mode_drops_data_but_keeps_reading(self):
        raw = read_stream()
        esp = FakeESP([raw])
        src = TCPSource("127.0.0.1", esp.port)
        src.discard = True
        src.start()
        time.sleep(1.0)
        src.stop(); esp.close()
        self.assertGreaterEqual(src.bytes_rx, len(raw))
        self.assertTrue(all(k != 'data' for k in
                            (src.queue.get_nowait()[0] for _ in range(src.queue.qsize()))))

    def test_backpressure_blocks_instead_of_dropping(self):
        raw = read_stream()
        esp = FakeESP([raw], chunk=50)
        src = TCPSource("127.0.0.1", esp.port)
        src.queue = queue.Queue(maxsize=3)                   # tiny queue, nobody reading
        src.start()
        time.sleep(0.5)
        self.assertLessEqual(src.queue.qsize(), 3)
        got, _ = drain(src, len(raw), timeout=8)             # now read everything
        src.stop(); esp.close()
        self.assertEqual(got, raw)                           # nothing was lost


class TestParserResync(unittest.TestCase):
    def test_resync_keeps_counters_but_rebaselines(self):
        raw = read_stream()
        p = FrameParser()
        p.feed(raw[:len(raw) // 2])
        frames = p.stats.frames
        p.resync()
        self.assertEqual(p.stats.frames, frames)
        self.assertFalse(p.attached)
        self.assertEqual(len(p.buf), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
