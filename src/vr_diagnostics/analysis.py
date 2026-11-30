"""Streaming session statistics, time-window correlations and plot data."""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime
import math
from pathlib import Path

from .diagnostics import (
    AUDIO_DROP, FRAME_REPEATS, PIPEWIRE_NODE_ERRORS, PIPEWIRE_XRUNS, RESET_REQUESTS,
    STEAMVR_UNDERFLOWS, AttributionStats, AudioStats, attribution_counters, attribution_label,
    attribution_value, is_discrete_metric, is_reset_request, report_scope,
)
from .session import SCHEMA_VERSION, records
from .steam_events import SteamEventDuplicates


GIB = 2**30
FRAME_KEYS = {
    "gpu_ms": "OpenVR total render GPU time (ms)",
    "compositor_gpu_ms": "Compositor GPU time (ms)",
    "compositor_cpu_ms": "Compositor CPU submission (ms)",
    "client_interval_ms": "Client frame interval (ms)",
    "present_block_ms": "Compositor present block (ms)",
}
METRICS = {
    "network": {
        "tx_mbps": ("Adapter TX (Mbps)", 1), "rx_mbps": ("Adapter RX (Mbps)", 1),
    },
    "wireless": {
        "signal_dbm": ("WLAN signal (dBm)", 1),
        "tx_phy_mbps": ("WLAN TX PHY (Mbps)", 1), "rx_phy_mbps": ("WLAN RX PHY (Mbps)", 1),
    },
    "gpu": {
        "gpu_percent": ("GPU utilization (%)", 1), "video_percent": ("Combined video-engine utilization (%)", 1),
        "encode_percent": ("Encode utilization (%)", 1), "decode_percent": ("Decode utilization (%)", 1),
        "vram_used_bytes": ("VRAM used (GiB)", GIB),
        "vram_available_bytes": ("VRAM available (GiB)", GIB),
        "gpu_clock_mhz": ("GPU clock (MHz)", 1), "memory_clock_mhz": ("Memory clock (MHz)", 1),
        "temperature_c": ("GPU temperature (°C)", 1), "power_w": ("Reported device power (W)", 1),
    },
    "memory": {
        "ram_used_bytes": ("RAM used (GiB)", GIB), "ram_available_bytes": ("RAM available (GiB)", GIB),
        "swap_used_bytes": ("Swap used (GiB)", GIB),
    },
}
SOURCE_EVENTS = {
    "steamvr", "frame_status", "steamvr_logs", "kernel_logs", "gpu", "network", "wireless", "memory", "pipewire_audio",
}
PHASE_NAMES = {
    "active_application": "Active VR application",
    "active_streaming": "Active Steam Link connection",
    "compositor_only": "Compositor running, activity unconfirmed",
    "waiting": "Initializing / waiting",
    "unavailable": "SteamVR unavailable",
    "interrupted": "Runtime / headset interrupted",
    "unknown": "Activity unknown",
}
ACTIVE_PHASES = {"active_application", "active_streaming"}
FRAME_COUNTS = ("count", "missed_indices", "previous_frame_scanouts", "extra_presentations",
                "reprojection", "mis_presentations", "over_budget", "compositor_cpu_over_budget",
                "flagged_frames", "detailed_frames")
LEGACY_FRAME_KEYS = {"previous_frame_scanouts": "dropped", "extra_presentations": "repeated",
                     "mis_presentations": "late"}
LEGACY_GAP_KINDS = {"compositor_clock_reset": "legacy_history_regression",
                    "frame_index_gap": "legacy_index_discontinuity"}
DIAGNOSTIC_EVENTS = {"frame_anomaly", "frame_gap", "steamvr_event", "network_event",
                     "kernel_event", "memory_event", "pipewire_event", "source_error", "marker"}


def _number(value) -> bool:
    return type(value) in (int, float) and -math.inf < value < math.inf


