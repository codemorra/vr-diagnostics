"""Presentation of diagnostic events using recorded evidence."""

from dataclasses import dataclass

from .analysis import TimelineEvent, _number
from .diagnostics import REPORT_SCOPES, report_scope


@dataclass(frozen=True)
class EventAppearance:
    kind: str
    title: str
    severity: str
    description: str


CAPTURE_GAPS = {"capture_gap", "frame_index_gap", "legacy_index_discontinuity"}
SEVERITY_ORDER = {"Unknown": 0, "Information": 1, "Warning": 2, "Critical": 3}
SEVERE_DURATION_BUDGETS = 4
# Match the recording rule for an unusually long client frame interval.
CLIENT_INTERVAL_THRESHOLD = 1.2
WARNING_EVENTS = {
    "tx_rate_drop", "adapter_unavailable", "stream_disconnected", "stream_reset", "unexpected_video_frame_id",
    "vulkan_video_error", "encoder_error", "decoder_error", "video_engine_error", "gpu_reset",
    "gpu_hang", "gpu_memory_fault", "gpu_driver_error", "sustained_growth", "source_error",
    "signal_dbm_changed", "tx_phy_mbps_changed", "rx_phy_mbps_changed", "audio_jitter_buffer_underflow",
    "pipewire_graph_error", "pipewire_xrun_error_increase",
}
INFORMATION_EVENTS = {
    "adapter_available", "adapter_changed", "counter_reset", "link_transition", "stream_reconnected",
    "vrlink_connection_active", "vrlink_connection_inactive", "process_memory_peak",
    "audio_jitter_buffer_initialized", "audio_stream_state", "pipewire_active_links_changed", "problem_attribution",
}
DESCRIPTIONS = {
    "tx_rate_drop": ("Adapter TX rate drop", "The measured transmit rate on the monitored adapter decreased."),
    "sustained_growth": ("Sustained memory growth", "The process memory measurements met the configured growth criteria."),
    "problem_attribution": ("SteamVR diagnostic counters", "SteamVR reported aggregated diagnostic values."),
    "audio_jitter_buffer_underflow": ("SteamVR audio buffer underflow", "SteamVR logged an audio jitter buffer underflow."),
    "audio_jitter_buffer_initialized": ("SteamVR audio buffer initialized", "SteamVR initialized its audio jitter buffer."),
    "audio_stream_state": ("SteamVR audio stream state changed", "SteamVR logged a state change in its PipeWire stream."),
    "pipewire_graph_error": ("System audio graph error", "PipeWire reported audio nodes or links in an error state."),
    "pipewire_xrun_error_increase": ("System audio XRUN/error increase",
                                     "The combined PipeWire XRUN and error counter increased for audio drivers."),
    "pipewire_active_links_changed": ("System audio links changed",
                                      "PipeWire reported a change in the set of active audio links."),
    "source_error": ("Diagnostic source error", "The collector reported an error while reading a diagnostic source."),
    "unexpected_video_frame_id": ("Unexpected video frame ID", "SteamVR reported a discontinuity in its video frame IDs."),
    "frame_time_discontinuity": ("Frame time discontinuity", "The frame indices advanced across a discontinuity in the runtime clock."),
    "legacy_history_regression": ("Legacy history regression", "This recording does not establish why the returned history moved backwards."),
    "compositor_restarted": ("Compositor restarted", "A new compositor process was detected."),
    "frame_index_reset": ("Frame index reset", "The compositor began reporting a new sequence of frame indices."),
}


def _count(data, key, legacy):
    value = data.get(key, data.get(legacy))
    return value if _number(value) and value >= 0 else None


def _frame_appearance(data):
    budget = data.get("budget_ms")
    gpu, client = data.get("gpu_ms"), data.get("client_interval_ms")
    if _number(budget) and budget > 0:
        candidates = []
        for value, threshold, kind, title, description in (
            (gpu, 1, "gpu", "GPU frame budget exceeded", "GPU render time exceeded one display refresh period."),
            (client, CLIENT_INTERVAL_THRESHOLD, "client", "Long client frame interval",
             "The interval between application frames exceeded 120% of the frame budget."),
        ):
            if _number(value) and value > threshold * budget:
                severity = "Critical" if value >= SEVERE_DURATION_BUDGETS * budget else "Warning"
                candidates.append(EventAppearance(kind, title, severity, description))
        if candidates:
            return max(candidates, key=lambda entry: SEVERITY_ORDER[entry.severity])
    if data.get("over_budget"):
        return EventAppearance("gpu", "Recorded GPU budget exceedance", "Unknown",
                               "The recording flagged an exceedance. Severity requires both render time and frame budget.")
    repetitions = max(_count(data, "previous_frame_scanouts", "dropped") or 0,
                      _count(data, "extra_presentations", "repeated") or 0)
    if repetitions:
        multiple = repetitions > 1
        return EventAppearance("repeat_many" if multiple else "repeat_one",
                               "Multiple additional presentations" if multiple else "Single additional presentation",
                               "Warning" if multiple else "Information",
                               "The compositor reported repeated presentation. Visible impact on the headset is unverified.")
    return EventAppearance("compositor", "Other compositor event", "Unknown",
                           "The compositor reported a timing or presentation anomaly.")


