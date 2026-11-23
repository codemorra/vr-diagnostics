"""Streaming session statistics, time-window correlations and plot data."""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
import math
from pathlib import Path

from .session import SCHEMA_VERSION, records


GIB = 2**30
FRAME_KEYS = {
    "gpu_ms": "Total GPU frametime (ms)",
    "compositor_gpu_ms": "Compositor GPU time (ms)",
    "compositor_cpu_ms": "Compositor CPU time (ms)",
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
        "gpu_percent": ("GPU utilization (%)", 1), "video_percent": ("Video engine utilization (%)", 1),
        "encode_percent": ("Encode utilization (%)", 1), "decode_percent": ("Decode utilization (%)", 1),
        "vram_used_bytes": ("VRAM used (GiB)", GIB),
        "vram_available_bytes": ("VRAM available (GiB)", GIB),
        "gpu_clock_mhz": ("GPU clock (MHz)", 1), "memory_clock_mhz": ("Memory clock (MHz)", 1),
        "temperature_c": ("GPU temperature (°C)", 1), "power_w": ("GPU power (W)", 1),
    },
    "memory": {
        "ram_used_bytes": ("RAM used (GiB)", GIB), "ram_available_bytes": ("RAM available (GiB)", GIB),
        "swap_used_bytes": ("Swap used (GiB)", GIB),
    },
}
SOURCE_EVENTS = {"steamvr", "frame_status", "steamvr_logs", "kernel_logs", "gpu", "network", "wireless", "memory"}
DIAGNOSTIC_EVENTS = {"frame_anomaly", "frame_gap", "steamvr_event", "network_event",
                     "kernel_event", "memory_event", "source_error", "marker"}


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
    frame_counts: Counter = field(default_factory=Counter)
    network_counts: Counter = field(default_factory=Counter)
    network_types: set[str] = field(default_factory=set)
    network_bands: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    process_changes: dict = field(default_factory=dict)
    memory_endpoints: dict = field(default_factory=dict)
    correlations: Counter = field(default_factory=Counter)
    busiest_windows: list[tuple[int, int]] = field(default_factory=list)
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
    if event in ("network", "network_event"):
        return max(0, at - data.get("duration_seconds", 0)), at
    return at, at


def event_label(record: dict) -> str:
    event, data = record["event"], record["data"]
    if event == "frame_anomaly":
        tags = [label for condition, label in (
            (data.get("over_budget"), "GPU over budget"), (data.get("reprojected"), "reprojected"),
            (data.get("compositor_cpu_over_budget"), "compositor CPU over budget"),
            (data.get("dropped"), "dropped"), (data.get("mis_presented"), "late"),
        ) if condition]
        return "Frame: " + (", ".join(tags) if tags else "timing spike")
    return data.get("kind", data.get("source", event)).replace("_", " ")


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
                        ranges: dict, previous_gpu: tuple | None) -> tuple | None:
    event, data, at = record["event"], record["data"], record["elapsed_seconds"]
    kind = data.get("kind")
    if window is not None:
        if (event, kind) in (
            ("steamvr_event", "stream_reset"), ("steamvr_event", "unexpected_video_frame_id"),
            ("steamvr_event", "encoder_error"), ("steamvr_event", "decoder_error"),
            ("steamvr_event", "vulkan_video_error"), ("network_event", "tx_rate_drop"),
            ("network_event", "link_transition"),
        ) or event in ("kernel_event", "marker"):
            start, end = window
            ranges[kind or "marker"].append((max(0, start - 0.25), end + 0.25))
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


def analyze(path: Path) -> Report:
    """Read a session into bounded metric distributions and correlate events."""
    stream = records(path)
    header = next(stream, None)
    if not header or header["event"] != "session_started":
        raise ValueError("Session start record is missing")
    if header["data"].get("schema_version") != SCHEMA_VERSION:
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
    for row in stream:
        event, data = row["event"], row["data"]
        report.duration = max(report.duration, row["elapsed_seconds"])
        last_event = event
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
        if event in DIAGNOSTIC_EVENTS:
            report.events[data.get("kind") or event] += 1
            if event == "steamvr_event":
                for indicator in data.get("counters", {}):
                    report.events[f"reports mentioning {indicator}"] += 1
        if event == "frames":
            for name in ("count", "missed_indices", "dropped", "repeated", "reprojection", "late", "over_budget",
                         "compositor_cpu_over_budget", "flagged_frames", "detailed_frames"):
                report.frame_counts[name] += data.get(name, 0)
            duration = data["duration_seconds"]
            if duration > 0:
                stats = report.metrics.setdefault("Compositor frame cadence (FPS)", Distribution(weighted=True))
                stats.add(data["consecutive_frames"] / duration, duration)
            for key, aggregate in data["metrics"].items():
                if key in FRAME_KEYS:
                    stats = report.metrics.setdefault(FRAME_KEYS[key], Distribution())
                    stats.merge_frames(aggregate, data.get("bin_width_ms", 0.25))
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
        previous_gpu = _correlation_ranges(report, row, event_window(row, start), ranges, previous_gpu)
    report.finished = last_event == "session_ended"
    _analyze_anomalous_frames(path, start, report, ranges)
    return report