@dataclass
class Distribution:
    """Keep exact extrema and mean, with bounded storage for quantiles."""

    weighted: bool = False
    count: int = 0
    weight: float = 0.0
    total: float = 0.0
    minimum: float = math.inf
    maximum: float = -math.inf
    bins: Counter = field(default_factory=Counter)
    width: float = 0.0

    def add(self, value: float, weight: float = 1.0) -> None:
        self.count += 1
        self.weight += weight
        self.total += value * weight
        self.minimum = min(self.minimum, value)
        self.maximum = max(self.maximum, value)
        self._bucket(value, weight)

    def _bucket(self, value: float, weight: float) -> None:
        self.bins[self._value(value)] += weight
        if len(self.bins) > 2048:
            self.width = max(self.width * 2, (self.maximum - self.minimum) / 1024)
            old, self.bins = self.bins, Counter()
            for value, old_weight in old.items():
                self.bins[self._value(value)] += old_weight

    def _value(self, value: float) -> float:
        if not self.width:
            return value
        return (math.floor(value / self.width) + 0.5) * self.width

    def merge_frames(self, frames: dict, width: float = 0.25) -> None:
        self.count += frames["count"]
        self.weight += frames["count"]
        self.total += frames["sum"]
        self.minimum = min(self.minimum, frames["min"])
        self.maximum = max(self.maximum, frames["max"])
        for index, count in frames["bins"].items():
            midpoint = (int(index) + 0.5) * width
            self._bucket(max(frames["min"], min(frames["max"], midpoint)), count)

    @property
    def mean(self) -> float | None:
        return self.total / self.weight if self.weight else None

    def percentiles(self, fractions=(0.5, 0.95, 0.99)) -> list[float]:
        if not self.weight:
            return []
        points = sorted(self.bins.items())
        cumulative = []
        total = 0.0
        for _, weight in points:
            total += weight
            cumulative.append(total)

        def clipped(index):
            return max(self.minimum, min(self.maximum, points[min(index, len(points) - 1)][0]))

        result = []
        for fraction in fractions:
            if self.weighted:
                result.append(clipped(bisect_left(cumulative, fraction * total)))
            else:
                rank = fraction * (total - 1)
                low = clipped(bisect_right(cumulative, math.floor(rank)))
                high = clipped(bisect_right(cumulative, math.ceil(rank)))
                result.append(low + (rank % 1) * (high - low))
        return result


@dataclass
class ProcessChange:
    name: str
    role: str
    first: float
    last: float
    peak: float

    def add(self, value: float) -> None:
        self.last = value
        self.peak = max(self.peak, value)


@dataclass
class Report:
    path: Path
    started: str
    header: dict
    finished: bool = False
    duration: float = 0.0
    steam: list[dict] = field(default_factory=list)
    gpu_devices: list[dict] = field(default_factory=list)
    metrics: dict[str, Distribution] = field(default_factory=dict)
    sources: dict[str, set[bool]] = field(default_factory=lambda: defaultdict(set))
    coverage: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    events: Counter = field(default_factory=Counter)
    attribution_scopes: Counter = field(default_factory=Counter)
    attribution: dict[tuple[str, str, str], AttributionStats] = field(default_factory=dict)
    audio: AudioStats = field(default_factory=AudioStats)
    frame_counts: Counter = field(default_factory=Counter)
    phase_counts: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    phase_metrics: dict[str, dict[str, Distribution]] = field(default_factory=lambda: defaultdict(dict))
    phase_times: Counter = field(default_factory=Counter)
    gpu_sources: dict[str, set] = field(default_factory=lambda: defaultdict(set))
    network_counts: Counter = field(default_factory=Counter)
    network_types: set[str] = field(default_factory=set)
    network_bands: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    process_changes: dict = field(default_factory=dict)
    memory_endpoints: dict = field(default_factory=dict)
    correlations: Counter = field(default_factory=Counter)
    phase_correlations: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    phase_windows: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    biggest_frames: list[tuple[float, dict]] = field(default_factory=list)


def _source_timestamp(value: str | None) -> float | None:
    if not value:
        return None
    try:
        timestamp = datetime.fromisoformat(value)
        return timestamp.timestamp() if timestamp.tzinfo else None
    except (ValueError, OSError, OverflowError):
        return None