def classify_event(event: TimelineEvent) -> EventAppearance:
    """Choose one symbol while retaining all recorded properties for the tooltip."""
    data = event.data
    kind = data.get("kind") or event.event
    if event.event == "frame_anomaly":
        return _frame_appearance(data)
    if event.event == "frame_gap" and kind in CAPTURE_GAPS:
        missing = _count(data, "missing_indices", "missing_frames")
        return EventAppearance("gap", "Frame capture gap", "Warning" if missing else "Unknown",
                               "These indices were missing from the captured compositor history. "
                               "Their presentation status is unknown.")
    if event.event == "marker":
        return EventAppearance("marker", "Session marker", "Information", "A marker was added during the session.")
    severity = "Unknown"
    if kind in WARNING_EVENTS or (kind == "link_transition" and data.get("connected") is False):
        severity = "Warning"
    elif kind in INFORMATION_EVENTS or kind in {"compositor_restarted", "frame_index_reset"}:
        severity = "Information"
    title, description = DESCRIPTIONS.get(kind, (kind.replace("_", " ").capitalize(),
                                                "The diagnostic source reported this event."))
    symbol = {"frame_gap": "compositor", "network_event": "network", "memory_event": "memory"}.get(
        event.event, "driver")
    return EventAppearance(symbol, title, severity, description)


def _time(seconds: float, timing: str | None) -> str:
    return f"~{seconds:.1f}" if timing == "estimated_from_poll" else f"{seconds:.3f}"


def event_time(event: TimelineEvent) -> str:
    end = _time(event.end, event.timing)
    if event.start == event.end:
        return end
    return f"{_time(event.start, event.timing)}–{end}"


def event_tooltip(event: TimelineEvent, appearance: EventAppearance) -> str:
    data = event.data
    timing = {"observed_poll_only": " (observation time)", "estimated_from_poll": " (estimated)",
              "poll_interval": " (polling interval)"}.get(event.timing, "")
    lines = [appearance.title, f"{event_time(event)} s since session start{timing} · {appearance.severity}",
             appearance.description]

    def metric(label, value, unit="", digits=2):
        if _number(value):
            suffix = f" {unit}" if unit else ""
            lines.append(f"{label}: {value:.{digits}f}{suffix}")

    if event.event == "frame_anomaly":
        gpu, budget = data.get("gpu_ms"), data.get("budget_ms")
        metric("Frame index", data.get("frame_index"), digits=0)
        metric("GPU render time", gpu, "ms")
        metric("Frame budget", budget, "ms")
        if _number(gpu) and _number(budget) and 0 < budget < gpu:
            metric("Over budget by", gpu - budget, "ms")
            metric("GPU render time / budget", gpu / budget, "×")
        metric("Client frame interval", data.get("client_interval_ms"), "ms")
        metric("Compositor CPU submission", data.get("compositor_cpu_ms"), "ms")
        metric("Compositor GPU time", data.get("compositor_gpu_ms"), "ms")
        metric("Present call blocked for", data.get("present_block_ms"), "ms")
        for label, key, legacy in (
            ("Additional scanouts of the previous image", "previous_frame_scanouts", "dropped"),
            ("Extra presentations of this image", "extra_presentations", "repeated"),
            ("Mis-presentations", "mis_presentations", "mis_presented"),
        ):
            value = _count(data, key, legacy)
            if value:
                metric(label, value, digits=0)
        if data.get("reprojected"):
            lines.append("Reprojection evidence recorded")
        if data.get("motion_smoothing"):
            lines.append("Motion smoothing flagged")
        if appearance.severity == "Critical":
            lines.append(f"Critical timing spans at least {SEVERE_DURATION_BUDGETS} frame budgets. "
                         "Visible impact is unverified.")
    elif event.event == "frame_gap":
        metric("Uncaptured frame indices", _count(data, "missing_indices", "missing_frames"), digits=0)
    elif event.event == "network_event":
        metric("Adapter TX", data.get("tx_mbps"), "Mbit/s")
        metric("Previous adapter TX", data.get("previous_tx_mbps"), "Mbit/s")
        unit = {"signal_dbm_changed": "dBm", "tx_phy_mbps_changed": "Mbit/s",
                "rx_phy_mbps_changed": "Mbit/s"}.get(data.get("kind"), "")
        metric("Before", data.get("before"), unit)
        metric("After", data.get("after"), unit)
        if isinstance(data.get("connected"), bool):
            lines.append(f"Link: {'up' if data['connected'] else 'down'}")
    elif event.event == "pipewire_event":
        for label, key in (
            ("XRUN/error count increase", "count"), ("Compared audio drivers", "driver_nodes"),
            ("Audio nodes in error", "nodes"), ("Audio links in error", "links"),
            ("Activated audio links", "activated"), ("Deactivated audio links", "deactivated"),
        ):
            metric(label, data.get(key), digits=0)
    elif event.event == "memory_event":
        for label, key in (("Memory increase", "bytes"), ("Peak memory", "peak_bytes")):
            value = data.get(key)
            if _number(value):
                metric(label, value / 2**20, "MiB")
        metric("Process ID", data.get("pid"), digits=0)
    for label, key in (("Video frame ID", "frame_id"), ("Previous video frame ID", "previous_frame_id"),
                       ("Reset counter", "reset_counter"), ("Affected frames", "affected_frames")):
        metric(label, data.get(key), digits=0)
    metric("Measurement interval", data.get("duration_seconds"), "s")
    metric("Counter window", data.get("window_seconds"), "s")
    if data.get("kind") == "problem_attribution":
        lines.append(f"Report scope: {REPORT_SCOPES[report_scope(data)]}")
        metric("Reported frames", data.get("reported_frames"), digits=0)
        for section, label in (("counters", "Counter"), ("outcomes", "Outcome"), ("causes", "Cause")):
            for name, value in data.get(section, {}).items():
                metric(f"{label} {name}", value, digits=0)
    if data.get("kind") == "audio_stream_state":
        lines.append(f"Stream state: {data.get('stream_role', 'unknown')} → {data.get('state', 'unknown')}")
    return "\n".join(lines)
