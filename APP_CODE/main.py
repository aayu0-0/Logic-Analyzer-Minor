#!/usr/bin/env python3
"""
ESP32 Logic Analyzer - Desktop Application

Threading model
---------------
A background thread (parser.TCPSource / SerialSource) only reads bytes and puts
them on a queue.  The GUI thread drains that queue from a QTimer, feeds the
frame parser and timeline, and redraws.  The parser, timeline and all widgets
therefore live in one thread and need no locking, and the GUI never blocks on
the network.

Usage:  python main.py [capture.bin]
"""

import os
import queue
import sys
import time
import traceback
from typing import List, Optional, Tuple

if sys.version_info < (3, 10):
    sys.exit("ESP32 Logic Analyzer needs Python 3.10 or newer (found %d.%d)" % sys.version_info[:2])

import numpy as np
from PyQt6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout,
                             QHBoxLayout, QLabel, QSlider, QSpinBox, QDoubleSpinBox,
                             QPushButton, QCheckBox, QFrame, QToolBar, QFileDialog,
                             QMessageBox, QDialog, QDialogButtonBox, QFormLayout,
                             QLineEdit, QComboBox, QStatusBar, QScrollArea,
                             QGroupBox, QInputDialog, QProgressDialog, QTableWidget,
                             QTableWidgetItem, QHeaderView)
from PyQt6.QtCore import Qt, QTimer, pyqtSignal, QSettings
from PyQt6.QtGui import QAction, QColor, QKeySequence

import pyqtgraph as pg
from pyqtgraph import PlotWidget

from parser import (FrameParser, StatsFrame, TCPSource, SerialSource,
                    list_serial_ports)
from timeline import Timeline, TimelineBuilder, DEFAULT_MAX_EDGES
from measurements import (measure_all_channels, measure_cursor_delta,
                          ChannelMeasurements)
from export import (export_vcd, export_csv, export_csv_gaps, ExportOptions,
                    RawRecorder)
from csv_recording import CsvRecorder, import_csv
from trigger import Trigger, TriggerConfig, EDGE_MODES

# --- Constants ---------------------------------------------------------------
CHANNEL_COLORS = [
    '#FF6B6B', '#4ECDC4', '#FFE66D', '#95E1D3',
    '#F38181', '#AA96DA', '#FCBAD3', '#A8D8EA',
]
DEFAULT_NAMES = [f'CH{i}' for i in range(8)]
GAP_COLOR = '#888888'
BACKGROUND_COLOR = '#1e1e1e'
GRID_COLOR = '#333333'
TEXT_COLOR = '#ffffff'

MAX_DRAW_EDGES = 3000    # edges per channel before drawing switches to decimated mode
DECIMATE_BINS = 1000
FRAME_MS = 33            # GUI refresh period (~30 FPS)
PUMP_BUDGET_S = 0.025    # max time spent decoding per GUI tick
STALL_S = 2.0            # firmware heartbeat is ~20 ms; this long means trouble
DEMO_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stream.bin")


def fmt_time(s: float) -> str:
    a = abs(s)
    if a == 0:
        return "0 s"
    if a >= 1:
        return f"{s:.4f} s"
    if a >= 1e-3:
        return f"{s * 1e3:.3f} ms"
    if a >= 1e-6:
        return f"{s * 1e6:.3f} µs"
    return f"{s * 1e9:.1f} ns"


def fmt_freq(hz: Optional[float]) -> str:
    if not hz:
        return "N/A"
    if hz >= 1e6:
        return f"{hz / 1e6:.3f} MHz"
    if hz >= 1e3:
        return f"{hz / 1e3:.3f} kHz"
    return f"{hz:.2f} Hz"


# --- Waveform drawing ----------------------------------------------------------

def build_step(times: np.ndarray, levels: np.ndarray, level0: int,
               t0: float, t1: float, ch: int,
               max_edges: int = MAX_DRAW_EDGES,
               bins: int = DECIMATE_BINS) -> Tuple[np.ndarray, np.ndarray, bool]:
    """
    Step-waveform x/y arrays for one channel over [t0, t1] (seconds).

    ``times``/``levels`` are the edges inside the window and ``level0`` is the
    level in force at t0 (the level *before* the first edge).  Returns
    (xs, ys, decimated).  With more than ``max_edges`` edges the window is
    split into ``bins`` columns: a column with several edges is drawn as a
    zigzag block, so dense activity stays visible without drawing every edge.
    """
    hi, lo = ch + 0.35, ch - 0.35
    n = len(times)
    y0 = hi if level0 else lo
    if n <= max_edges:
        xs = np.empty(2 * n + 2)
        ys = np.empty(2 * n + 2)
        xs[0], xs[-1] = t0, t1
        xs[1:-1:2] = times
        xs[2:-1:2] = times
        yl = np.where(levels > 0, hi, lo)
        ys[0] = y0
        if n:
            ys[1:-1:2] = np.concatenate(([y0], yl[:-1]))
            ys[2:-1:2] = yl
            ys[-1] = yl[-1]
        else:
            ys[-1] = y0
        return xs, ys, False

    bx = np.linspace(t0, t1, bins + 1)
    idx = np.searchsorted(times, bx)
    idx[-1] = n
    counts = np.diff(idx)
    prev_i = np.maximum(idx[:-1] - 1, 0)
    lev_start = np.where(idx[:-1] > 0, levels[prev_i], level0)
    lev_end = np.where(counts > 0, levels[np.maximum(idx[1:] - 1, 0)], lev_start)
    ys_ = np.where(lev_start > 0, hi, lo)
    ye_ = np.where(lev_end > 0, hi, lo)
    x0, x1 = bx[:-1], bx[1:]
    dx = x1 - x0
    te = times[np.minimum(idx[:-1], n - 1)]

    X = np.empty((bins, 5))
    Y = np.empty((bins, 5))
    steady = counts == 0
    single = counts == 1
    busy = counts >= 2
    # steady: flat line
    X[steady] = (x0[steady, None] + dx[steady, None] * np.array([0, .25, .5, .75, 1]))
    Y[steady] = ys_[steady, None]
    # single edge: draw the real transition
    X[single] = np.stack([x0[single], te[single], te[single], x1[single], x1[single]], axis=1)
    Y[single] = np.stack([ys_[single], ys_[single], ye_[single], ye_[single], ye_[single]], axis=1)
    # busy: zigzag block
    X[busy] = (x0[busy, None] + dx[busy, None] * np.array([0, .25, .5, .75, 1]))
    Y[busy] = np.stack([np.full(busy.sum(), lo), np.full(busy.sum(), hi),
                        np.full(busy.sum(), lo), np.full(busy.sum(), hi), ye_[busy]], axis=1)
    return X.ravel(), Y.ravel(), True