def event_window(record: dict, started: float | None) -> tuple[float, float] | None:
    """Return a known diagnostic interval in elapsed session seconds."""
    at = record["elapsed_seconds"]
    data = record["data"]
    event = record["event"]
    if event in ("steamvr_event", "kernel_event"):
        observed = _source_timestamp(record["timestamp"])
        source = _source_timestamp(data.get("source_timestamp"))
        if started is None or source is None or observed is None or abs(observed - started - at) > 0.5:
            return None
        end = source - started
        precision = data.get("time_precision_seconds", 0)
        if end + precision < 0 or end > at + 0.05:
            return None
        return max(0, end - data.get("window_seconds", 0)), max(0, min(at, end + precision))
    if event == "frames":
        start = min(at, max(0, at + data.get("start_offset_seconds", 0)))
        end = min(at, max(start, at + data.get("end_offset_seconds", 0)))
        return start, end
    if event in ("frame_anomaly", "frame_gap"):
        at += data.get("offset_seconds", 0)
        return (at, at) if at >= 0 else None
    if event in ("network", "network_event", "pipewire_event"):
        return max(0, at - data.get("duration_seconds", 0)), at
    return at, at


def _reported_attribution_interval(row: dict, started: float | None, window) -> tuple[float, float] | None:
    data = row["data"]
    if (row["event"] != "steamvr_event" or data.get("kind") != "problem_attribution"
            or report_scope(data) != "reported_window"
            or window is None or data.get("time_precision_seconds", 0) != 0):
        return None
    duration = data.get("window_seconds")
    if not _number(duration) or duration <= 0:
        return None
    end = round(_source_timestamp(data["source_timestamp"]) - started, 6)
    begin = end - duration
    if begin < 0 or end > row["elapsed_seconds"] + 1e-6:
        return None
    return begin, end


def _collect_diagnostics(report: Report, row: dict, display_window, report_interval) -> None:
    event, data = row["event"], row["data"]
    kind = data.get("kind")
    at = display_window[1] if display_window is not None else row["elapsed_seconds"]
    if event == "steamvr_event" and kind == "problem_attribution":
        report.attribution_scopes[report_scope(data)] += 1
        for key, value in attribution_counters(data):
            stats = report.attribution.get(key)
            if stats is None:
                stats = report.attribution[key] = AttributionStats()
            stats.add(value, at, report_interval)
    if event == "steamvr_event" and is_reset_request(data):
        report.events["stream_reset_request"] += 1
    if event == "pipewire_audio" and data.get("available"):
        if type(nodes := data.get("nodes_in_error")) is int and type(links := data.get("links_in_error")) is int:
            report.audio.graph_samples += 1
            report.audio.peak_nodes_in_error = max(report.audio.peak_nodes_in_error, nodes)
            report.audio.peak_links_in_error = max(report.audio.peak_links_in_error, links)
        status = data.get("counter_status")
        if status:
            report.audio.counter_status[status] += 1
        value, duration = data.get("xrun_error_delta"), data.get("counter_duration_seconds")
        if type(value) is int and value >= 0 and _number(duration) and duration > 0:
            report.audio.add(value, duration)
    if (event, kind) in {
        ("steamvr_event", "audio_jitter_buffer_underflow"),
        ("pipewire_event", "pipewire_graph_error"), ("pipewire_event", "pipewire_xrun_error_increase"),
    }:
        report.audio.mark(kind, at)


def _rate_band(mbps: float) -> str:
    for limit, band in ((10, "0–10"), (50, "10–50"), (100, "50–100"), (200, "100–200")):
        if mbps < limit:
            return band
    return "200+"


def _merge_intervals(intervals):
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            begin, last = merged[-1]
            merged[-1] = (begin, max(last, end))
        else:
            merged.append((start, end))
    return [start for start, _ in merged], [end for _, end in merged]


def _remember(options: list, value: dict) -> None:
    if value and value not in options and len(options) < 40:
        options.append(value)


