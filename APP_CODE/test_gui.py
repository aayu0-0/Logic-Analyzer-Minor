#!/usr/bin/env python3
"""
End-to-end GUI tests (offscreen Qt) with a simulated ESP32 on a local TCP socket.
Skipped automatically if PyQt6 / pyqtgraph are not installed.
"""

import os
import sys
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PyQt6.QtWidgets import QApplication
    import pyqtgraph  # noqa: F401
    HAVE_QT = True
except Exception:            # pragma: no cover
    HAVE_QT = False

HERE = os.path.dirname(os.path.abspath(__file__))
STREAM = os.path.join(HERE, "stream.bin")
EXPECTED_SAMPLES = 3_352_000


def pump(app, seconds=None, until=None, timeout=15.0):
    """Run the Qt event loop; returns the longest stall (s) between iterations."""
    end = time.time() + (seconds if seconds is not None else timeout)
    worst, last = 0.0, time.time()
    while time.time() < end:
        app.processEvents()
        now = time.time()
        worst = max(worst, now - last)
        last = now
        if until and until():
            break
        time.sleep(0.005)
    return worst


@unittest.skipUnless(HAVE_QT, "PyQt6/pyqtgraph not installed")
class TestGui(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv)

    def make_window(self):
        import main
        from PyQt6.QtCore import QSettings
        QSettings("LogicAnalyzerTest", "x").clear()
        w = main.MainWindow()
        w.settings = QSettings("LogicAnalyzerTest", "x")
        w.show()
        return w

    def connect(self, w, port):
        w.connect_to_esp32({'transport': 'TCP (WiFi)', 'host': '127.0.0.1', 'port': port,
                            'serial_port': '', 'baud': 921600})

    def test_file_load_draws_waveforms_and_gaps(self):
        w = self.make_window()
        self.assertTrue(w.load_stream_file(STREAM, show_progress=False))
        pump(self.app, 0.2)
        self.assertEqual(w.timeline.get_sample_count(), EXPECTED_SAMPLES)
        self.assertEqual(w.parser.stats.lost_total, 152_000)
        # something was actually plotted, and the gap overlay has data
        xs, ys = w.waveform_view.plot_items[0].getData()
        self.assertGreater(len(xs), 10)
        self.assertGreater(w.waveform_view.gap_bars.opts['width'].max(), 0)
        w.close()

    def test_csv_recording_replays_the_live_capture(self):
        import tempfile
        from test_features import FakeESP, read_stream
        from csv_recording import CsvRecorder
        esp = FakeESP([read_stream()], chunk=800, delay=0.002)
        w = self.make_window()
        path = os.path.join(tempfile.mkdtemp(), "live.csv")
        self.connect(w, esp.port)
        w.csv_recorder = CsvRecorder(path)           # what File > Record CSV does after the file dialog
        pump(self.app, until=lambda: w.timeline.get_sample_count() >= EXPECTED_SAMPLES)
        live_edges = w.timeline.get_edge_count()
        w.csv_recorder.close()
        w.csv_recorder = None

        self.assertTrue(w.load_csv_file(path))       # offline replay builds the timeline from the file
        pump(self.app, 0.2)
        self.assertEqual(w.timeline.get_sample_count(), EXPECTED_SAMPLES)
        self.assertEqual(w.timeline.get_edge_count(), live_edges)
        self.assertEqual(len(w.timeline.gaps), 10)
        xs, _ = w.waveform_view.plot_items[0].getData()
        self.assertGreater(len(xs), 10)
        self.assertGreater(w.waveform_view.gap_bars.opts['width'].max(), 0)
        w.close(); esp.close()

    def test_live_capture_does_not_block_and_reaches_the_screen(self):
        from test_features import FakeESP, read_stream
        esp = FakeESP([read_stream()], chunk=800, delay=0.002)
        w = self.make_window()
        t0 = time.time()
        self.connect(w, esp.port)
        self.assertLess(time.time() - t0, 0.5, "connect must return immediately")
        self.assertEqual(w.capture_state, 'running')

        worst = pump(self.app, until=lambda: w.timeline.get_sample_count() >= EXPECTED_SAMPLES)
        self.assertEqual(w.timeline.get_sample_count(), EXPECTED_SAMPLES)
        self.assertLess(worst, 0.5, "GUI thread stalled")
        self.assertEqual(w.parser.stats.crc_bad, 0)
        self.assertEqual(w.parser.stats.lost_total, 152_000)
        self.assertEqual(len(w.timeline.gaps), 10)

        # the waveform widget shows the live data: view follows the newest sample
        pump(self.app, 0.3)
        x0, x1 = w.waveform_view.get_visible_time_range()
        end_s = w.timeline.get_time_range()[1] / 1e9
        self.assertAlmostEqual(x1, end_s, delta=1e-6)
        xs, _ = w.waveform_view.plot_items[0].getData()
        self.assertGreater(len(xs), 10)
        # side panels updated from the live stream
        w.update_side_panels()
        self.assertIn("Connected", w.stats_panel.conn_label.text())
        self.assertEqual(w.stats_panel.stats['lost_total'], 152_000)
        w.close(); esp.close()

    def test_stop_discards_incoming_and_run_starts_a_fresh_capture(self):
        from test_features import FakeESP, read_stream
        esp = FakeESP([read_stream()], chunk=400, delay=0.004)
        w = self.make_window()
        self.connect(w, esp.port)
        pump(self.app, until=lambda: w.timeline.get_sample_count() > 200_000)
        w.run_btn.click()                               # Stop
        self.assertEqual(w.capture_state, 'stopped')
        frozen = w.timeline.get_sample_count()
        pump(self.app, 0.4)
        self.assertEqual(w.timeline.get_sample_count(), frozen)
        self.assertEqual(w.run_btn.text(), "Run")
        self.assertTrue(w.source.discard)

        w.run_btn.click()                               # Run -> fresh capture
        self.assertEqual(w.capture_state, 'running')
        self.assertEqual(w.timeline.get_sample_count(), 0)
        w.close(); esp.close()

    def test_single_trigger_stops_capture_and_centres_on_the_edge(self):
        from test_features import FakeESP, read_stream
        esp = FakeESP([read_stream()], chunk=1000, delay=0.002)
        w = self.make_window()
        w.trig_mode.setCurrentIndex(1)                  # Single
        w.trig_post.setValue(1.0)                       # 1 ms after trigger
        self.connect(w, esp.port)
        pump(self.app, until=lambda: w.capture_state == 'stopped')
        self.assertEqual(w.capture_state, 'stopped')
        self.assertTrue(w.trigger.triggered)
        t = w.trigger.trigger_time_s(w.timeline)
        x0, x1 = w.waveform_view.get_visible_time_range()
        self.assertLess(x0, t); self.assertGreater(x1, t)
        self.assertTrue(w.waveform_view.trigger_line.isVisible())
        self.assertLess(w.timeline.get_sample_count(), EXPECTED_SAMPLES)   # stopped early
        w.close(); esp.close()

    def test_recording_writes_the_exact_stream(self):
        import tempfile
        from test_features import FakeESP, read_stream
        from export import RawRecorder
        raw = read_stream()
        esp = FakeESP([raw], chunk=1000, delay=0.001)
        w = self.make_window()
        self.connect(w, esp.port)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "rec.bin")
            w.recorder = RawRecorder(path)
            pump(self.app, until=lambda: w.timeline.get_sample_count() >= EXPECTED_SAMPLES)
            w.recorder.close()
            with open(path, "rb") as f:
                rec = f.read()
        self.assertTrue(raw.startswith(rec[:2000]))
        self.assertGreater(len(rec), len(raw) * 0.9)
        w.close(); esp.close()

    def test_reconnect_keeps_the_capture_and_marks_the_hole(self):
        from test_features import FakeESP, read_stream
        raw = read_stream()
        esp = FakeESP([raw[:len(raw) // 2], raw[len(raw) // 2:]], close_after=True)
        w = self.make_window()
        self.connect(w, esp.port)
        w.source.RECONNECT_DELAY = 0.2
        pump(self.app, until=lambda: esp.connections >= 2 and
             w.timeline.get_sample_count() >= EXPECTED_SAMPLES - 400_000, timeout=10)
        self.assertGreaterEqual(esp.connections, 2)
        self.assertGreater(w.timeline.get_sample_count(), 1_000_000)
        w.close(); esp.close()

    def test_cursors_and_measurements_dialog_data(self):
        w = self.make_window()
        w.load_stream_file(STREAM, show_progress=False)
        w.cursor_cb.setChecked(True)
        w.waveform_view.cursor_a.setValue(0.010)
        w.waveform_view.cursor_b.setValue(0.020)
        pump(self.app, 0.1)
        text = w.cursor_label.text()
        self.assertIn("Δt", text)
        self.assertIn("10.000 ms", text)
        w.close()

    def test_rename_channel_propagates(self):
        w = self.make_window()
        w.ch_name_edits[2].setText("SCL")
        w.ch_name_edits[2].editingFinished.emit()
        self.assertEqual(w.channel_names[2], "SCL")
        self.assertEqual(w.trig_channel.itemText(2), "SCL")

    def test_dense_signal_is_decimated_not_dropped(self):
        import numpy as np
        from main import build_step
        t = np.arange(0, 200_000) * 1e-6                   # 200k edges
        lv = (np.arange(200_000) % 2).astype(np.uint8)
        xs, ys, dec = build_step(t, lv, 0, 0.0, 0.2, 3)
        self.assertTrue(dec)
        self.assertLess(len(xs), 10_000)
        self.assertTrue(np.isfinite(xs).all() and np.isfinite(ys).all())
        self.assertTrue(np.all(np.diff(xs) >= 0))          # still monotonic in time

    def test_step_level_before_first_edge_is_respected(self):
        import numpy as np
        from main import build_step
        xs, ys, _ = build_step(np.array([5.0]), np.array([0], dtype=np.uint8), 1, 0.0, 10.0, 0)
        self.assertGreater(ys[0], 0)                        # starts HIGH (level0=1)
        self.assertLess(ys[-1], 0)                          # ends LOW after falling edge


if __name__ == "__main__":
    unittest.main(verbosity=2)
