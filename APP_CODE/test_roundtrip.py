#!/usr/bin/env python3
"""End-to-end check: firmware packetizer/RLE (C++) -> frame parser + timeline (Python).

Compiles ESP_CODE/tools/host_test/test_packet.cpp with g++, lets it write the byte stream it
produces for four link conditions (clean, DMA overruns, full TX queue, both) together with what
the C++ receiver reconstructed from it, then feeds the same bytes through this app's parser and
timeline and compares every sample of every channel.  Skipped when g++ is not installed.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ESP = os.path.join(HERE, "..", "ESP_CODE")
sys.path.insert(0, HERE)

from parser import FrameParser          # noqa: E402
from timeline import TimelineBuilder    # noqa: E402

CASES = ["case_0_nodma", "case_0_dma", "case_30_nodma", "case_30_dma"]


@unittest.skipUnless(shutil.which("g++") and os.path.isdir(ESP), "needs g++ and ../ESP_CODE")
class TestFirmwareToApp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="la_roundtrip_")
        host = os.path.join(ESP, "tools", "host_test")
        exe = os.path.join(cls.tmp, "test_packet")
        subprocess.run(["g++", "-std=c++17", "-O2", "-I" + os.path.join(ESP, "include"),
                        os.path.join(host, "test_packet.cpp"),
                        os.path.join(ESP, "src", "packet.cpp"),
                        os.path.join(ESP, "src", "compress.cpp"), "-o", exe],
                       check=True, capture_output=True)
        subprocess.run([exe, "--dump", cls.tmp], check=True, capture_output=True, cwd=cls.tmp)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def check_case(self, name):
        with open(os.path.join(self.tmp, name + ".bin"), "rb") as f:
            data = f.read()
        ref = np.fromfile(os.path.join(self.tmp, name + ".tl"), dtype=np.uint16)

        parser, builder = FrameParser(), TimelineBuilder(max_edges=0)
        parser.on("data", builder.handle_data_frame)
        parser.on("stats", builder.handle_stats_frame)
        parser.feed(data)
        tl = builder.timeline
        self.assertEqual(parser.stats.crc_bad, 0)

        # Samples after the last received packet are unknowable on the PC (a dropped final
        # packet is only reported by the packet that follows it), so compare up to end_sample.
        n = min(len(ref), tl.end_sample())
        ref = ref[:n]
        gap = np.zeros(n, bool)
        for g in tl.gaps:
            gap[g.start_sample:min(g.end_sample, n)] = True
        known = ref != 0x100
        self.assertFalse((known & gap).any(), "a sample the firmware delivered was marked as a gap")
        self.assertFalse((~known & ~gap).any(), "a lost sample was not marked as a gap")

        pos = np.arange(n)
        for ch in range(8):
            ct = tl.channel_timelines[ch]
            smp = np.frombuffer(ct._samples, dtype=np.int64)
            lv = np.frombuffer(bytes(ct._levels), dtype=np.uint8)
            idx = np.searchsorted(smp, pos, side="right") - 1
            level = np.where(idx >= 0, lv[np.clip(idx, 0, None)] if len(lv) else 0, ct.initial_state)
            want = (ref & 0xFF) >> ch & 1
            self.assertFalse(((level != want) & known & ~gap).any(), f"{name}: wrong level on CH{ch}")

    def test_clean_link(self):          self.check_case("case_0_nodma")
    def test_dma_overruns(self):        self.check_case("case_0_dma")
    def test_full_tx_queue(self):       self.check_case("case_30_nodma")
    def test_overruns_and_drops(self): self.check_case("case_30_dma")


if __name__ == "__main__":
    unittest.main(verbosity=2)