def _correlation_ranges(report: Report, record: dict, window: tuple | None,
                        ranges: dict, previous_gpu: tuple | None, report_interval) -> tuple | None:
    event, data, at = record["event"], record["data"], record["elapsed_seconds"]
    kind = data.get("kind")
    if window is not None:
        if (event, kind) in (
            ("steamvr_event", "stream_reset"), ("steamvr_event", "unexpected_video_frame_id"),
            ("steamvr_event", "encoder_error"), ("steamvr_event", "decoder_error"),
            ("steamvr_event", "vulkan_video_error"), ("network_event", "tx_rate_drop"),
            ("network_event", "link_transition"),
        ) or event in ("kernel_event", "marker") or kind in {
            "audio_jitter_buffer_underflow", "pipewire_xrun_error_increase",
        }:
            start, end = window
            ranges[kind or "marker"].append((max(0, start - 0.25), end + 0.25))
    if report_interval is not None:
        for category in (AUDIO_DROP, "DecodeSlow", "NetworkSlow", "ClientRxLoss", "RetransmitRequested"):
            if attribution_value(data, category):
                ranges[f"SteamVR {category} reported window"].append(report_interval)
    if event != "gpu":
        return previous_gpu
    same_gpu = previous_gpu and previous_gpu[1].get("device") == data.get("device")
    if same_gpu and 0 < at - previous_gpu[0] <= 2 * report.header.get("gpu_interval", 1):
        previous = previous_gpu[1]
        if any(previous.get(key, -1) >= 90 for key in ("video_percent", "encode_percent", "decode_percent")):
            ranges["high_video_utilization"].append((previous_gpu[0], at))
        before, current = previous.get("vram_used_bytes"), data.get("vram_used_bytes")
        if _number(before) and _number(current) and current - before >= 256 * 2**20:
            ranges["vram_increase"].append((previous_gpu[0], at))
    return at, data


def _validated_records(stream, schema: int):
    if schema != 1:
        yield from stream
        return
    log_duplicates = SteamEventDuplicates()
    frames = deque(maxlen=2048)
    for row in stream:
        event, data, at = row["event"], row["data"], row["elapsed_seconds"]
        if event == "steamvr_event" and log_duplicates.duplicate(data, at):
            continue
        if event == "frame_gap" and data.get("kind") in LEGACY_GAP_KINDS:
            row = {**row, "data": {**data, "kind": LEGACY_GAP_KINDS[data["kind"]]}}
        if event == "frame_anomaly" and data.get("frame_index") is not None:
            while frames and at - frames[0][0] > 5:
                frames.popleft()
            signature = {key: value for key, value in data.items() if key not in ("offset_seconds", "timing_basis")}
            if any(previous == signature for _, previous in frames):
                continue
            frames.append((at, signature))
        yield row


def _add_frame_metrics(metrics, data):
    duration = data["duration_seconds"]
    if duration > 0:
        stats = metrics.setdefault("Compositor frame cadence (FPS)", Distribution(weighted=True))
        stats.add(data["consecutive_frames"] / duration, duration)
    for key, aggregate in data["metrics"].items():
        if key in FRAME_KEYS and aggregate["count"] > 0:
            stats = metrics.setdefault(FRAME_KEYS[key], Distribution())
            stats.merge_frames(aggregate, data.get("bin_width_ms", 0.25))


