#!/usr/bin/env python3
"""CSV recording -> offline replay must reproduce exactly what decoding the raw stream gives."""

import os
import random
import tempfile
import unittest

from csv_recording import CsvRecorder, import_csv, main as csv_main
from export import export_csv, ExportOptions
from parser import FrameParser
from timeline import TimelineBuilder

HERE = os.path.dirname(os.path.abspath(__file__))
STREAMS = [os.path.join(HERE, "stream.bin"),
           os.path.join(HERE, "..", "ESP_CODE", "tools", "sample_stream.bin")]
STREAMS = [p for p in STREAMS if os.path.exists(p)]


def read(path: str, mode: str = "rb"):
    with open(path, mode) as f:
        return f.read()


def decode(data: bytes):
    """Reference: decode the raw bytes with an unlimited-history timeline."""
    parser, builder = FrameParser(), TimelineBuilder(max_edges=0)
    parser.on("data", builder.handle_data_frame)
    parser.on("stats", builder.handle_stats_frame)
    parser.feed(data)
    return builder.timeline


def record(data: bytes, path: str, seed: int = 1) -> CsvRecorder:
    """Feed the bytes to a CsvRecorder in random-sized chunks, like a socket would."""
    rng = random.Random(seed)
    rec = CsvRecorder(path)
    i = 0
    while i < len(data):
        n = rng.randint(1, 5000)
        rec.write(data[i:i + n])
        i += n
    rec.close()
    return rec


class TestCsvRecording(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "rec.csv")

    def tearDown(self):
        self.tmp.cleanup()

    def assert_same(self, a, b):
        self.assertEqual(a.sample_hz, b.sample_hz)
        self.assertEqual(a.end_sample(), b.end_sample())
        self.assertEqual(a.get_time_range(), b.get_time_range())
        for ch, (x, y) in enumerate(zip(a.channel_timelines, b.channel_timelines)):
            self.assertEqual(x._samples.tolist(), y._samples.tolist(), f"CH{ch} edge samples")
            self.assertEqual(bytes(x._levels), bytes(y._levels), f"CH{ch} edge levels")
            self.assertEqual(x.initial_state, y.initial_state, f"CH{ch} initial level")
        self.assertEqual([(g.start_sample, g.end_sample, g.reason) for g in a.gaps],
                         [(g.start_sample, g.end_sample, g.reason) for g in b.gaps])

    def test_replay_equals_direct_decode(self):
        self.assertTrue(STREAMS, "no sample stream found")
        for s in STREAMS:
            data = read(s)
            record(data, self.path)
            self.assert_same(decode(data), import_csv(self.path))

    def test_recording_started_mid_stream(self):
        data = read(STREAMS[-1])
        cut = len(data) // 3 + 7                       # lands in the middle of a frame
        record(data[cut:], self.path)
        self.assert_same(decode(data[cut:]), import_csv(self.path))

    def test_board_restart_inside_recording(self):
        data = read(STREAMS[-1])
        both = data + data                             # sample counter jumps back: a restart
        record(both, self.path)
        ref = decode(both)
        self.assertTrue(ref.restarts)
        self.assert_same(ref, import_csv(self.path))

    def test_memory_stays_bounded_while_recording(self):
        big = read(STREAMS[-1]) * 80                   # ~29k edges on the busiest channel (80 board restarts)
        rec = record(big, self.path)
        ref = decode(big)
        self.assertGreater(max(len(ct) for ct in ref.channel_timelines), 22_000)
        self.assertLess(max(len(ct) for ct in rec._builder.timeline.channel_timelines), 22_001)
        self.assert_same(ref, import_csv(self.path))   # ...yet the file holds every edge

    def test_truncated_recording_still_loads(self):
        data = read(STREAMS[-1])
        record(data, self.path)
        lines = read(self.path, "r").splitlines()
        self.assertTrue(lines[-1].startswith("T,"))
        with open(self.path, "w") as f:                # crash: no end row, last row cut short
            f.write("\n".join(lines[:-30]) + "\nE,12")
        with self.assertRaises(ValueError):            # a half-written row is reported, not guessed
            import_csv(self.path)
        with open(self.path, "w") as f:
            f.write("\n".join(lines[:-30]) + "\n")
        tl = import_csv(self.path)
        self.assertGreater(tl.get_edge_count(), 0)
        self.assertGreater(tl.end_sample(), 0)

    def test_edge_export_can_be_imported(self):
        data = read(STREAMS[-1])
        ref = decode(data)
        out = os.path.join(self.tmp.name, "edges.csv")
        with open(out, "w", newline="") as f:
            export_csv(ref, f, ExportOptions())
        tl = import_csv(out)
        self.assertEqual(tl.get_edge_count(), ref.get_edge_count())
        self.assertAlmostEqual(tl.sample_hz / ref.sample_hz, 1.0, places=3)
        for x, y in zip(tl.channel_timelines, ref.channel_timelines):
            self.assertEqual(x._samples.tolist(), y._samples.tolist())

    def test_rejects_other_files(self):
        for text in ("", "a,b,c\n1,2,3\n", "kind,sample\nE,x\n"):
            with open(self.path, "w") as f:
                f.write(text)
            with self.assertRaises(ValueError):
                import_csv(self.path)

    def test_command_line_converts_to_vcd(self):
        record(read(STREAMS[-1]), self.path)
        vcd = os.path.join(self.tmp.name, "out.vcd")
        self.assertEqual(csv_main([self.path, "--vcd", vcd]), 0)
        self.assertIn("$timescale", read(vcd, "r"))
        self.assertEqual(csv_main([os.path.join(self.tmp.name, "missing.csv")]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
