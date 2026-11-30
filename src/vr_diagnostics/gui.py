"""Optional Qt desktop interface for capture, analysis and settings."""

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
import math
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
    QGroupBox, QLabel, QLineEdit, QMainWindow, QPlainTextEdit, QPushButton,
    QScrollArea, QSplitter, QTabWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)
import pyqtgraph as pg

from .analysis import FRAME_KEYS, METRICS, PHASE_NAMES, analyze, timeline
from .config import Settings, convert_setting, load_settings, save_settings
from .diagnostics import AUDIO_DROP, REPORT_SCOPES, attribution_value, is_discrete_metric, report_scope
from .event_display import classify_event, event_time, event_tooltip
from .event_track import EventTrack, LEGEND
from .presentation import render_compare, render_report
from .sources.gpu import gpus
from .sources.network import adapters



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


def _measured(value):
    return type(value) in (int, float) and math.isfinite(value)


def _value(value, unit="", divisor=1, digits=2, missing="—"):
    return f"{value / divisor:.{digits}f}{unit}" if _measured(value) else missing


def _pair(first, second, unit, *, digits=1):
    if not (_measured(first) or _measured(second)):
        return "—"
    return f"{_value(first, digits=digits)} / {_value(second, digits=digits)}{unit}"


RECORDING_GROUPS = (
    ("SteamVR / Streaming", ("SteamVR version", "Headset", "VR phase", "Bitrate mode",
                            "Configured bitrate", "Dynamic target", "Encoded video size", "Refresh rate",
                            "SteamVR diagnostics", "Last AudioClientDrop")),
    ("Rendering", ("Compositor FPS", "Current GPU frame time", "Frame budget", "Peak GPU frame time",
                   "Frame repeats", "Frame anomalies", "Counter scope")),
    ("Network", ("Adapter", "Adapter TX / RX", "WLAN signal", "WLAN TX / RX PHY")),
    ("Hardware", ("GPU", "GPU utilization", "Video engine (combined)", "Encode / decode", "RAM used", "VRAM used")),
)
RECORDING_TOOLTIPS = {
    "Configured bitrate": "Manual Steam Link target from SteamVR settings.",
    "Dynamic target": "Runtime target in automatic mode, when supplied by the streaming source.",
    "Encoded video size": "Steam Link exposes a configured width in manual size mode.",
    "Frame budget": "1000 ms divided by the refresh rate reported by SteamVR.",
    "SteamVR diagnostics": "Availability of SteamVR logs and whether this recording has received a report.",
    "Last AudioClientDrop": "The last report that included this counter, with the scope supplied by SteamVR.",
    "Current GPU frame time": "Latest GPU render time in the most recent compositor sample.",
    "Peak GPU frame time": "Highest measured GPU render time across the entire recording.",
    "Frame repeats": "Additional scanouts of the previous image, summed for the indicated phase.",
    "Frame anomalies": "Frames with timing or presentation flags in this phase, counted once per sampled frame.",
    "Counter scope": "Counts accumulate separately for each VR phase across this recording.",
    "Adapter TX / RX": "Total traffic on the monitored adapter.",
    "Video engine (combined)": "Shared video engine activity reported by the GPU driver.",
    "Encode / decode": "Separate encoder and decoder utilization when reported by the GPU driver.",
}