def analyze(path: Path) -> Report:
    """Read a session into bounded metric distributions and correlate events."""
    stream = records(path)
    header = next(stream, None)
    if not header or header["event"] != "session_started":
        raise ValueError("Session start record is missing")
    schema = header["data"].get("schema_version")
    if schema not in (1, SCHEMA_VERSION):
        raise ValueError(f"Unsupported session schema: {header['data'].get('schema_version')}")
    report = Report(path, header["timestamp"], header["data"])
    start = _source_timestamp(report.started)
    initial_steam = report.header.get("steamvr", {})
    if initial_steam.get("version"):
        _remember(report.steam, initial_steam)
    _remember(report.gpu_devices, report.header.get("selected_gpu"))
    for source, state in report.header.get("sources", {}).items():
        report.sources[source].add(bool(state))
    ranges = defaultdict(list)
    previous_gpu = None
    last_event = "session_started"
    phase, phase_start = "unknown", 0.0
    for row in _validated_records(stream, schema):
        event, data = row["event"], row["data"]
        report.duration = max(report.duration, row["elapsed_seconds"])
        last_event = event
        if event == "vr_phase":
            at = row["elapsed_seconds"]
            report.phase_times[phase] += max(0, at - phase_start)
            phase = data["phase"]
            phase_start = at
        if event in SOURCE_EVENTS and isinstance(data.get("available"), bool):
            report.sources[event].add(data["available"])
            if event in {"gpu", "memory", "wireless"}:
                report.coverage[event]["valid" if data["available"] else "invalid"] += 1
        if event == "source_error":
            report.sources[data["source"]].add(False)
            report.coverage[data["source"]]["errors"] += 1
        if event == "steamvr" and data.get("available"):
            _remember(report.steam, data)
        if event == "gpu":
            _remember(report.gpu_devices, data.get("device"))
            for metric, source in data.get("metric_sources", {}).items():
                report.gpu_sources[metric].add(source)
        if event in DIAGNOSTIC_EVENTS:
            report.events[data.get("kind") or event] += 1
        if event == "frames":
            frame_phase = data.get("phase", "unknown") if schema != 1 else "unknown"
            phase_counts = report.phase_counts[frame_phase]
            for name in FRAME_COUNTS:
                count = data.get(name, data.get(LEGACY_FRAME_KEYS.get(name), 0))
                phase_counts[name] += count
                report.frame_counts[name] += count
            _add_frame_metrics(report.phase_metrics[frame_phase], data)
            if frame_phase in ACTIVE_PHASES or schema == 1:
                _add_frame_metrics(report.metrics, data)
        if event == "network":
            if data.get("adapter_type"):
                report.network_types.add(data["adapter_type"])
            report.network_counts["valid" if data.get("valid") else "invalid"] += 1
            if data.get("valid"):
                for direction in ("tx", "rx"):
                    report.network_counts[f"{direction}_bytes"] += data[f"{direction}_bytes"]
                    report.network_bands[direction][_rate_band(data[f"{direction}_mbps"])] += data["duration_seconds"]
        for key, (label, divisor) in METRICS.get(event, {}).items():
            value = data.get(key)
            if _number(value) and (event != "network" or data.get("valid")):
                weight = data["duration_seconds"] if event == "network" else 1
                if weight > 0:
                    stats = report.metrics.setdefault(label, Distribution(weighted=event == "network"))
                    stats.add(value / divisor, weight)
                    if key in ("ram_used_bytes", "swap_used_bytes", "vram_used_bytes"):
                        report.memory_endpoints.setdefault(key, [value, value])[1] = value
        if event == "memory":
            for proc in data.get("processes", []):
                for metric in ("rss_bytes", "vram_bytes"):
                    value = proc.get(metric)
                    if _number(value):
                        key = (proc["pid"], proc["started_unix_seconds"], metric)
                        change = report.process_changes.get(key)
                        if change is None:
                            change = ProcessChange(proc.get("name") or str(proc["pid"]), proc["role"], value, value, value)
                            report.process_changes[key] = change
                        change.add(value)
        window = event_window(row, start)
        attribution_interval = _reported_attribution_interval(row, start, window)
        _collect_diagnostics(report, row, window, attribution_interval)
        previous_gpu = _correlation_ranges(report, row, window, ranges, previous_gpu, attribution_interval)
    report.phase_times[phase] += max(0, report.duration - phase_start)
    report.finished = last_event == "session_ended"
    _analyze_anomalous_frames(path, start, report, ranges)
    return report