class WaveformView(PlotWidget):
    """Main waveform plotting widget with zoom/pan, gaps and cursors."""

    range_changed = pyqtSignal(float, float)
    user_navigated = pyqtSignal()
    cursors_changed = pyqtSignal(float, float)
    decimation_changed = pyqtSignal(bool)

    def __init__(self, timeline: Timeline, names: Optional[List[str]] = None, parent=None):
        super().__init__(parent)
        self.timeline = timeline
        self.channel_names = list(names or DEFAULT_NAMES)
        self._decimated = False

        self.setBackground(BACKGROUND_COLOR)
        self.showGrid(x=True, y=False, alpha=0.3)
        self.setLabel('bottom', 'Time', units='s')
        for side in ('bottom', 'left'):
            self.getAxis(side).setPen(GRID_COLOR)
            self.getAxis(side).setTextPen(TEXT_COLOR)
        self.getAxis('left').setWidth(70)
        self.set_channel_names(self.channel_names)
        self.setYRange(-0.7, 7.7, padding=0)
        self.setMouseEnabled(x=True, y=False)

        # Gaps are UNKNOWN time: an opaque band covers the traces so no level is
        # implied there (cursors and the trigger marker stay on top of it).
        self.gap_bars = pg.BarGraphItem(x0=[0], y0=[0], width=[0], height=[0],
                                        brush=pg.mkBrush('#4a4a4a'),
                                        pen=pg.mkPen('#777777', width=1))
        self.gap_bars.setZValue(5)
        self.addItem(self.gap_bars)

        self.plot_items = []
        for ch in range(8):
            item = pg.PlotDataItem(pen=pg.mkPen(CHANNEL_COLORS[ch], width=1.5), antialias=False)
            self.addItem(item)
            self.plot_items.append(item)
        self.channel_visible = [True] * 8

        # Trigger marker
        self.trigger_line = pg.InfiniteLine(
            angle=90, pen=pg.mkPen('#44dd66', width=1.5),
            label='T', labelOpts={'position': 0.04, 'color': '#44dd66', 'fill': BACKGROUND_COLOR})
        self.trigger_line.setVisible(False)
        self.trigger_line.setZValue(10)
        self.addItem(self.trigger_line)

        # Measurement cursors (draggable)
        self.cursor_a = self._make_cursor('A', '#FFD700')
        self.cursor_b = self._make_cursor('B', '#00BFFF')

        self.vb = self.getViewBox()
        self.vb.sigXRangeChanged.connect(self._on_xrange_changed)
        self.vb.sigRangeChangedManually.connect(lambda *_: self.user_navigated.emit())
        self.fit_all()

    # -- cursors -----------------------------------------------------------
    def _make_cursor(self, label: str, color: str) -> pg.InfiniteLine:
        line = pg.InfiniteLine(
            angle=90, movable=True, pen=pg.mkPen(color, width=1, style=Qt.PenStyle.DashLine),
            label=label, labelOpts={'position': 0.96, 'color': color, 'fill': BACKGROUND_COLOR})
        line.setVisible(False)
        line.setZValue(10)
        line.sigPositionChanged.connect(lambda *_: self.cursors_changed.emit(*self.cursor_times()))
        self.addItem(line)
        return line

    def cursor_times(self) -> Tuple[float, float]:
        return float(self.cursor_a.value()), float(self.cursor_b.value())

    def show_cursors(self, visible: bool):
        if visible:
            x0, x1 = self.get_visible_time_range()
            for line, frac in ((self.cursor_a, 1 / 3), (self.cursor_b, 2 / 3)):
                if not (x0 <= line.value() <= x1):
                    line.setValue(x0 + (x1 - x0) * frac)
        self.cursor_a.setVisible(visible)
        self.cursor_b.setVisible(visible)
        self.cursors_changed.emit(*self.cursor_times())

    def set_trigger_marker(self, time_s: Optional[float]):
        if time_s is None:
            self.trigger_line.setVisible(False)
        else:
            self.trigger_line.setValue(time_s)
            self.trigger_line.setVisible(True)

    # -- drawing -----------------------------------------------------------
    def set_channel_names(self, names: List[str]):
        self.channel_names = list(names)
        self.getAxis('left').setTicks([[(i, self.channel_names[i]) for i in range(8)]])

    def _on_xrange_changed(self, viewbox, ranges):
        try:
            x_min, x_max = float(ranges[0]), float(ranges[1])
        except Exception:
            x_min, x_max = (float(v) for v in viewbox.viewRange()[0])
        self.range_changed.emit(x_min, x_max)
        self._redraw(x_min, x_max)

    def _clear(self):
        for item in self.plot_items:
            item.setData([], [])
        self.gap_bars.setOpts(x0=np.zeros(1), y0=np.zeros(1), width=np.zeros(1), height=np.zeros(1))

    def _redraw(self, x_min_s: float, x_max_s: float):
        tl = self.timeline
        cap0_ns, cap1_ns = tl.get_time_range()
        d0 = max(x_min_s, cap0_ns / 1e9)          # never draw outside the capture
        d1 = min(x_max_s, cap1_ns / 1e9)
        if cap1_ns <= cap0_ns or d1 <= d0:
            self._clear()
            return

        p_ns = tl.sample_period_ns
        p_s = p_ns / 1e9
        s0 = int(d0 / p_s)
        s1 = int(d1 / p_s) + 1
        decimated = False
        for ch in range(8):
            ct = tl.channel_timelines[ch]
            samples, levels = ct.arrays(s0, s1)
            level0 = ct.level_at(s0 - 1)           # level in force at the window start
            xs, ys, dec = build_step(samples * p_s, levels, level0, d0, d1, ch)
            decimated |= dec
            self.plot_items[ch].setData(xs, ys)

        gaps = tl.get_gaps_in_range(int(d0 * 1e9), int(d1 * 1e9))
        if gaps:
            min_w = (x_max_s - x_min_s) / max(self.width(), 1) * 2   # always >= 2 px
            gx0 = np.array([max(g.start_time_ns / 1e9, d0) for g in gaps])
            gx1 = np.array([min(g.end_time_ns / 1e9, d1) for g in gaps])
            self.gap_bars.setOpts(x0=gx0, y0=np.full(len(gaps), -0.5),
                                  width=np.maximum(gx1 - gx0, min_w),
                                  height=np.full(len(gaps), 8.0))
        else:
            self.gap_bars.setOpts(x0=np.zeros(1), y0=np.zeros(1), width=np.zeros(1), height=np.zeros(1))

        if decimated != self._decimated:
            self._decimated = decimated
            self.decimation_changed.emit(decimated)

    def refresh(self):
        x0, x1 = self.get_visible_time_range()
        self._redraw(x0, x1)

    def set_time_range(self, start_s: float, end_s: float):
        self.setXRange(start_s, end_s, padding=0)

    def get_visible_time_range(self) -> Tuple[float, float]:
        x = self.vb.viewRange()[0]
        return (x[0], x[1])

    def set_channel_visible(self, channel: int, visible: bool):
        self.channel_visible[channel] = visible
        self.plot_items[channel].setVisible(visible)

    def update_timeline(self, timeline: Timeline, fit: bool = True):
        self.timeline = timeline
        self.set_trigger_marker(None)
        if fit:
            self.fit_all()
        else:
            self.refresh()

    def fit_all(self):
        start_ns, end_ns = self.timeline.get_time_range()
        if end_ns > start_ns:
            self.setXRange(start_ns / 1e9, end_ns / 1e9, padding=0)
        else:
            self.setXRange(0, 1, padding=0)
        self.refresh()


# --- Panels ----------------------------------------------------------------------

