import pytest

from vr_diagnostics.analysis import TimelineEvent
from vr_diagnostics.event_display import classify_event, event_tooltip


@pytest.mark.parametrize(("event", "data", "kind", "severity"), [
    ("frame_anomaly", {"previous_frame_scanouts": 1}, "repeat_one", "Information"),
    ("frame_anomaly", {"dropped": 2}, "repeat_many", "Warning"),
    ("frame_anomaly", {"previous_frame_scanouts": 1, "extra_presentations": 1}, "repeat_one", "Information"),
    ("frame_anomaly", {"gpu_ms": 9, "budget_ms": 8.33}, "gpu", "Warning"),
    ("frame_anomaly", {"gpu_ms": 112.3, "budget_ms": 8.33}, "gpu", "Critical"),
    ("frame_anomaly", {"client_interval_ms": 13, "budget_ms": 8.33}, "client", "Warning"),
    ("frame_anomaly", {"client_interval_ms": 40, "gpu_ms": 9, "budget_ms": 8.33}, "client", "Critical"),
    ("frame_anomaly", {"over_budget": True}, "gpu", "Unknown"),
    ("frame_gap", {"kind": "capture_gap", "missing_indices": 3}, "gap", "Warning"),
    ("frame_gap", {"kind": "legacy_index_discontinuity", "missing_frames": None}, "gap", "Unknown"),
    ("frame_anomaly", {"reprojected": True}, "compositor", "Unknown"),
    ("network_event", {"kind": "tx_rate_drop"}, "network", "Warning"),
    ("marker", {}, "marker", "Information"),
])
def test_classification_uses_frame_budget_and_direct_evidence(event, data, kind, severity):
    appearance = classify_event(TimelineEvent(12, 12, event, data))
    assert (appearance.kind, appearance.severity) == (kind, severity)


def test_timing_tooltip_preserves_measurements_and_missing_values():
    peak = TimelineEvent(119.1, 119.1, "frame_anomaly", {
        "gpu_ms": 112.3, "budget_ms": 8.33, "previous_frame_scanouts": 1, "frame_index": 123,
    }, "estimated_from_poll")
    text = event_tooltip(peak, classify_event(peak))
    for value in ("~119.1 s", "estimated", "112.30 ms", "8.33 ms", "103.97 ms", "previous image: 1"):
        assert value in text
    assert "Client frame interval" not in text

    legacy = TimelineEvent(12.45, 12.45, "frame_anomaly", {"dropped": 1})
    text = event_tooltip(legacy, classify_event(legacy))
    assert "Visible impact on the headset is unverified" in text
    assert "12.450 s since session start" in text
    assert "Frame budget" not in text

    network = TimelineEvent(41, 42.5, "network_event", {"kind": "tx_rate_drop", "tx_mbps": 93})
    assert "Adapter TX: 93.00 Mbit/s" in event_tooltip(network, classify_event(network))
    assert "Previous adapter TX" not in event_tooltip(network, classify_event(network))