def _analyze_anomalous_frames(path: Path, start: float | None, report: Report, ranges: dict) -> None:
    if not report.events["frame_anomaly"]:
        return
    sorted_ranges = {kind: _merge_intervals(values) for kind, values in ranges.items()}
    for row in _validated_records(records(path), report.header["schema_version"]):
        if row["event"] != "frame_anomaly":
            continue
        window = event_window(row, start)
        if window is None:
            continue
        at = window[0]
        phase = row["data"].get("phase", "unknown")
        if row["data"].get("timing_basis") != "observed_poll_only":
            report.phase_windows[phase][int(at // 10) * 10] += 1
            for kind, (starts, ends) in sorted_ranges.items():
                index = bisect_right(starts, at) - 1
                if index >= 0 and at <= ends[index]:
                    report.correlations[kind] += 1
                    report.phase_correlations[phase][kind] += 1
        report.biggest_frames.append((at, row["data"]))
        report.biggest_frames.sort(key=lambda pair: max(pair[1].get("gpu_ms", 0), pair[1].get("client_interval_ms", 0)),
                                   reverse=True)
        del report.biggest_frames[5:]


def _plot_values(row: dict, window: tuple[float, float], detailed_peaks: set[str]):
    event, data = row["event"], row["data"]
    start, end = window
    if event == "steamvr_event":
        if data.get("kind") == "problem_attribution":
            for key, value in attribution_counters(data):
                yield attribution_label(key), end, value
        elif is_reset_request(data):
            yield RESET_REQUESTS, end, 1
        elif data.get("kind") == "audio_jitter_buffer_underflow":
            yield STEAMVR_UNDERFLOWS, end, 1
    if event == "pipewire_audio" and data.get("available"):
        for key, label in (("xrun_error_delta", PIPEWIRE_XRUNS), ("nodes_in_error", PIPEWIRE_NODE_ERRORS)):
            if _number(value := data.get(key)):
                yield label, end, value
    if event == "frames":
        repeats = data.get("previous_frame_scanouts", data.get("dropped"))
        if _number(repeats):
            yield FRAME_REPEATS, end, repeats
        for key, aggregate in data["metrics"].items():
            if key in FRAME_KEYS and key not in detailed_peaks:
                offset = aggregate.get("max_offset_seconds")
                at = end if offset is None else min(end, max(start, row["elapsed_seconds"] + offset))
                yield FRAME_KEYS[key], at, aggregate["max"]
        if data["duration_seconds"] > 0:
            yield "Compositor frame cadence (FPS)", end, data["consecutive_frames"] / data["duration_seconds"]
    if event == "frame_anomaly":
        for key, label in FRAME_KEYS.items():
            if _number(data.get(key)):
                yield label, end, data[key]
    for key, (label, divisor) in METRICS.get(event, {}).items():
        value = data.get(key)
        if _number(value) and (event != "network" or data.get("valid")) and data.get("available", True):
            yield label, end, value / divisor


def _timeline_records(stream):
    # Frame details are written immediately after their enclosing batch. Retain the
    # batch until its details have had a chance to supply the peak's own timestamp.
    batch = None
    detailed_peaks = set()
    for row in stream:
        if (batch and row["event"] == "frame_anomaly"
                and row["elapsed_seconds"] == batch["elapsed_seconds"]):
            for key, aggregate in batch["data"]["metrics"].items():
                if row["data"].get(key) == aggregate["max"]:
                    detailed_peaks.add(key)
            yield row, set()
            continue
        if batch:
            yield batch, detailed_peaks
            batch, detailed_peaks = None, set()
        if row["event"] == "frames":
            batch = row
        else:
            yield row, set()
    if batch:
        yield batch, detailed_peaks


@dataclass(frozen=True)
class TimelineEvent:
    start: float
    end: float
    event: str
    data: dict
    timing: str | None = None


def timeline(path: Path, report: Report, limit: int = 1800) -> tuple[dict, list[TimelineEvent]]:
    """Return downsampled metrics and diagnostic markers for the event track."""
    buckets = defaultdict(dict)
    events = []
    attribution_markers = {}
    breaks = defaultdict(list)
    present = set()
    adapter_sample = previous_adapter_sample = None
    start = _source_timestamp(report.started)
    stride = max(report.duration / limit, 0.02)
    stream = _validated_records(records(path), report.header["schema_version"])
    for row, detailed_peaks in _timeline_records(stream):
        window = event_window(row, start)
        observed_only = window is None and row["event"] in DIAGNOSTIC_EVENTS
        if observed_only:
            at = row["elapsed_seconds"]
            window = at, at
        if window is None:
            continue
        at = window[1]
        event, data = row["event"], row["data"]
        if event == "network":
            previous_adapter_sample, adapter_sample = adapter_sample, (at, data)
        elif event == "source_error" and data.get("source") == "network":
            adapter_sample = previous_adapter_sample = None
        for key, (label, _) in METRICS.get(event, {}).items():
            if label in present and (
                not _number(data.get(key)) or not data.get("available", True)
                or (event == "network" and not data.get("valid"))
            ):
                breaks[label].append(at)
                present.discard(label)
        if ((event == "frame_status" and not data.get("available"))
                or (event == "frame_gap" and data.get("kind") in
                    {"capture_gap", "legacy_index_discontinuity", "legacy_history_regression",
                     "compositor_restarted", "frame_index_reset"})):
            for label in (*FRAME_KEYS.values(), "Compositor frame cadence (FPS)"):
                breaks[label].append(at)
        for name, point_at, value in _plot_values(row, window, detailed_peaks):
            present.add(name)
            values = buckets[name]
            bucket = int(point_at / stride)
            point = point_at, value
            low, high = values.get(bucket, (point, point))
            values[bucket] = (min(low, point, key=lambda sample: sample[1]),
                              max(high, point, key=lambda sample: sample[1]))
        if event == "pipewire_audio" and not data.get("available"):
            breaks[PIPEWIRE_NODE_ERRORS].append(at)
        if event in DIAGNOSTIC_EVENTS:
            if event == "network_event" and data.get("kind") == "tx_rate_drop":
                data = _rate_drop_values(data, at, adapter_sample, previous_adapter_sample)
            timing = "observed_poll_only" if observed_only else data.get("timing_basis")
            if event == "pipewire_event":
                timing = "poll_interval"
            if timing is None and event in {"frame_anomaly", "frame_gap"}:
                timing = "estimated_from_poll" if _number(data.get("offset_seconds")) else "observed_poll_only"
            marker = TimelineEvent(*window, event, data, timing)
            if data.get("kind") == "problem_attribution":
                if report_scope(data) != "steamvr_session_total" and any(
                    attribution_value(data, category) for category in (AUDIO_DROP, "ClientResetRequest", "StreamReset")
                ):
                    # Keep at most one report marker per ten seconds. Prefer a report with a positive audio value.
                    bucket = int(at // 10)
                    priority = bool(attribution_value(data, AUDIO_DROP))
                    if bucket not in attribution_markers or priority > attribution_markers[bucket][0]:
                        attribution_markers[bucket] = priority, marker
            elif data.get("kind") != "audio_stream_state" or data.get("state") == "unconnected":
                events.append(marker)
    events.extend(marker for _, marker in attribution_markers.values())
    series = {}
    for name, values in buckets.items():
        ordered = sorted({point for bounds in values.values() for point in bounds})
        if is_discrete_metric(name):
            series[name] = ordered
            continue
        points = []
        previous = None
        interruptions = sorted(breaks[name])
        typical = _plot_interval(name, report.header)
        for point in ordered:
            if previous is not None:
                gap_index = bisect_right(interruptions, previous)
                broken = gap_index < len(interruptions) and interruptions[gap_index] <= point[0]
                if broken or point[0] - previous > max(typical * 2.5, stride * 2.5):
                    points.append((previous, math.nan))
            points.append(point)
            previous = point[0]
        series[name] = points
    return series, sorted(events, key=lambda event: event.end)


def _rate_drop_values(data, at, sample, previous):
    """Attach only measurements that match the network event's sampling interval."""
    if not sample or sample[0] != at or not sample[1].get("valid"):
        return data
    result = data.copy()
    current = sample[1]
    if _number(current.get("tx_mbps")):
        result.setdefault("tx_mbps", current["tx_mbps"])
    duration = data.get("duration_seconds")
    if (previous and _number(duration) and math.isclose(at - previous[0], duration, abs_tol=1e-6)
            and previous[1].get("valid") and _number(previous[1].get("tx_mbps"))
            and previous[1].get("adapter_type") == current.get("adapter_type")):
        result.setdefault("previous_tx_mbps", previous[1]["tx_mbps"])
    return result


def _plot_interval(name, header):
    if name == PIPEWIRE_NODE_ERRORS:
        return header.get("pipewire_audio_interval", 5)
    if name in FRAME_KEYS.values() or name.endswith("(FPS)"):
        return max(0.5, header.get("frame_interval", 0.05))
    for source, mapping in METRICS.items():
        if any(name == label for label, _ in mapping.values()):
            return header.get(f"{source}_interval", {"memory": 10, "wireless": 10,
                                                     "network": 0.5, "gpu": 1}[source])
    return 1