class StatsPanel(QWidget):
    """Live values from STATS frames plus link-quality counters."""

    ROWS = [
        ('Sample Rate', 'sample_hz', lambda v: f"{v / 1e6:.2f} MHz"),
        ('Buffers Produced', 'produced', lambda v: f"{v:,}"),
        ('Buffers Consumed', 'consumed', lambda v: f"{v:,}"),
        ('Lost Buffers', 'lost_buffers', lambda v: f"{v:,}"),
        ('Max Proc (µs)', 'max_proc_us', lambda v: f"{v:,}"),
        ('TX Dropped Pkts', 'tx_drop_pkts', lambda v: f"{v:,}"),
        ('TX Dropped Samples', 'tx_drop_samples', lambda v: f"{v:,}"),
        ('CRC Errors', 'crc_bad', lambda v: f"{v:,}"),
        ('Missing Frames', 'seq_gaps', lambda v: f"{v:,}"),
        ('Total Lost Samples', 'lost_total', lambda v: f"{v:,}"),
        ('Data Rate', 'rate_kbs', lambda v: f"{v:,.1f} KB/s"),
        ('Frames / s', 'fps', lambda v: f"{v:,.0f}"),
        ('Edges Stored', 'edges', lambda v: f"{v:,}"),
    ]
    WARN_KEYS = ('lost_buffers', 'tx_drop_pkts', 'crc_bad', 'seq_gaps', 'lost_total')

    def __init__(self, parent=None):
        super().__init__(parent)
        self.stats = {key: 0 for _, key, _ in self.ROWS}
        self.stats['sample_hz'] = 5_000_000
        layout = QVBoxLayout(self)
        layout.setSpacing(4)
        layout.setContentsMargins(8, 8, 8, 8)
        title = QLabel("STATISTICS")
        title.setStyleSheet("font-weight: bold; font-size: 12px; color: #888;")
        layout.addWidget(title)

        self.labels = {}
        for text, key, fmt in self.ROWS:
            row = QHBoxLayout()
            name = QLabel(text)
            name.setStyleSheet("color: #aaa; font-size: 11px;")
            value = QLabel("0")
            value.setStyleSheet("color: #fff; font-size: 11px; font-family: monospace;")
            value.setAlignment(Qt.AlignmentFlag.AlignRight)
            self.labels[key] = (value, fmt)
            row.addWidget(name)
            row.addStretch()
            row.addWidget(value)
            layout.addLayout(row)

        self.conn_label = QLabel("● Disconnected")
        self.conn_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.conn_label.setWordWrap(True)
        layout.addWidget(self.conn_label)
        self.set_connection("idle")
        self._refresh()

    def update_stats(self, f: StatsFrame):
        for key in ('sample_hz', 'produced', 'consumed', 'lost_buffers',
                    'max_proc_us', 'tx_drop_pkts', 'tx_drop_samples'):
            self.stats[key] = getattr(f, key)
        self._refresh()

    def update_decoder_stats(self, crc_bad: int, seq_gaps: int, lost_total: int):
        self.stats.update(crc_bad=crc_bad, seq_gaps=seq_gaps, lost_total=lost_total)
        self._refresh()

    def update_rates(self, rate_kbs: float, fps: float, edges: int):
        self.stats.update(rate_kbs=rate_kbs, fps=fps, edges=edges)
        self._refresh()

    def clear(self):
        for key in self.stats:
            if key != 'sample_hz':
                self.stats[key] = 0
        self._refresh()

    def set_connection(self, state: str, detail: str = ""):
        text, color = {
            'connected': ("● Connected", '#6f6'),
            'connecting': ("● Connecting...", '#fc6'),
            'reconnecting': ("● Link lost - reconnecting...", '#fc6'),
            'nodata': ("● Connected, but no data", '#f90'),
            'stopped': ("● Disconnected", '#f66'),
            'idle': ("● Disconnected", '#f66'),
        }.get(state, (state, '#f66'))
        if detail:
            text += f"\n{detail}"
        self.conn_label.setText(text)
        self.conn_label.setStyleSheet(f"color: {color}; font-size: 11px; font-weight: bold;")

    def _refresh(self):
        for key, (label, fmt) in self.labels.items():
            label.setText(fmt(self.stats[key]))
            warn = key in self.WARN_KEYS and self.stats[key] > 0
            label.setStyleSheet("color: %s; font-size: 11px; font-family: monospace;"
                                % ('#ff8844' if warn else '#fff'))


