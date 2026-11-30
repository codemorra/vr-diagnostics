"""Shared semantics for SteamVR report counters and audio diagnostics."""

from collections import Counter
from dataclasses import dataclass, field


REPORT_SCOPES = {
    "reported_window": "reported window",
    "unknown_window": "unknown window",
    "steamvr_session_total": "SteamVR session total",
    "legacy": "legacy report",
}
STEAM_AUDIO_EVENTS = {
    "audio_jitter_buffer_underflow", "audio_jitter_buffer_initialized", "audio_stream_state",
}
FRAME_REPEATS = "Previous-frame scanouts per compositor batch"
RESET_REQUESTS = "SteamVR: Stream reset requests"
STEAMVR_UNDERFLOWS = "SteamVR: Audio buffer underflows"
PIPEWIRE_XRUNS = "PipeWire: XRUN/error increase per interval"
PIPEWIRE_NODE_ERRORS = "PipeWire: Audio nodes in error"
AUDIO_DROP = "AudioClientDrop"


def report_scope(data: dict) -> str:
    scope = data.get("report_scope")
    return scope if scope in REPORT_SCOPES else "legacy"


def attribution_counters(data: dict):
    """Yield each value with its report scope and location in the report."""
    scope = report_scope(data)

    def values(group, label):
        for name, value in group.items():
            if type(value) is int and value >= 0:
                yield (name, label, scope), value

    for field, label in (("counters", "counter"), ("outcomes", "outcome"), ("causes", "cause")):
        yield from values(data.get(field, {}), label)
    for outcome, detail in data.get("outcome_details", {}).items():
        if outcome not in data.get("outcomes", {}):
            yield from values({outcome: detail.get("count")}, "detail outcome")
        yield from values(detail.get("causes", {}), f"cause within {outcome}")


def attribution_label(key: tuple[str, str, str]) -> str:
    category, section, scope = key
    return f"SteamVR: {category} ({section}, {REPORT_SCOPES[scope]})"


def attribution_value(data: dict, name: str) -> int | None:
    """Return a category's report-level value, with no fallback to breakdowns."""
    for field in ("causes", "outcomes", "counters"):
        value = data.get(field, {}).get(name)
        if type(value) is int and value >= 0:
            return value
    return None


@dataclass
class AttributionStats:
    reports: int = 0
    total: int = 0
    maximum: int = 0
    positive_windows: Counter = field(default_factory=Counter)
    intervals: list[tuple[float, float]] = field(default_factory=list)

    def add(self, value: int, at: float, interval: tuple[float, float] | None) -> None:
        self.reports += 1
        self.total += value
        self.maximum = max(self.maximum, value)
        if value:
            self.positive_windows[int(at // 10) * 10] += 1
        if interval is not None:
            self.intervals.append(interval)

    @property
    def mean(self) -> float:
        return self.total / self.reports

    @property
    def covered_seconds(self) -> float | None:
        """Require an explicit, fully recorded, non-overlapping window for every value."""
        if not self.intervals or len(self.intervals) != self.reports:
            return None
        total = end = 0.0
        for start, stop in sorted(self.intervals):
            if start < end - 1e-6:
                return None
            total += stop - start
            end = stop
        return total or None

    @property
    def per_minute(self) -> float | None:
        seconds = self.covered_seconds
        return self.total * 60 / seconds if seconds else None


@dataclass
class AudioStats:
    graph_samples: int = 0
    peak_nodes_in_error: int = 0
    peak_links_in_error: int = 0
    counter_status: Counter = field(default_factory=Counter)
    counter_intervals: int = 0
    counter_seconds: float = 0.0
    counter_increase: int = 0
    error_windows: dict[str, Counter] = field(default_factory=dict)

    def add(self, increase: int, duration: float) -> None:
        self.counter_intervals += 1
        self.counter_seconds += duration
        self.counter_increase += increase

    def mark(self, kind: str, at: float) -> None:
        self.error_windows.setdefault(kind, Counter())[int(at // 10) * 10] += 1

    @property
    def per_minute(self) -> float | None:
        return self.counter_increase * 60 / self.counter_seconds if self.counter_seconds else None


def is_reset_request(data: dict) -> bool:
    return data.get("kind") == "stream_reset" and data.get("reason") == "reset_request"


def is_discrete_metric(name: str | None) -> bool:
    return bool(name and (name.startswith("SteamVR: ") or name in {FRAME_REPEATS, PIPEWIRE_XRUNS}))