class CaptureTab(QWidget):
    completed = Signal(object)

    def __init__(self, config: Path):
        super().__init__()
        self.config = config
        self.settings = Settings()
        self.child = None
        self.session_id = None
        self.directory = None
        self.path = None
        self.offset = 0
        self.latest = {}
        self.sample_times = {}
        self.failed_sources = set()
        self.frame_counts = defaultdict(Counter)
        self.peak_gpu = None
        self.started = None
        self.finished_elapsed = None
        self.finishing = False
        outer = QVBoxLayout(self)
        controls = QHBoxLayout()
        self.start_button = _button("Start recording", self.start, controls)
        self.stop_button = _button("Stop recording", self.stop, controls)
        self.mark_button = _button("Mark event", self.mark, controls)
        self.open_button = _button("Analyze recording", self.open_recording, controls)
        controls.addStretch()
        outer.addLayout(controls)

        status_row = QHBoxLayout()
        self.status = QLabel()
        status_font = self.status.font()
        status_font.setBold(True)
        self.status.setFont(status_font)
        status_row.addWidget(self.status)
        status_row.addStretch()
        self.elapsed = QLabel()
        status_row.addWidget(self.elapsed)
        outer.addLayout(status_row)
        self.session_label = QLabel()
        self.info = QLabel()
        self.info.setMinimumHeight(self.info.fontMetrics().height())
        for label in (self.session_label, self.info):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            label.setWordWrap(True)
            outer.addWidget(label)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        dashboard = QWidget()
        grid = QGridLayout(dashboard)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(8)
        self.indicators = {}
        for index, (title, fields) in enumerate(RECORDING_GROUPS):
            group = QGroupBox(title)
            form = QFormLayout(group)
            form.setHorizontalSpacing(12)
            form.setVerticalSpacing(4)
            for name in fields:
                value = QLabel()
                value.setTextFormat(Qt.TextFormat.PlainText)
                value.setWordWrap(True)
                font = value.font()
                font.setBold(True)
                value.setFont(font)
                if name in RECORDING_TOOLTIPS:
                    value.setToolTip(RECORDING_TOOLTIPS[name])
                form.addRow(name, value)
                self.indicators[name] = value
            grid.addWidget(group, index // 2, index % 2)
        for column in range(2):
            grid.setColumnStretch(column, 1)
        grid.setRowStretch(2, 1)
        scroll.setWidget(dashboard)
        outer.addWidget(scroll)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(300)
        self._display()
        self._controls()

    def start(self):
        try:
            settings = load_settings(self.config)
            settings.sessions.mkdir(parents=True, exist_ok=True)
            identifier = uuid4().hex
            started = time.monotonic()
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
        self.settings = settings
        self.latest.clear()
        self.sample_times.clear()
        self.failed_sources.clear()
        self.frame_counts.clear()
        self.peak_gpu = None
        self.started = started
        self.finished_elapsed = None
        self.finishing = False
        self.info.setText("Starting recorder…")
        self._display()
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

    def _read(self) -> bool:
        with self.path.open("rb") as stream:
            stream.seek(self.offset)
            chunk = stream.read(512 * 1024)
        boundary = chunk.rfind(b"\n") + 1
        for line in chunk[:boundary].splitlines(keepends=True):
            self.offset += len(line)
            self._ingest(json.loads(line))
        return bool(boundary and len(chunk) == 512 * 1024)

    def _ingest(self, record):
        event, data, at = record["event"], record["data"], record["elapsed_seconds"]
        if event == "frames":
            phase = data.get("phase", "unknown")
            totals = self.frame_counts[phase]
            totals["repeats"] += data.get("previous_frame_scanouts", 0)
            totals["anomalies"] += data.get("flagged_frames", 0)
            peak = data.get("metrics", {}).get("gpu_ms", {}).get("max")
            if _measured(peak) and (self.peak_gpu is None or peak > self.peak_gpu):
                self.peak_gpu = peak
            if phase != self.latest.get("vr_phase", {}).get("phase", "unknown"):
                return
        elif event == "steamvr_event" and data.get("kind") == "problem_attribution":
            self.latest["problem_attribution"] = data
            if (value := attribution_value(data, AUDIO_DROP)) is not None:
                self.latest["audio_drop_report"] = {"value": value, "scope": report_scope(data)}
        elif event == "source_error":
            source = data["source"]
            self.failed_sources.add(source)
            # SteamVR metadata and phase are emitted on change. Hide them until recovery.
            self.latest.pop("frames" if source == "steamvr" else source, None)
            if source == "network":
                self.latest.pop("wireless", None)
        elif event == "source_recovered":
            self.failed_sources.discard(data["source"])
        elif event == "vr_phase" or (event == "frame_status" and not data.get("available")):
            self.latest.pop("frames", None)
        elif event == "steamvr" and (not data.get("available") or not data.get("headset_connected")):
            self.latest.pop("frames", None)
        elif ((event == "network" and (not data.get("connected") or data.get("adapter_type") != "wireless"))
              or (event == "network_event" and data.get("kind") in ("adapter_changed", "link_transition", "adapter_unavailable"))):
            self.latest.pop("wireless", None)
        self.latest[event] = data
        self.sample_times[event] = at

    def poll(self):
        if self.child is None:
            return
        exit_code = self.child.poll()
        pending_data = False
        try:
            if self.path is None:
                self.path = next(self.directory.glob(f"*-{self.session_id}.jsonl"), None)
                if self.path is not None and not self.finishing:
                    self.info.clear()
            if self.path is not None:
                pending_data = self._read()
        except (OSError, ValueError, KeyError) as error:
            self.info.setText(f"Live data unavailable: {error}")
        if exit_code is not None and not pending_data:
            self.finished_elapsed = self.sample_times.get("session_ended", self._elapsed())
            self.child = None
            if exit_code == 0 and "session_ended" in self.latest:
                self.info.setText("Saved · Final session values")
            else:
                self.info.setText(f"Recorder exited with code {exit_code}."
                                  + (" Displaying partial session values." if self.path else ""))
        self._display()
        self._controls()

    def _elapsed(self):
        if self.finished_elapsed is not None:
            return self.finished_elapsed
        return time.monotonic() - self.started if self.started is not None else None

    def _sample(self, source, elapsed):
        key = "frame_interval" if source == "frames" else f"{source}_interval"
        interval = self.latest.get("session_started", {}).get(key, getattr(self.settings, key))
        # Batches and hardware measurements have different update intervals.
        if elapsed is not None and elapsed - self.sample_times.get(source, -math.inf) <= max(1.5, 2.5 * interval):
            return self.latest.get(source, {})
        return {}

    def _display(self):
        elapsed = self._elapsed()
        steam_failed = "steamvr" in self.failed_sources
        steam = self.latest.get("steamvr", {}) if not steam_failed else {}
        if not steam.get("available"):
            steam = {}
        phase = "unknown" if steam_failed else self.latest.get("vr_phase", {}).get("phase", "unknown")
        phase_label = PHASE_NAMES.get(phase, PHASE_NAMES["unknown"])
        frame_state = self.latest.get("frame_status", {})
        frames = self._sample("frames", elapsed) if frame_state.get("available") and steam.get("headset_connected") else {}
        if self.child is not None:
            state = "Recording" if steam.get("available") and frames else "Waiting for SteamVR"
        else:
            state = "Stopped" if self.finished_elapsed is not None else "Idle"
        self.status.setText(state)
        self.elapsed.setText(f"Elapsed {elapsed:.1f} s" if elapsed is not None else "Elapsed —")
        self.session_label.setText(f"Session: {self.path.name}" if self.path else "Session: —")
        self.session_label.setToolTip(str(self.path) if self.path else "")

        streaming = steam.get("streaming", {})
        mode = streaming.get("bitrate_mode")
        manual_target = streaming.get("configured_target_mbps") if mode == "manual" else None
        dynamic_target = streaming.get("dynamic_target_mbps") if mode == "automatic" else None
        width = streaming.get("configured_encoded_width") if streaming.get("encoded_width_mode") == "manual" else None
        hz = steam.get("refresh_hz")
        frame_budget = 1000 / hz if _measured(hz) and hz > 0 else None
        totals = self.frame_counts.get(phase, {})
        duration = frames.get("duration_seconds")
        flux = self._sample("network", elapsed)
        wireless = self._sample("wireless", elapsed) if flux.get("adapter_type") == "wireless" and flux.get("connected") else {}
        rates = flux if flux.get("valid") else {}
        gpu = self._sample("gpu", elapsed)
        device = gpu.get("device", {})
        gpu_model = device.get("reported_model_name") or " ".join(
            part for part in (device.get("vendor"), device.get("model_id")) if part
        )
        gpu_label = " · ".join(part for part in (gpu_model, device.get("drm_card") or device.get("pci_address")) if part)
        memory = self._sample("memory", elapsed)
        adapter_status = {True: "Up", False: "Down", None: "Unknown"}[flux.get("connected")]
        log_state = self.latest.get("steamvr_logs", {}).get("available")
        diagnostic_status = {True: "Logs available", False: "Logs unavailable", None: "—"}[log_state]
        if self.latest.get("problem_attribution"):
            diagnostic_status += " · Report received"
        audio_drop = self.latest.get("audio_drop_report")
        values = {
            "SteamVR diagnostics": diagnostic_status,
            "Last AudioClientDrop": f"{audio_drop['value']} · {REPORT_SCOPES[audio_drop['scope']]}" if audio_drop else "—",
            "SteamVR version": steam.get("version") or "—",
            "Headset": steam.get("runtime_reported_headset_model") or "—",
            "VR phase": phase_label if elapsed is not None else "—",
            "Bitrate mode": {"manual": "Manual", "automatic": "Automatic"}.get(mode, "Unknown"),
            "Configured bitrate": _value(manual_target, " Mbit/s", digits=0),
            "Dynamic target": _value(dynamic_target, " Mbit/s", digits=1,
                                     missing="Unavailable" if mode == "automatic" else "—"),
            "Encoded video size": _value(width, " px wide (configured)", digits=0, missing="Unavailable"),
            "Refresh rate": _value(hz, " Hz"),
            "Compositor FPS": _value(frames["consecutive_frames"] / duration if duration else None, digits=1),
            "Current GPU frame time": _value(frames.get("metrics", {}).get("gpu_ms", {}).get("latest"), " ms"),
            "Frame budget": _value(frame_budget, " ms"),
            "Peak GPU frame time": _value(self.peak_gpu, " ms"),
            "Frame repeats": _value(totals.get("repeats"), digits=0),
            "Frame anomalies": _value(totals.get("anomalies"), digits=0),
            "Counter scope": phase_label if elapsed is not None else "—",
            "Adapter": f"{flux['adapter_type'].capitalize()} · {adapter_status}" if flux.get("adapter_type") else "Unavailable",
            "Adapter TX / RX": _pair(rates.get("tx_mbps"), rates.get("rx_mbps"), " Mbit/s"),
            "WLAN signal": _value(wireless.get("signal_dbm"), " dBm", digits=0),
            "WLAN TX / RX PHY": _pair(wireless.get("tx_phy_mbps"), wireless.get("rx_phy_mbps"), " Mbit/s"),
            "GPU": gpu_label or "—",
            "GPU utilization": _value(gpu.get("gpu_percent"), "%", digits=1),
            "Video engine (combined)": _value(gpu.get("video_percent"), "%", digits=1),
            "Encode / decode": _pair(gpu.get("encode_percent"), gpu.get("decode_percent"), "%"),
            "RAM used": _value(memory.get("ram_used_bytes"), " GiB", 2**30),
            "VRAM used": _value(gpu.get("vram_used_bytes"), " GiB", 2**30),
        }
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
        self.event_appearances = []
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
        legend = QLabel(LEGEND)
        legend.setWordWrap(True)
        outer.addWidget(legend)
        self.graphics = pg.GraphicsLayoutWidget()
        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(self.graphics)
        self.details = QTabWidget()
        self.events = QTreeWidget()
        self.events.setHeaderLabels(["Time (s)", "Event", "Severity", "Source"])
        self.events.setRootIsDecorated(False)
        self.events.currentItemChanged.connect(self.focus)
        self.events.itemClicked.connect(self.reveal_event)
        self.details.addTab(self.events, "Events")
        self.summary = _text_view()
        self.details.addTab(self.summary, "Statistics")
        split.addWidget(self.details)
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
        self.event_appearances = [classify_event(event) for event in self.events_data]
        for event, appearance in zip(self.events_data, self.event_appearances):
            source = ", ".join(event.data.get("sources", ())) or event.data.get("source")
            source = source or ("PipeWire" if event.event == "pipewire_event" else event.event.replace("_", " "))
            item = QTreeWidgetItem([event_time(event), appearance.title, appearance.severity, source])
            tooltip = event_tooltip(event, appearance)
            for column in range(self.events.columnCount()):
                item.setToolTip(column, tooltip)
            item.setData(0, Qt.ItemDataRole.UserRole, (event.start, event.end))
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
        events_track = EventTrack(self.events_data, self.event_appearances)
        events_track.event_selected.connect(self.select_event)
        self.graphics.addItem(events_track, row=0, col=0)
        self.plots.append(events_track)
        labels = [box.currentData() for box in self.metric_boxes]
        for index, (label, color) in enumerate(zip(labels, ("#237096", "#158063", "#8e55a0")), 1):
            plot = self.graphics.addPlot(row=index, col=0)
            plot.getAxis("left").setWidth(160)
            plot.setLabel("left", label or "No metric")
            plot.showGrid(x=True, y=True, alpha=0.2)
            if self.series.get(label):
                x, y = zip(*self.series[label])
                discrete = is_discrete_metric(label)
                plot.plot(x, y, pen=None if discrete else pg.mkPen(color, width=1.5),
                          symbol="o" if discrete or len(x) < 50 else None,
                          symbolSize=4, symbolPen=None, symbolBrush=color, connect="finite")
            self.plots.append(plot)
        # Limiting the only row shrinks the graphics layout until the next resize.
        events_track.setMaximumHeight(110)
        self.plots[-1].setLabel("bottom", "Elapsed time (s)")
        for plot in self.plots:
            plot.getViewBox().sigXRangeChanged.connect(self.sync_range)
        for plot in self.plots[:-1]:
            plot.hideAxis("bottom")
        self.reset_zoom()
        self.focus(self.events.currentItem(), None)
        events_track.refresh()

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
            intervals.extend((event.start, event.end) for event in self.events_data)
            start = min((a for a, _ in intervals), default=0)
            end = max((b for _, b in intervals), default=max(self.duration, 1))
            self.sync_range(None, (max(0, start - 0.05), max(end + 0.05, start + 0.2)))
            for plot in self.plots[1:]:
                plot.enableAutoRange(axis="y")

    def select_event(self, index):
        item = self.events.topLevelItem(index)
        self.details.setCurrentWidget(self.events)
        self.events.setCurrentItem(item)
        self.events.scrollToItem(item)

    def focus(self, current, _previous):
        for plot, item in self.focus_items:
            plot.removeItem(item)
        self.focus_items.clear()
        if current is None or not self.plots:
            return
        start, end = current.data(0, Qt.ItemDataRole.UserRole)
        for plot in self.plots:
            if start == end:
                item = pg.InfiniteLine(end, pen=pg.mkPen("#247498", width=2), movable=False)
            else:
                item = pg.LinearRegionItem([start, end], movable=False, brush=(36, 116, 152, 48))
                # Keep the event-track symbol clickable even when its interval is selected.
                item.setZValue(-1)
            item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            plot.addItem(item, ignoreBounds=True)
            self.focus_items.append((plot, item))
        self.reveal_event(current)

    def reveal_event(self, current, _column=0):
        if current is None or not self.plots:
            return
        _, end = current.data(0, Qt.ItemDataRole.UserRole)
        left, right = self.plots[0].viewRange()[0]
        if not left <= end <= right:
            span = right - left
            left = max(0, end - span / 2)
            self.sync_range(None, (left, left + span))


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