def _analyze_anomalous_frames(path: Path, start: float | None, report: Report, ranges: dict) -> None:
    if not report.events["frame_anomaly"]:
        return
    windows = Counter()
    sorted_ranges = {kind: _merge_intervals(values) for kind, values in ranges.items()}
    for row in records(path):
        if row["event"] != "frame_anomaly":
            continue
        window = event_window(row, start)
        if window is None:
            continue
        at = window[0]
        windows[int(at // 10) * 10] += 1
        for kind, (starts, ends) in sorted_ranges.items():
            index = bisect_right(starts, at) - 1
            if index >= 0 and at <= ends[index]:
                report.correlations[kind] += 1
        report.biggest_frames.append((at, row["data"]))
        report.biggest_frames.sort(key=lambda pair: max(pair[1].get("gpu_ms", 0), pair[1].get("client_interval_ms", 0)),
                                   reverse=True)
        del report.biggest_frames[5:]
    report.busiest_windows = windows.most_common(5)


def _plot_values(row: dict):
    event, data = row["event"], row["data"]
    if event == "frames":
        for key, aggregate in data["metrics"].items():
            if key in FRAME_KEYS:
                yield FRAME_KEYS[key], aggregate["max"]
        if data["duration_seconds"] > 0:
            yield "Compositor frame cadence (FPS)", data["consecutive_frames"] / data["duration_seconds"]
    for key, (label, divisor) in METRICS.get(event, {}).items():
        value = data.get(key)
        if _number(value):
            yield label, value / divisor


def timeline(path: Path, report: Report, limit: int = 1800) -> tuple[dict, list]:
    """Return min/max envelopes and a bounded collection of timed annotations."""
    buckets = defaultdict(dict)
    events = {}
    start = _source_timestamp(report.started)
    stride = max(report.duration / limit, 0.02)
    for row in records(path):
        window = event_window(row, start)
        observed_only = window is None and row["event"] in {"steamvr_event", "kernel_event"}
        if observed_only:
            at = row["elapsed_seconds"]
            window = at, at
        if window is None:
            continue
        at = window[1]
        index = int(at / stride)
        for name, value in _plot_values(row):
            values = buckets[name]
            low, high = values.get(index, ((at, value), (at, value)))
            values[index] = (min(low, (at, value), key=lambda point: point[1]),
                             max(high, (at, value), key=lambda point: point[1]))
        event = row["event"]
        if event in DIAGNOSTIC_EVENTS:
            label = event_label(row)
            if observed_only:
                label += " (observed time)"
            key = index, event
            if event == "marker" or key not in events:
                marker_key = (key, at) if event == "marker" else key
                events[marker_key] = (*window, label, event)
    series = {}
    for name, values in buckets.items():
        points = []
        previous = None
        for bucket, (low, high) in sorted(values.items()):
            if previous is not None:
                typical = _plot_interval(name, report.header)
                if min(low[0], high[0]) - previous > max(typical * 2.5, stride * 2.5):
                    points.append((previous, math.nan))
            points.extend(sorted({low, high}))
            previous = max(low[0], high[0])
        series[name] = points
    return series, sorted(events.values())


def _plot_interval(name, header):
    if name in FRAME_KEYS.values() or name.endswith("(FPS)"):
        return max(0.5, header.get("frame_interval", 0.05))
    for source, mapping in METRICS.items():
        if any(name == label for label, _ in mapping.values()):
            return header.get(f"{source}_interval", {"memory": 10, "wireless": 10,
                                                     "network": 0.5, "gpu": 1}[source])
    return 1
