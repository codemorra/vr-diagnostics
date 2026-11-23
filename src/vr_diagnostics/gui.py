"""Optional Qt desktop interface for capture, analysis and settings."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
from pathlib import Path
import signal
import subprocess
import sys
import time
from uuid import uuid4

from PySide6.QtCore import QTimer, Qt, Signal
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFileDialog, QFormLayout, QGridLayout, QHBoxLayout,
    QLabel, QLineEdit, QMainWindow, QPlainTextEdit, QPushButton,
    QScrollArea, QSplitter, QTabWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)
import pyqtgraph as pg

from .analysis import FRAME_KEYS, METRICS, PHASE_NAMES, analyze, timeline
from .config import Settings, convert_setting, load_settings, save_settings
from .presentation import render_compare, render_report
from .sources.gpu import gpus
from .sources.network import adapters


EVENT_COLORS = {
    "frame_anomaly": "#c05a21", "frame_gap": "#c05a21", "steamvr_event": "#8e55a0",
    "kernel_event": "#b13d56", "marker": "#237096", "network_event": "#158063",
    "memory_event": "#857016", "source_error": "#64748b",
}


def _button(label, action, layout):
    button = QPushButton(label)
    button.clicked.connect(action)
    layout.addWidget(button)
    return button


def _text_view():
    editor = QPlainTextEdit()
    editor.setReadOnly(True)
    editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
    editor.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
    return editor


def _open_session(parent, directory: Path) -> Path | None:
    filename, _ = QFileDialog.getOpenFileName(
        parent, "Open session", str(directory), "JSONL sessions (*.jsonl);;All files (*)"
    )
    return Path(filename) if filename else None


def _value(value, unit="", divisor=1):
    return f"{value / divisor:.2f}{unit}" if value is not None else "—"


class CaptureTab(QWidget):
    completed = Signal(object)

    def __init__(self, config: Path):
        super().__init__()
        self.config = config
        self.child = None
        self.session_id = None
        self.directory = None
        self.path = None
        self.offset = 0
        self.latest = {}
        self.failed = set()
        self.started = None
        self.finishing = False
        outer = QVBoxLayout(self)
        controls = QHBoxLayout()
        self.start_button = _button("Start recording", self.start, controls)
        self.stop_button = _button("Stop recording", self.stop, controls)
        self.mark_button = _button("Mark event", self.mark, controls)
        self.open_button = _button("Analyze recording", self.open_recording, controls)
        controls.addStretch()
        outer.addLayout(controls)
        self.info = QLabel("Ready to record")
        self.info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.info.setWordWrap(True)
        outer.addWidget(self.info)
        form = QFormLayout()
        labels = ("Elapsed time", "SteamVR", "Headset", "VR phase", "Compositor", "Peak GPU render time",
                  "Compositor FPS", "Adapter", "Adapter TX / RX", "WLAN", "GPU", "Combined video engines",
                  "Encode / decode", "RAM", "VRAM", "SteamVR logs", "Kernel logs")
        self.indicators = {name: QLabel("—") for name in labels}
        for name, widget in self.indicators.items():
            form.addRow(name, widget)
        outer.addLayout(form)
        outer.addStretch()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(300)
        self._controls()

    def start(self):
        try:
            settings = load_settings(self.config)
            settings.sessions.mkdir(parents=True, exist_ok=True)
            identifier = uuid4().hex
            self.child = subprocess.Popen(
                [sys.executable, "-m", "vr_diagnostics", "--config", str(self.config),
                 "record", "--output-directory", str(settings.sessions), "--session-id", identifier],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except (OSError, ValueError) as error:
            self.info.setText(str(error))
            return
        self.session_id, self.directory = identifier, settings.sessions
        self.path, self.offset = None, 0
        self.latest.clear()
        self.failed.clear()
        self.started = time.monotonic()
        self.finishing = False
        self.info.setText(f"Starting recorder (PID {self.child.pid})…")
        self._controls()

    def stop(self):
        if self.child is not None:
            self.child.send_signal(signal.SIGINT)
            self.finishing = True
            self.info.setText("Finishing recording…")
            self._controls()

    def mark(self):
        if self.child is not None and self.path is not None:
            self.child.send_signal(signal.SIGUSR1)

    def open_recording(self):
        if self.path is not None:
            self.completed.emit(self.path)

    def _controls(self):
        active = self.child is not None
        self.start_button.setEnabled(not active)
        self.stop_button.setEnabled(active and self.path is not None and not self.finishing)
        self.mark_button.setEnabled(active and self.path is not None and not self.finishing)
        self.open_button.setEnabled(not active and self.path is not None)

    def _read(self):
        with self.path.open("rb") as stream:
            stream.seek(self.offset)
            chunk = stream.read(512 * 1024)
        boundary = chunk.rfind(b"\n") + 1
        for line in chunk[:boundary].splitlines():
            record = json.loads(line)
            data, event = record["data"], record["event"]
            self.latest[event] = data
            if event == "source_error":
                self.failed.add(data["source"])
            elif event == "source_recovered":
                self.failed.discard(data["source"])
        self.offset += boundary

    def poll(self):
        if self.child is None:
            return
        exit_code = self.child.poll()
        try:
            if self.path is None:
                self.path = next(self.directory.glob(f"*-{self.session_id}.jsonl"), None)
                if self.path is not None and not self.finishing:
                    self.info.setText(f"Recording (PID {self.child.pid}) · {self.path.name}")
            if self.path is not None:
                self._read()
        except (OSError, ValueError, KeyError) as error:
            self.info.setText(f"Live data unavailable: {error}")
        self._display()
        if exit_code is not None:
            if self.path is not None and exit_code == 0:
                self.info.setText(f"Saved {self.path.name}")
            else:
                self.info.setText(f"Recorder exited with code {exit_code}."
                                  + (" The partial session can be opened." if self.path else ""))
            self.child = None
        self._controls()

    def _display(self):
        steam = self.latest.get("steamvr", {}) if "steamvr" not in self.failed else {}
        frame_state = self.latest.get("frame_status", {}) if "steamvr" not in self.failed else {}
        frames = self.latest.get("frames", {}) if frame_state.get("available") else {}
        flux = self.latest.get("network", {}) if "network" not in self.failed else {}
        gpu = self.latest.get("gpu", {}) if "gpu" not in self.failed else {}
        memory = self.latest.get("memory", {}) if "memory" not in self.failed else {}
        wireless = self.latest.get("wireless", {}) if flux.get("connected") else {}
        duration = frames.get("duration_seconds")
        last_gpu = frames.get("metrics", {}).get("gpu_ms", {})
        values = {
            "Elapsed time": f"{time.monotonic() - self.started:.1f} s",
            "SteamVR": steam.get("version") or ("Connected" if steam.get("available") else "Waiting"),
            "Headset": steam.get("runtime_reported_headset_model") or (
                "Connected" if steam.get("headset_connected") else "Unavailable"),
            "Compositor": frame_state.get("state", "unavailable").replace("_", " ").capitalize(),
            "VR phase": PHASE_NAMES.get(self.latest.get("vr_phase", {}).get("phase"), "Activity unknown"),
            "Peak GPU render time": _value(last_gpu.get("max"), " ms"),
            "Compositor FPS": _value(frames["consecutive_frames"] / duration if duration else None),
            "Adapter": " · ".join((flux.get("adapter_type", "Unavailable").capitalize(),
                                  {True: "up", False: "down", None: "unknown"}[flux.get("connected")])),
            "Adapter TX / RX": f"{_value(flux.get('tx_mbps'), ' Mbps')} / {_value(flux.get('rx_mbps'), ' Mbps')}",
            "WLAN": f"{_value(wireless.get('frequency_mhz'), ' MHz')} · {_value(wireless.get('signal_dbm'), ' dBm')}",
            "GPU": _value(gpu.get("gpu_percent"), "%"),
            "Combined video engines": _value(gpu.get("video_percent"), "%"),
            "Encode / decode": f"{_value(gpu.get('encode_percent'), '%')} / {_value(gpu.get('decode_percent'), '%')}",
            "RAM": _value(memory.get("ram_used_bytes"), " GiB", 2**30),
            "VRAM": _value(gpu.get("vram_used_bytes"), " GiB", 2**30),
        }
        for name, key in (("SteamVR logs", "steamvr_logs"), ("Kernel logs", "kernel_logs")):
            values[name] = "Available" if key not in self.failed and self.latest.get(key, {}).get("available") else "Unavailable"
        for name, value in values.items():
            self.indicators[name].setText(value)


def _plot_input(path):
    report = analyze(path)
    return report, *timeline(path, report)


class AnalysisTab(QWidget):
    def __init__(self, config: Path, executor: ThreadPoolExecutor):
        super().__init__()
        self.config, self.executor = config, executor
        self.pending = None
        self.series = {}
        self.events_data = []
        self.duration = 0
        self.syncing = False
        self.focus_items = []
        self.plots = []
        outer = QVBoxLayout(self)
        controls = QHBoxLayout()
        _button("Open session…", self.choose, controls)
        self.name = QLabel("Choose a session to analyze")
        self.name.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        controls.addWidget(self.name, 1)
        _button("Reset zoom", self.reset_zoom, controls)
        outer.addLayout(controls)
        selectors = QHBoxLayout()
        self.metric_boxes = [QComboBox() for _ in range(3)]
        for box in self.metric_boxes:
            box.setMinimumContentsLength(18)
            box.currentIndexChanged.connect(self.draw)
            selectors.addWidget(box)
        outer.addLayout(selectors)
        self.graphics = pg.GraphicsLayoutWidget()
        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(self.graphics)
        details = QTabWidget()
        self.events = QTreeWidget()
        self.events.setHeaderLabels(["Time (s)", "Event", "Source"])
        self.events.setRootIsDecorated(False)
        self.events.currentItemChanged.connect(self.focus)
        details.addTab(self.events, "Events")
        self.summary = _text_view()
        details.addTab(self.summary, "Statistics")
        split.addWidget(details)
        split.setSizes([480, 230])
        outer.addWidget(split, 1)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(150)

    def choose(self):
        try:
            directory = load_settings(self.config).sessions
        except (OSError, ValueError):
            directory = Path.home()
        path = _open_session(self, directory)
        if path is not None:
            self.open(path)

    def open(self, path: Path):
        if self.pending is not None:
            self.pending.cancel()
        self.name.setText(f"Loading {path.name}…")
        self.pending = self.executor.submit(_plot_input, path)

    def poll(self):
        if self.pending is None or not self.pending.done():
            return
        try:
            report, self.series, self.events_data = self.pending.result()
        except (OSError, ValueError, KeyError, TypeError) as error:
            self.name.setText(f"Unable to read session: {error}")
            self.pending = None
            return
        self.pending = None
        self.duration = report.duration
        self.name.setText(report.path.name + ("" if report.finished else " · incomplete"))
        self.summary.setPlainText(render_report(report))
        self.events.clear()
        for start, end, label, event in self.events_data:
            stamp = f"{start:.3f}" if start == end else f"{start:.3f}–{end:.3f}"
            if label.endswith("(estimated time)"):
                stamp = f"~{start:.1f}"
            item = QTreeWidgetItem([stamp, label, event.replace("_", " ")])
            item.setData(0, Qt.ItemDataRole.UserRole, (start, end))
            self.events.addTopLevelItem(item)
        self.events.resizeColumnToContents(0)
        preferred = [FRAME_KEYS["gpu_ms"], "Adapter TX (Mbps)", METRICS["gpu"]["video_percent"][0],
                     "GPU utilization (%)", "RAM used (GiB)", "VRAM used (GiB)"]
        choices = sorted(self.series)
        initial = [name for name in preferred if name in self.series]
        for name in choices:
            if name not in initial:
                initial.append(name)
        for index, box in enumerate(self.metric_boxes):
            box.blockSignals(True)
            box.clear()
            box.addItem("No metric", None)
            for label in choices:
                box.addItem(label, label)
            box.setCurrentIndex(1 + choices.index(initial[index]) if len(initial) > index else 0)
            box.blockSignals(False)
        self.draw()

    def draw(self):
        self.graphics.clear()
        self.plots, self.focus_items = [], []
        events_track = self.graphics.addPlot(row=0, col=0)
        events_track.setMaximumHeight(110)
        events_track.showGrid(x=True, alpha=0.2)
        events_track.getAxis("left").setWidth(160)
        categories = (
            ("Frame", {"frame_anomaly", "frame_gap"}),
            ("SteamVR / driver", {"steamvr_event", "kernel_event", "source_error"}),
            ("Network / memory", {"network_event", "memory_event"}),
            ("Marker", {"marker"}),
        )
        events_track.getAxis("left").setTicks([[(i, name) for i, (name, _) in enumerate(categories)]])
        events_track.setYRange(-0.5, len(categories) - 0.5, padding=0)
        events_track.setMouseEnabled(y=False)
        for event, color in EVENT_COLORS.items():
            y = next(index for index, (_, kinds) in enumerate(categories) if event in kinds)
            windows = [(begin, end) for begin, end, _, kind in self.events_data if kind == event]
            if not windows:
                continue
            xs = [value for window in windows for value in window]
            events_track.plot(xs, [y] * len(xs), pen=pg.mkPen(color, width=3), connect="pairs")
            events_track.plot([end for _, end in windows], [y] * len(windows), pen=None,
                              symbol="o", symbolPen=None, symbolBrush=color, symbolSize=5)
        self.plots.append(events_track)
        labels = [box.currentData() for box in self.metric_boxes]
        for index, (label, color) in enumerate(zip(labels, ("#237096", "#158063", "#8e55a0")), 1):
            plot = self.graphics.addPlot(row=index, col=0)
            plot.getAxis("left").setWidth(160)
            plot.setLabel("left", label or "No metric")
            plot.showGrid(x=True, y=True, alpha=0.2)
            if self.series.get(label):
                x, y = zip(*self.series[label])
                plot.plot(x, y, pen=pg.mkPen(color, width=1.5), symbol="o" if len(x) < 50 else None,
                          symbolSize=4, symbolPen=None, symbolBrush=color, connect="finite")
            self.plots.append(plot)
        self.plots[-1].setLabel("bottom", "Elapsed time (s)")
        for plot in self.plots:
            plot.getViewBox().sigXRangeChanged.connect(self.sync_range)
        for plot in self.plots[:-1]:
            plot.hideAxis("bottom")
        self.reset_zoom()
        self.focus(self.events.currentItem(), None)

    def sync_range(self, source, interval):
        if self.syncing:
            return
        self.syncing = True
        try:
            for plot in self.plots:
                if plot.getViewBox() is not source:
                    plot.setXRange(*interval, padding=0)
        finally:
            self.syncing = False

    def reset_zoom(self):
        if self.plots:
            points = [points for label in (box.currentData() for box in self.metric_boxes)
                      if (points := self.series.get(label))]
            intervals = [(values[0][0], values[-1][0]) for values in points]
            intervals.extend((start, end) for start, end, _, _ in self.events_data)
            start = min((a for a, _ in intervals), default=0)
            end = max((b for _, b in intervals), default=max(self.duration, 1))
            self.sync_range(None, (max(0, start - 0.05), max(end + 0.05, start + 0.2)))
            for plot in self.plots[1:]:
                plot.enableAutoRange(axis="y")

    def focus(self, current, _previous):
        for plot, region in self.focus_items:
            plot.removeItem(region)
        self.focus_items.clear()
        if current is None or not self.plots:
            return
        start, end = current.data(0, Qt.ItemDataRole.UserRole)
        margin = max(3, (end - start) / 3)
        for plot in self.plots:
            region = pg.LinearRegionItem(
                [start, max(end, start + 0.005)], movable=False, brush=(192, 90, 33, 48),
            )
            plot.addItem(region, ignoreBounds=True)
            self.focus_items.append((plot, region))
        self.sync_range(None, (max(0, start - margin), end + margin))


class CompareTab(QWidget):
    def __init__(self, config: Path, executor: ThreadPoolExecutor):
        super().__init__()
        self.config, self.executor = config, executor
        self.paths = [None, None]
        self.pending = None
        outer = QVBoxLayout(self)
        controls = QGridLayout()
        self.labels = [QLabel("No session selected"), QLabel("No session selected")]
        for index, label in enumerate(self.labels):
            button = QPushButton(f"Open session {'AB'[index]}…")
            button.clicked.connect(lambda _, side=index: self.choose(side))
            controls.addWidget(button, index, 0)
            controls.addWidget(label, index, 1)
        controls.setColumnStretch(1, 1)
        outer.addLayout(controls)
        self.output = _text_view()
        outer.addWidget(self.output)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(150)

    def choose(self, index):
        try:
            directory = load_settings(self.config).sessions
        except (OSError, ValueError):
            directory = Path.home()
        path = _open_session(self, directory)
        if path is not None:
            self.paths[index] = path
            self.labels[index].setText(path.name)
            if all(self.paths):
                if self.pending is not None:
                    self.pending.cancel()
                self.output.setPlainText("Comparing sessions…")
                first, second = self.paths
                self.pending = self.executor.submit(lambda: render_compare(analyze(first), analyze(second)))

    def poll(self):
        if self.pending is not None and self.pending.done():
            try:
                self.output.setPlainText(self.pending.result())
            except (OSError, ValueError, KeyError, TypeError) as error:
                self.output.setPlainText(f"Unable to compare sessions: {error}")
            self.pending = None


class SettingsTab(QWidget):
    def __init__(self, config: Path):
        super().__init__()
        self.config = config
        layout = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        panel = QWidget()
        self.form = QFormLayout(panel)
        self.fields = {}
        item_labels = {
            "session_dir": "Session directory", "steamvr_dir": "SteamVR directory",
            "network_adapter": "Network adapter", "network_usb_id": "Adapter USB ID (vendor:product)",
            "gpu": "GPU", "frame_interval": "OpenVR poll interval (s)",
            "network_interval": "Adapter counter interval (s)",
            "wireless_interval": "WLAN details interval (s)", "gpu_interval": "GPU interval (s)",
            "memory_interval": "Process and memory interval (s)", "log_interval": "Log poll interval (s)",
            "sync_interval": "Disk synchronization interval (s)", "memory_growth_mib": "Memory growth minimum (MiB)",
            "memory_growth_percent": "Memory growth minimum (%)", "memory_growth_seconds": "Memory growth duration (s)",
        }
        for name, label in item_labels.items():
            field = QComboBox() if name in ("network_adapter", "gpu") else QLineEdit()
            self.fields[name] = field
            if name in ("session_dir", "steamvr_dir"):
                row = QWidget()
                contents = QHBoxLayout(row)
                contents.setContentsMargins(0, 0, 0, 0)
                contents.addWidget(field, 1)
                _button("Browse…", lambda checked=False, name=name: self.browse(name), contents)
            else:
                row = field
            self.form.addRow(label, row)
        scroll.setWidget(panel)
        layout.addWidget(scroll)
        buttons = QHBoxLayout()
        _button("Save settings", self.save, buttons)
        _button("Reload settings and devices", self.reload, buttons)
        buttons.addStretch()
        layout.addLayout(buttons)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.reload()

    def browse(self, name):
        field = self.fields[name]
        value = QFileDialog.getExistingDirectory(self, "Choose directory", field.text() or str(Path.home()))
        if value:
            field.setText(value)

    def _options(self, name, selected, options):
        box = self.fields[name]
        box.clear()
        box.addItem("Automatic", "")
        for value, label in options:
            box.addItem(label, value)
        index = box.findData(selected)
        if index == -1:
            box.addItem(f"{selected} (unavailable)", selected)
            index = box.count() - 1
        box.setCurrentIndex(index)

    def reload(self):
        try:
            values = asdict(load_settings(self.config))
            message = "Changes apply to new recordings."
        except (OSError, ValueError) as error:
            values = asdict(Settings())
            message = f"Using defaults in the editor: {error}"
        self._options("network_adapter", values["network_adapter"], (
            (adapter.path.name, f"{adapter.path.name} · {adapter.kind}") for adapter in adapters()
        ))
        self._options("gpu", values["gpu"], (
            (gpu.device.name, f"{gpu.card} · {gpu.vendor or 'unknown'} · {gpu.device.name}") for gpu in gpus()
        ))
        for name, value in values.items():
            if isinstance(self.fields[name], QLineEdit):
                self.fields[name].setText(str(value))
        self.status.setText(message)

    def save(self):
        try:
            values = {
                name: convert_setting(name, widget.text()) if isinstance(widget, QLineEdit) else widget.currentData()
                for name, widget in self.fields.items()
            }
            save_settings(self.config, Settings.from_values(values))
            self.status.setText("Saved. Changes apply to new recordings.")
        except (OSError, ValueError) as error:
            self.status.setText(str(error))


class Window(QMainWindow):
    def __init__(self, config: Path):
        super().__init__()
        self.setWindowTitle("VR Diagnostics")
        self.resize(1060, 790)
        self.executor = ThreadPoolExecutor(max_workers=2)
        self.tabs = QTabWidget()
        self.capture = CaptureTab(config)
        self.analysis = AnalysisTab(config, self.executor)
        self.tabs.addTab(self.capture, "Recording")
        self.tabs.addTab(self.analysis, "Analysis")
        self.tabs.addTab(CompareTab(config, self.executor), "Compare")
        self.tabs.addTab(SettingsTab(config), "Settings")
        self.setCentralWidget(self.tabs)
        self.capture.completed.connect(self.open_recording)

    def open_recording(self, path):
        self.tabs.setCurrentWidget(self.analysis)
        self.analysis.open(path)

    def closeEvent(self, event):
        # The recorder owns its own process session and has no GUI-controlled pipes.
        self.executor.shutdown(wait=False, cancel_futures=True)
        super().closeEvent(event)


def run_gui(config: Path) -> int:
    app = QApplication([])
    app.setApplicationName("VR Diagnostics")
    text = app.palette().text().color()
    base = app.palette().base().color()
    pg.setConfigOptions(background=base, foreground=text, antialias=True)
    window = Window(config)
    window.show()
    return app.exec()