class MeasurementsDialog(QDialog):
    """Per-channel measurements over the visible range."""

    def __init__(self, measurements: List[ChannelMeasurements], names: List[str],
                 range_text: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Channel Measurements")
        self.resize(780, 360)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(f"Range: {range_text}   (gaps are excluded from duty cycle, "
                                f"pulse widths and periods)"))
        cols = ['Channel', 'Edges', 'Frequency', 'Period', 'Duty Cycle',
                'High Pulse', 'Low Pulse']
        table = QTableWidget(len(measurements), len(cols))
        table.setHorizontalHeaderLabels(cols)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        for row, m in enumerate(measurements):
            vals = [
                names[m.channel] if m.channel < len(names) else f"CH{m.channel}",
                f"{m.edge_count:,} ({m.rising_edges}↑ {m.falling_edges}↓)",
                fmt_freq(m.frequency_hz),
                fmt_time(m.period_s) if m.period_s is not None else "N/A",
                f"{m.duty_cycle_pct:.1f} %" if m.duty_cycle_pct is not None else "N/A",
                fmt_time(m.high_pulse_s) if m.high_pulse_s is not None else "N/A",
                fmt_time(m.low_pulse_s) if m.low_pulse_s is not None else "N/A",
            ]
            for c, v in enumerate(vals):
                table.setItem(row, c, QTableWidgetItem(v))
        layout.addWidget(table)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class ConnectDialog(QDialog):
    """Connection settings (TCP over WiFi or UART)."""

    def __init__(self, settings: QSettings, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Connect to ESP32")
        layout = QFormLayout(self)

        self.transport_combo = QComboBox()
        self.transport_combo.addItems(["TCP (WiFi)", "Serial"])
        self.host_edit = QLineEdit(str(settings.value("conn/host", "esp32-la.local")))
        self.host_edit.setToolTip("IP printed on the ESP32 serial monitor, or esp32-la.local")
        self.port_edit = QSpinBox()
        self.port_edit.setRange(1, 65535)
        self.port_edit.setValue(int(settings.value("conn/port", 5000)))

        self.serial_combo = QComboBox()
        self.serial_combo.setEditable(True)
        self.serial_combo.addItems(list_serial_ports())
        self.serial_combo.setCurrentText(str(settings.value("conn/serial", "")))
        self.baud_edit = QSpinBox()
        self.baud_edit.setRange(9600, 3000000)
        self.baud_edit.setValue(int(settings.value("conn/baud", 921600)))

        layout.addRow("Transport:", self.transport_combo)
        layout.addRow("Host/IP:", self.host_edit)
        layout.addRow("Port:", self.port_edit)
        layout.addRow("Serial port:", self.serial_combo)
        layout.addRow("Baud rate:", self.baud_edit)
        self.transport_combo.setCurrentText(str(settings.value("conn/transport", "TCP (WiFi)")))
        self.transport_combo.currentTextChanged.connect(self._sync)
        self._sync()

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                                   QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def _sync(self):
        tcp = self.transport_combo.currentText().startswith("TCP")
        self.host_edit.setEnabled(tcp)
        self.port_edit.setEnabled(tcp)
        self.serial_combo.setEnabled(not tcp)
        self.baud_edit.setEnabled(not tcp)

    def get_settings(self) -> dict:
        return {
            'host': self.host_edit.text().strip(),
            'port': self.port_edit.value(),
            'transport': self.transport_combo.currentText(),
            'serial_port': self.serial_combo.currentText().strip(),
            'baud': self.baud_edit.value(),
        }


class ExportDialog(QDialog):
    """Export options."""

    FORMATS = ["VCD (PulseView/GTKWave)", "CSV (Edges)", "CSV (Gaps)"]

    def __init__(self, initial: int = 0, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Export Data")
        layout = QFormLayout(self)
        self.format_combo = QComboBox()
        self.format_combo.addItems(self.FORMATS)
        self.format_combo.setCurrentIndex(initial)
        self.channels_edit = QLineEdit("0-7")
        self.channels_edit.setToolTip("Channel range, e.g. 0-3 or 0,2,4")
        self.start_time = QLineEdit("0")
        self.end_time = QLineEdit("")
        self.end_time.setPlaceholderText("End of capture")
        layout.addRow("Format:", self.format_combo)
        layout.addRow("Channels:", self.channels_edit)
        layout.addRow("Start Time (s):", self.start_time)
        layout.addRow("End Time (s):", self.end_time)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                                   QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def get_options(self, names: List[str]) -> ExportOptions:
        """Raises ValueError for malformed input."""
        opts = ExportOptions(channel_names=list(names))
        text = self.channels_edit.text().strip()
        if text:
            chans: List[int] = []
            for part in text.split(','):
                part = part.strip()
                if '-' in part:
                    a, b = part.split('-')
                    chans.extend(range(int(a), int(b) + 1))
                elif part:
                    chans.append(int(part))
            opts.channels = chans
        opts.start_time_s = float(self.start_time.text() or 0)
        if self.end_time.text().strip():
            opts.end_time_s = float(self.end_time.text())
        return opts

    def get_format(self) -> str:
        return self.format_combo.currentText()


# --- Main window ------------------------------------------------------------------

class MainWindow(QMainWindow):
    """Main application window."""

    def __init__(self):
        super().__init__()
        self.setWindowTitle("ESP32 Logic Analyzer")
        self.resize(1400, 900)

        self.settings = QSettings("LogicAnalyzer", "ESP32LogicAnalyzer")
        self.max_edges = int(self.settings.value("max_edges", DEFAULT_MAX_EDGES))
        saved = self.settings.value("channel_names")
        self.channel_names: List[str] = (list(saved) if isinstance(saved, list) and len(saved) == 8
                                         else list(DEFAULT_NAMES))

        self.source = None                 # TCPSource / SerialSource while connected
        self.recorder: Optional[RawRecorder] = None
        self.csv_recorder: Optional[CsvRecorder] = None
        self.capture_state = 'idle'        # idle (file / not connected) | running | stopped
        self.trigger_cfg = TriggerConfig()
        self.trigger = Trigger(self.trigger_cfg)
        self.last_stats: Optional[StatsFrame] = None
        self.live_window_s = 0.01
        self._rate_t = time.monotonic()
        self._rate_bytes = 0
        self._rate_frames = 0
        self._tick = 0

        self._new_pipeline()
        self.setup_ui()
        self.create_actions()
        self.create_menus()
        self.create_toolbar()
        self.set_run_state(False)
        self.run_btn.setEnabled(False)

        self.update_timer = QTimer(self)
        self.update_timer.timeout.connect(self.update_view)
        self.update_timer.start(FRAME_MS)

        geometry = self.settings.value("geometry")
        if geometry:
            self.restoreGeometry(geometry)

    # -- data pipeline -------------------------------------------------------
    def _new_pipeline(self):
        """Fresh parser + timeline (start of a new capture or file load)."""
        self.builder = TimelineBuilder(max_edges=self.max_edges)
        self.timeline = self.builder.timeline
        self.parser = FrameParser()
        self.parser.on('data', self._on_data_frame)
        self.parser.on('stats', self.builder.handle_stats_frame)
        self.parser.on('stats', self._on_stats_frame)
        self._halted = False               # set by the trigger: ignore further frames
        self.trigger.reset()
        self.last_stats = None
        self._rate_t = time.monotonic()
        self._rate_bytes = 0
        self._rate_frames = 0
        if hasattr(self, 'waveform_view'):
            self.waveform_view.update_timeline(self.timeline, fit=False)
            self.stats_panel.clear()

    def _on_data_frame(self, frame):
        """Per-frame hook: build the timeline, then evaluate the trigger.

        Checking per frame (not per received chunk) stops the capture within one
        frame of the post-trigger window, however much data arrived at once."""
        if self._halted:
            return
        self.builder.handle_data_frame(frame)
        if self.trigger_cfg.enabled and self.capture_state == 'running':
            if self.trigger.poll(self.timeline):
                self.waveform_view.set_trigger_marker(self.trigger.trigger_time_s(self.timeline))
            if self.trigger.capture_complete(self.timeline):
                self._halted = True

    def _on_stats_frame(self, frame: StatsFrame):
        self.last_stats = frame
        self.stats_panel.update_stats(frame)

    # -- UI construction -------------------------------------------------------
    def setup_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QHBoxLayout(central)
        main_layout.setContentsMargins(4, 4, 4, 4)
        main_layout.setSpacing(4)

        self.waveform_view = WaveformView(self.timeline, self.channel_names)
        self.waveform_view.range_changed.connect(self.on_range_changed)
        self.waveform_view.user_navigated.connect(self.on_user_navigated)
        self.waveform_view.cursors_changed.connect(self.update_cursor_readout)
        self.waveform_view.decimation_changed.connect(self.on_decimation_changed)
        main_layout.addWidget(self.waveform_view, stretch=4)

        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 4, 0)
        layout.setSpacing(6)
        self.create_control_panel(layout)
        self.create_trigger_panel(layout)
        self.create_cursor_panel(layout)
        self.stats_panel = StatsPanel()
        layout.addWidget(self.stats_panel)
        layout.addStretch()

        scroll = QScrollArea()
        scroll.setWidget(panel)
        scroll.setWidgetResizable(True)
        scroll.setFixedWidth(330)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        main_layout.addWidget(scroll)

        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("Ready - File > Open Stream, or Connection > Connect")
        self.decim_label = QLabel("")
        self.decim_label.setStyleSheet("color: #fc6;")
        self.status_bar.addPermanentWidget(self.decim_label)
        self.time_range_label = QLabel("")
        self.status_bar.addPermanentWidget(self.time_range_label)

    def create_control_panel(self, parent_layout):
        box = QGroupBox("CONTROLS")
        layout = QVBoxLayout(box)

        row = QHBoxLayout()
        row.addWidget(QLabel("Time/Div:"))
        self.tdiv_combo = QComboBox()
        self.tdiv_combo.addItems([
            "1 µs/div", "2 µs/div", "5 µs/div", "10 µs/div", "20 µs/div", "50 µs/div",
            "100 µs/div", "200 µs/div", "500 µs/div", "1 ms/div", "2 ms/div", "5 ms/div",
            "10 ms/div", "20 ms/div", "50 ms/div", "100 ms/div", "200 ms/div",
            "500 ms/div", "1 s/div", "2 s/div", "5 s/div", "10 s/div", "30 s/div",
        ])
        self.tdiv_combo.setCurrentText("1 ms/div")
        self.tdiv_combo.currentTextChanged.connect(self.on_time_div_changed)
        row.addWidget(self.tdiv_combo)
        layout.addLayout(row)

        layout.addWidget(QLabel("Position:"))
        self.pos_slider = QSlider(Qt.Orientation.Horizontal)
        self.pos_slider.setRange(0, 1000)
        self.pos_slider.valueChanged.connect(self.on_pos_changed)
        layout.addWidget(self.pos_slider)

        btns = QHBoxLayout()
        self.fit_btn = QPushButton("Fit All")
        self.fit_btn.clicked.connect(self.fit_all)
        btns.addWidget(self.fit_btn)
        self.run_btn = QPushButton("Run")
        self.run_btn.setCheckable(True)
        self.run_btn.clicked.connect(self.toggle_capture)
        btns.addWidget(self.run_btn)
        layout.addLayout(btns)

        self.follow_cb = QCheckBox("Follow live data")
        self.follow_cb.setChecked(True)
        layout.addWidget(self.follow_cb)

        layout.addWidget(QLabel("Channels (double-click name to rename):"))
        self.ch_checkboxes: List[QCheckBox] = []
        self.ch_name_edits: List[QLineEdit] = []
        for i in range(8):
            r = QHBoxLayout()
            cb = QCheckBox()
            cb.setChecked(True)
            cb.setStyleSheet(f"QCheckBox::indicator:checked {{ background: {CHANNEL_COLORS[i]}; }}")
            cb.toggled.connect(lambda checked, ch=i: self.on_channel_toggled(ch, checked))
            edit = QLineEdit(self.channel_names[i])
            edit.setMaxLength(16)
            edit.setStyleSheet(f"color: {CHANNEL_COLORS[i]}; font-size: 11px;")
            edit.editingFinished.connect(self.on_names_edited)
            r.addWidget(cb)
            r.addWidget(edit)
            layout.addLayout(r)
            self.ch_checkboxes.append(cb)
            self.ch_name_edits.append(edit)
        parent_layout.addWidget(box)

    def create_trigger_panel(self, parent_layout):
        box = QGroupBox("TRIGGER (software, single-shot)")
        form = QFormLayout(box)
        self.trig_mode = QComboBox()
        self.trig_mode.addItems(["Off (free run)", "Single"])
        self.trig_channel = QComboBox()
        self.trig_channel.addItems(self.channel_names)
        self.trig_edge = QComboBox()
        self.trig_edge.addItems(["Rising", "Falling", "Either"])
        self.trig_post = QDoubleSpinBox()
        self.trig_post.setRange(0.001, 60000)
        self.trig_post.setDecimals(3)
        self.trig_post.setValue(5.0)
        self.trig_post.setSuffix(" ms")
        self.trig_label = QLabel("Off")
        self.trig_label.setWordWrap(True)
        form.addRow("Mode:", self.trig_mode)
        form.addRow("Channel:", self.trig_channel)
        form.addRow("Edge:", self.trig_edge)
        form.addRow("After trigger:", self.trig_post)
        form.addRow(self.trig_label)
        for w in (self.trig_mode, self.trig_channel, self.trig_edge):
            w.currentIndexChanged.connect(self.on_trigger_changed)
        self.trig_post.valueChanged.connect(self.on_trigger_changed)
        parent_layout.addWidget(box)

    def create_cursor_panel(self, parent_layout):
        box = QGroupBox("CURSORS")
        layout = QVBoxLayout(box)
        self.cursor_cb = QCheckBox("Show cursors A / B  (drag them; C)")
        self.cursor_cb.toggled.connect(self.on_cursors_toggled)
        layout.addWidget(self.cursor_cb)
        self.cursor_label = QLabel("")
        self.cursor_label.setStyleSheet("font-family: monospace; font-size: 11px;")
        layout.addWidget(self.cursor_label)
        parent_layout.addWidget(box)

    def create_actions(self):
        def act(text, slot, shortcut=None, checkable=False):
            a = QAction(text, self)
            if shortcut:
                a.setShortcut(shortcut)
            a.setCheckable(checkable)
            if checkable:
                a.toggled.connect(slot)
            else:
                a.triggered.connect(slot)
            return a

        self.open_action = act("&Open Stream...", self.open_file, QKeySequence.StandardKey.Open)
        self.demo_action = act("Open &Demo Stream", self.open_demo)
        self.record_action = act("&Record Raw Stream While Connected...", self.toggle_recording,
                                 checkable=True)
        self.csv_record_action = act("Record C&SV While Connected...", self.toggle_csv_recording,
                                     checkable=True)
        self.open_csv_action = act("Open CSV &Recording...", self.open_csv_file)
        self.save_vcd_action = act("Export &VCD...", lambda: self.export_data(0))
        self.save_csv_action = act("Export &CSV (Edges)...", lambda: self.export_data(1))
        self.save_csv_gaps_action = act("Export CSV (Gaps)...", lambda: self.export_data(2))
        self.exit_action = act("E&xit", self.close, QKeySequence.StandardKey.Quit)

        self.connect_action = act("&Connect...", self.show_connect_dialog, "Ctrl+Shift+C")
        self.disconnect_action = act("&Disconnect", self.disconnect_source)
        self.disconnect_action.setEnabled(False)

        self.run_action = act("&Run / Stop", lambda: self.run_btn.click(), "Space")
        self.history_action = act("&History Size...", self.set_history_size)

        self.measure_action = act("&Measurements...", self.show_measurements, "Ctrl+M")
        self.cursor_action = act("Show &Cursors", self.cursor_cb.setChecked, "C", checkable=True)
        self.cursor_cb.toggled.connect(self.cursor_action.setChecked)
        self.fit_action = act("&Fit All", self.fit_all, "F")
        self.about_action = act("&About", self.show_about)

    def create_menus(self):
        mb = self.menuBar()
        m = mb.addMenu("&File")
        for a in (self.open_action, self.open_csv_action, self.demo_action):
            m.addAction(a)
        m.addSeparator()
        m.addAction(self.record_action)
        m.addAction(self.csv_record_action)
        m.addSeparator()
        for a in (self.save_vcd_action, self.save_csv_action, self.save_csv_gaps_action):
            m.addAction(a)
        m.addSeparator()
        m.addAction(self.exit_action)

        m = mb.addMenu("&Connection")
        m.addAction(self.connect_action)
        m.addAction(self.disconnect_action)

        m = mb.addMenu("C&apture")
        m.addAction(self.run_action)
        m.addAction(self.history_action)

        m = mb.addMenu("&View")
        for a in (self.measure_action, self.cursor_action, self.fit_action):
            m.addAction(a)

        mb.addMenu("&Help").addAction(self.about_action)

    def create_toolbar(self):
        tb = QToolBar("Main Toolbar")
        tb.setMovable(False)
        self.addToolBar(tb)
        for a in (self.open_action, None, self.connect_action, self.disconnect_action, None,
                  self.run_action, None, self.fit_action, self.measure_action):
            tb.addSeparator() if a is None else tb.addAction(a)

    # -- run state ---------------------------------------------------------------
    def set_run_state(self, running: bool):
        self.run_btn.blockSignals(True)
        self.run_btn.setChecked(running)
        self.run_btn.setText("Stop" if running else "Run")
        self.run_btn.blockSignals(False)

    def toggle_capture(self, checked: bool):
        if checked:
            self.start_capture()
        else:
            self.stop_capture("Capture stopped")

    def start_capture(self):
        """Run: begin a fresh capture from the live source."""
        if self.source is None:
            self.set_run_state(False)
            self.status_bar.showMessage("Not connected - use Connection > Connect first")
            return
        self.source.flush()
        self.source.discard = False
        self._new_pipeline()
        self.capture_state = 'running'
        self.follow_cb.setChecked(True)
        self.set_run_state(True)
        self.on_trigger_changed()
        self.status_bar.showMessage("Capture running...")

    def stop_capture(self, message: str = "Capture stopped"):
        """Stop: keep what was captured; incoming bytes are read but dropped."""
        if self.capture_state != 'running':
            self.set_run_state(False)
            return
        self.capture_state = 'stopped'
        if self.source:
            self.source.discard = True
        self.set_run_state(False)
        self.refresh_waveform()
        self.status_bar.showMessage(message)

    # -- live data pump ------------------------------------------------------------
    def pump_source(self) -> bool:
        """Drain the reader queue into the parser. Returns True if data was added."""
        src = self.source
        if src is None:
            return False
        changed = False
        deadline = time.perf_counter() + PUMP_BUDGET_S
        while time.perf_counter() < deadline:
            try:
                item = src.queue.get_nowait()
            except queue.Empty:
                break
            kind = item[0]
            if kind == 'data':
                if self.capture_state == 'running' and not self._halted:
                    if self.recorder:
                        self.recorder.write(item[1])
                    if self.csv_recorder:
                        self._csv_write(item[1])
                    self.parser.feed(item[1])
                    changed = True
            elif kind == 'connected':
                self.parser.resync()           # next DATA frame is the new baseline
                if self.csv_recorder:
                    self.csv_recorder.resync()
                self.status_bar.showMessage(f"Connected to {src.description}")
            elif kind == 'closed':
                self.status_bar.showMessage(f"Link lost ({item[1]}) - reconnecting...")
            elif kind == 'status':
                self.status_bar.showMessage(item[1])
        return changed

    def update_view(self):
        try:
            changed = self.pump_source()
            self._tick += 1
            if changed:
                self.after_ingest()
            if self._tick % 8 == 0:            # ~4 Hz for the slower bits
                self.update_side_panels()
        except Exception:                      # never let a slot exception kill the app
            traceback.print_exc()
            self.status_bar.showMessage("Internal error - see console")

    def after_ingest(self):
        if self._halted and self.capture_state == 'running':
            self.stop_capture("Triggered - capture complete")
            self.show_trigger_view()
            return
        self.refresh_waveform()

    def refresh_waveform(self):
        wv = self.waveform_view
        if self.follow_cb.isChecked() and self.capture_state == 'running':
            start_ns, end_ns = self.timeline.get_time_range()
            if end_ns > start_ns:
                end_s, start_s = end_ns / 1e9, start_ns / 1e9
                w = self.live_window_s
                wv.set_time_range(start_s, start_s + w) if end_s - start_s < w \
                    else wv.set_time_range(end_s - w, end_s)
        wv.refresh()

    def show_trigger_view(self):
        t = self.trigger.trigger_time_s(self.timeline)
        if t is not None:
            w = self.live_window_s
            self.follow_cb.setChecked(False)
            self.waveform_view.set_time_range(t - w / 2, t + w / 2)

    def update_side_panels(self):
        st = self.parser.stats
        self.stats_panel.update_decoder_stats(st.crc_bad, st.seq_gaps, st.lost_total)
        now = time.monotonic()
        dt = now - self._rate_t
        src = self.source
        if dt >= 1.0:
            rx = src.bytes_rx if src else 0
            self.stats_panel.update_rates((rx - self._rate_bytes) / dt / 1024,
                                          (st.frames - self._rate_frames) / dt,
                                          self.timeline.get_edge_count())
            self._rate_t, self._rate_bytes, self._rate_frames = now, rx, st.frames
        if src is not None:
            state = src.state
            if (state == 'connected' and src.last_rx
                    and now - src.last_rx > STALL_S and not src.discard):
                state = 'nodata'
            self.stats_panel.set_connection(state)
        else:
            self.stats_panel.set_connection('idle')
        self._update_trigger_label()

    def _update_trigger_label(self):
        cfg = self.trigger_cfg
        if not cfg.enabled:
            self.trig_label.setText("Off - free running")
        elif self.trigger.triggered:
            t = self.trigger.trigger_time_s(self.timeline)
            self.trig_label.setText(f"Triggered at {fmt_time(t)}")
        elif self.capture_state == 'running':
            self.trig_label.setText(f"Armed - waiting for {cfg.edge} edge on "
                                    f"{self.channel_names[cfg.channel]}")
        else:
            self.trig_label.setText("Press Run to arm")

    # -- connection ------------------------------------------------------------------
    def show_connect_dialog(self):
        dlg = ConnectDialog(self.settings, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.connect_to_esp32(dlg.get_settings())

    def connect_to_esp32(self, s: dict):
        self.disconnect_source()
        try:
            if s['transport'].startswith('TCP'):
                if not s['host']:
                    raise ValueError("Enter the ESP32's IP address")
                src = TCPSource(s['host'], s['port'])
            else:
                if not s['serial_port']:
                    raise ValueError("Choose a serial port")
                import serial  # noqa: F401  (fail early with a clear message)
                src = SerialSource(s['serial_port'], s['baud'])
        except ImportError:
            QMessageBox.warning(self, "pyserial missing",
                                "Serial needs pyserial:\n\n    pip install pyserial")
            return
        except ValueError as e:
            QMessageBox.warning(self, "Connect", str(e))
            return

        for k, v in (("transport", s['transport']), ("host", s['host']), ("port", s['port']),
                     ("serial", s['serial_port']), ("baud", s['baud'])):
            self.settings.setValue(f"conn/{k}", v)

        self._new_pipeline()
        self.waveform_view.update_timeline(self.timeline, fit=False)
        self.source = src
        src.start()
        self.capture_state = 'running'
        self.follow_cb.setChecked(True)
        self.set_run_state(True)
        self.run_btn.setEnabled(True)
        self.connect_action.setEnabled(False)
        self.disconnect_action.setEnabled(True)
        self.on_trigger_changed()
        self.status_bar.showMessage(f"Connecting to {src.description}...")

    def disconnect_source(self):
        if self.source is not None:
            self.source.stop()
            self.source = None
        if self.record_action.isChecked():
            self.record_action.setChecked(False)
        if self.csv_record_action.isChecked():
            self.csv_record_action.setChecked(False)
        self.capture_state = 'idle'
        self.set_run_state(False)
        self.run_btn.setEnabled(False)
        self.connect_action.setEnabled(True)
        self.disconnect_action.setEnabled(False)
        self.stats_panel.set_connection('idle')
        self.status_bar.showMessage("Disconnected")

    def toggle_recording(self, checked: bool):
        if checked:
            if self.source is None:
                QMessageBox.information(self, "Record", "Connect to the ESP32 first.")
                self.record_action.setChecked(False)
                return
            path, _ = QFileDialog.getSaveFileName(self, "Record Raw Stream", "capture.bin",
                                                  "Binary Files (*.bin)")
            if not path:
                self.record_action.setChecked(False)
                return
            try:
                self.recorder = RawRecorder(path)
            except OSError as e:
                QMessageBox.critical(self, "Record", str(e))
                self.record_action.setChecked(False)
                return
            self.status_bar.showMessage(f"Recording raw stream to {path}")
        elif self.recorder:
            n = self.recorder.bytes_written
            self.recorder.close()
            self.recorder = None
            self.status_bar.showMessage(f"Recording stopped ({n:,} bytes written)")

    def toggle_csv_recording(self, checked: bool):
        """Append every edge and gap to a CSV file as it arrives (no history limit)."""
        if checked:
            if self.source is None:
                QMessageBox.information(self, "Record CSV", "Connect to the ESP32 first.")
                self.csv_record_action.setChecked(False)
                return
            path, _ = QFileDialog.getSaveFileName(self, "Record CSV", "capture.csv",
                                                  "CSV Files (*.csv)")
            if not path:
                self.csv_record_action.setChecked(False)
                return
            try:
                self.csv_recorder = CsvRecorder(path)
            except OSError as e:
                QMessageBox.critical(self, "Record CSV", str(e))
                self.csv_record_action.setChecked(False)
                return
            self.status_bar.showMessage(f"Recording CSV to {path} (about 0.5 MB per second at 10 kHz)")
        elif self.csv_recorder:
            rec, self.csv_recorder = self.csv_recorder, None
            try:
                rec.close()
            except OSError:
                pass
            self.status_bar.showMessage(f"CSV recording stopped ({rec.rows_written:,} rows written)")

    def _csv_write(self, data: bytes):
        try:
            self.csv_recorder.write(data)
        except OSError as e:                       # disk full, drive removed, ...
            rec, self.csv_recorder = self.csv_recorder, None
            try:
                rec.close()
            except OSError:
                pass
            self.csv_record_action.setChecked(False)
            QMessageBox.critical(self, "Record CSV", f"CSV recording stopped: {e}")

    # -- files ---------------------------------------------------------------------------
    def open_csv_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Open CSV Recording", "",
                                              "CSV Files (*.csv);;All Files (*)")
        if path:
            self.load_csv_file(path)

    def load_csv_file(self, path: str) -> bool:
        """Replay a CSV recording (File > Record CSV, or an edge export) as a fresh capture."""
        self.disconnect_source()
        self._new_pipeline()
        self.status_bar.showMessage(f"Loading {path}...")
        QApplication.processEvents()
        try:
            tl = import_csv(path)
        except (OSError, ValueError) as e:
            QMessageBox.critical(self, "Open CSV", str(e))
            self.status_bar.showMessage("Could not load the CSV file")
            return False
        self.builder.timeline = tl
        self.timeline = tl
        self.capture_state = 'idle'
        self.follow_cb.setChecked(False)
        self.waveform_view.update_timeline(tl, fit=True)
        lost = sum(g.end_sample - g.start_sample for g in tl.gaps)
        self.stats_panel.update_decoder_stats(0, len(tl.gaps), lost)
        self.stats_panel.update_rates(0, 0, tl.get_edge_count())
        self.status_bar.showMessage(
            f"Loaded {os.path.basename(path)}: {tl.get_edge_count():,} edges, "
            f"{tl.get_sample_count():,} samples, {len(tl.gaps)} gaps ({lost:,} samples unknown)")
        return True

    def open_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Open Stream File", "",
                                              "Binary Files (*.bin);;All Files (*)")
        if path:
            self.load_stream_file(path)

    def open_demo(self):
        if os.path.exists(DEMO_FILE):
            self.load_stream_file(DEMO_FILE)
        else:
            QMessageBox.information(self, "Demo", "stream.bin was not found next to main.py.")

    def load_stream_file(self, path: str, show_progress: bool = True) -> bool:
        """Decode a recorded raw stream into a fresh capture."""
        self.disconnect_source()
        self._new_pipeline()
        self.status_bar.showMessage(f"Loading {path}...")
        size = max(os.path.getsize(path), 1)
        dlg = None
        if show_progress:
            dlg = QProgressDialog("Decoding stream...", "Cancel", 0, size, self)
            dlg.setWindowModality(Qt.WindowModality.WindowModal)
            dlg.setMinimumDuration(400)
        done = 0
        try:
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    self.parser.feed(chunk)
                    done += len(chunk)
                    if dlg:
                        dlg.setValue(done)
                        if dlg.wasCanceled():
                            break
        except OSError as e:
            QMessageBox.critical(self, "Open", str(e))
            return False
        finally:
            if dlg:
                dlg.close()

        self.capture_state = 'idle'
        self.follow_cb.setChecked(False)
        self.waveform_view.update_timeline(self.timeline, fit=True)
        st = self.parser.stats
        self.stats_panel.update_decoder_stats(st.crc_bad, st.seq_gaps, st.lost_total)
        self.stats_panel.update_rates(0, 0, self.timeline.get_edge_count())
        self.status_bar.showMessage(
            f"Loaded {os.path.basename(path)}: {st.frames} frames, "
            f"{self.timeline.get_sample_count():,} samples, {st.lost_total:,} lost, "
            f"{st.crc_bad} CRC errors")
        return True

    def export_data(self, initial: int = 0):
        dlg = ExportDialog(initial, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            opts = dlg.get_options(self.channel_names)
        except ValueError:
            QMessageBox.warning(self, "Export", "Could not read the channel list or times.")
            return
        fmt = dlg.get_format()
        ext, flt = (".vcd", "VCD Files (*.vcd)") if fmt.startswith('VCD') \
            else (".csv", "CSV Files (*.csv)")
        path, _ = QFileDialog.getSaveFileName(self, "Export Data", f"capture{ext}", flt)
        if not path:
            return
        try:
            with open(path, 'w', newline='') as f:
                if fmt.startswith('VCD'):
                    export_vcd(self.timeline, f, opts)
                elif 'Edges' in fmt:
                    export_csv(self.timeline, f, opts)
                else:
                    export_csv_gaps(self.timeline, f, opts)
            self.status_bar.showMessage(f"Exported to {path}")
        except Exception as e:
            QMessageBox.critical(self, "Export Failed", str(e))

    # -- view handlers -----------------------------------------------------------------------
    def on_range_changed(self, x_min: float, x_max: float):
        self.time_range_label.setText(
            f"View: {fmt_time(x_min)} → {fmt_time(x_max)}  (width {fmt_time(x_max - x_min)})")
        if x_max > x_min:
            self.live_window_s = x_max - x_min
        self._sync_slider(x_min, x_max)

    def _sync_slider(self, x_min: float, x_max: float):
        start_ns, end_ns = self.timeline.get_time_range()
        total = (end_ns - start_ns) / 1e9
        width = x_max - x_min
        value = 0
        if total > width > 0:
            value = int(round((x_min - start_ns / 1e9) / (total - width) * 1000))
        self.pos_slider.blockSignals(True)
        self.pos_slider.setValue(max(0, min(1000, value)))
        self.pos_slider.blockSignals(False)

    def on_user_navigated(self):
        if self.follow_cb.isChecked():
            self.follow_cb.setChecked(False)

    def on_decimation_changed(self, decimated: bool):
        self.decim_label.setText("dense signal drawn decimated - zoom in for exact edges"
                                 if decimated else "")

    def on_time_div_changed(self, text: str):
        parts = text.split()
        if len(parts) < 2:
            return
        mult = {'ns': 1e-9, 'µs': 1e-6, 'ms': 1e-3, 's': 1.0}
        width = float(parts[0]) * mult.get(parts[1].replace('/div', ''), 1.0) * 10
        x0, x1 = self.waveform_view.get_visible_time_range()
        if self.follow_cb.isChecked() and self.capture_state == 'running':
            self.waveform_view.set_time_range(x1 - width, x1)
        else:
            c = (x0 + x1) / 2
            self.waveform_view.set_time_range(c - width / 2, c + width / 2)

    def on_pos_changed(self, value: int):
        start_ns, end_ns = self.timeline.get_time_range()
        if end_ns <= start_ns:
            return
        x0, x1 = self.waveform_view.get_visible_time_range()
        width = x1 - x0
        total = (end_ns - start_ns) / 1e9
        new_start = start_ns / 1e9 + (value / 1000.0) * max(0.0, total - width)
        self.follow_cb.setChecked(False)
        self.waveform_view.set_time_range(new_start, new_start + width)

    def on_channel_toggled(self, channel: int, visible: bool):
        self.waveform_view.set_channel_visible(channel, visible)

    def on_names_edited(self):
        self.channel_names = [(e.text().strip() or f"CH{i}") for i, e in enumerate(self.ch_name_edits)]
        self.waveform_view.set_channel_names(self.channel_names)
        self.settings.setValue("channel_names", self.channel_names)
        current = self.trig_channel.currentIndex()
        self.trig_channel.blockSignals(True)
        self.trig_channel.clear()
        self.trig_channel.addItems(self.channel_names)
        self.trig_channel.setCurrentIndex(current)
        self.trig_channel.blockSignals(False)
        self.update_cursor_readout()

    def on_trigger_changed(self, *_):
        cfg = self.trigger_cfg
        cfg.enabled = self.trig_mode.currentIndex() == 1
        cfg.channel = max(0, self.trig_channel.currentIndex())
        cfg.edge = EDGE_MODES[max(0, self.trig_edge.currentIndex())]
        cfg.post_trigger_s = self.trig_post.value() / 1000.0
        if self.capture_state == 'running' and self.source is not None:
            # Like a scope: changing the trigger re-arms with a fresh capture.
            self.source.flush()
            self._new_pipeline()
        self._update_trigger_label()

    def on_cursors_toggled(self, on: bool):
        self.waveform_view.show_cursors(on)
        self.update_cursor_readout()

    def update_cursor_readout(self, *_):
        if not self.cursor_cb.isChecked():
            self.cursor_label.setText("")
            return
        a, b = self.waveform_view.cursor_times()
        lo, hi = sorted((a, b))
        lines = [f"A      {fmt_time(a)}", f"B      {fmt_time(b)}",
                 f"Δt     {fmt_time(hi - lo)}", f"1/Δt   {fmt_freq(1 / (hi - lo) if hi > lo else None)}"]
        for ch in range(8):
            if not self.waveform_view.channel_visible[ch]:
                continue
            m = measure_cursor_delta(self.timeline, ch, a, b)
            la = self.timeline.level_at_time(ch, a * 1e9)
            lb = self.timeline.level_at_time(ch, b * 1e9)
            lines.append(f"{self.channel_names[ch][:8]:<8} A={la} B={lb}  "
                         f"{m.edges_between}e ({m.rising_between}↑{m.falling_between}↓)")
        self.cursor_label.setText("\n".join(lines))

    def fit_all(self):
        self.follow_cb.setChecked(False)
        self.waveform_view.fit_all()

    def set_history_size(self):
        k, ok = QInputDialog.getInt(
            self, "History Size",
            "Edges kept per channel (thousands). Older edges are dropped while capturing.\n"
            "About 9 bytes per edge per channel.",
            max(1, self.max_edges // 1000), 10, 50_000, 100)
        if ok:
            self.max_edges = k * 1000
            self.timeline.max_edges = self.max_edges
            self.settings.setValue("max_edges", self.max_edges)

    def show_measurements(self):
        x0, x1 = self.waveform_view.get_visible_time_range()
        ms = measure_all_channels(self.timeline, x0, x1)
        MeasurementsDialog(ms, self.channel_names,
                           f"{fmt_time(x0)} → {fmt_time(x1)}", self).exec()

    def show_about(self):
        QMessageBox.about(self, "About ESP32 Logic Analyzer",
                          "ESP32 Logic Analyzer\n\n8 channels, 5 MHz, WiFi or UART.\n"
                          "Built with Python, PyQt6 and PyQtGraph.\n\n"
                          "Live capture, gaps shown as unknown, software trigger,\n"
                          "cursors, measurements, VCD/CSV export, raw recording.")

    def closeEvent(self, event):
        self.settings.setValue("geometry", self.saveGeometry())
        if self.source is not None:
            self.source.stop()
        if self.recorder:
            self.recorder.close()
        if self.csv_recorder:
            self.csv_recorder.close()
        event.accept()


def main():
    def excepthook(exc_type, exc, tb):      # PyQt6 aborts on unhandled slot exceptions
        traceback.print_exception(exc_type, exc, tb)
    sys.excepthook = excepthook

    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv)
    app.setApplicationName("ESP32 Logic Analyzer")
    app.setOrganizationName("LogicAnalyzer")

    app.setStyle('Fusion')
    palette = app.palette()
    R = palette.ColorRole
    for role, color in ((R.Window, BACKGROUND_COLOR), (R.WindowText, TEXT_COLOR),
                        (R.Base, '#2d2d2d'), (R.AlternateBase, '#3d3d3d'),
                        (R.ToolTipBase, '#2d2d2d'), (R.ToolTipText, TEXT_COLOR),
                        (R.Text, TEXT_COLOR), (R.Button, '#3d3d3d'),
                        (R.ButtonText, TEXT_COLOR), (R.BrightText, '#ff0000'),
                        (R.Link, '#4a90d9'), (R.Highlight, '#4a90d9'),
                        (R.HighlightedText, '#000000')):
        palette.setColor(role, QColor(color))
    app.setPalette(palette)

    window = MainWindow()
    window.show()
    if len(sys.argv) > 1 and os.path.isfile(sys.argv[1]):
        window.load_stream_file(sys.argv[1])
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
