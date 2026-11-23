from datetime import UTC, datetime, timedelta

import pytest

from vr_diagnostics.analysis import Distribution, analyze, timeline
from vr_diagnostics.presentation import render_compare, render_report
from vr_diagnostics.session import Session


def test_unweighted_interpolation_and_time_weighted_percentiles():
    series = Distribution()
    for value in (10, 20, 30, 40):
        series.add(value)
    assert series.percentiles() == pytest.approx([25, 38.5, 39.7])
    network = Distribution(weighted=True)
    network.add(20, 4)
    network.add(100, 1)
    assert network.mean == 36
    assert network.percentiles() == [20, 100, 100]


def test_report_correlates_explicit_windows_and_ignores_late_source_observation(tmp_path):
    start = datetime(2026, 1, 1, tzinfo=UTC)
    session = Session(tmp_path, {"steamvr": {"version": "2.0", "refresh_hz": 90}}, sync_interval=300,
                      started=(0, start.isoformat()))

    def event(kind, at, data):
        session.write(kind, data, at=at, timestamp=(start + timedelta(seconds=at)).isoformat())

    event("network", 3, {"valid": True, "adapter_type": "wireless", "duration_seconds": 2,
                        "tx_mbps": 20, "rx_mbps": 5, "tx_bytes": 5000000, "rx_bytes": 1250000})
    event("network_event", 3, {"kind": "tx_rate_drop", "duration_seconds": 2})
    event("gpu", 1, {"available": True, "video_percent": 99})
    event("gpu", 2, {"available": True, "video_percent": 2})
    event("frame_anomaly", 2, {"frame_index": 42, "offset_seconds": -0.5, "gpu_ms": 25, "over_budget": True})
    event("steamvr_event", 10, {"kind": "stream_reset",
                                "source_timestamp": (start + timedelta(seconds=1.4)).isoformat()})
    event("steamvr_event", 10, {"kind": "stream_disconnected", "source_timestamp": None})
    event("session_ended", 11, {})
    session.close()
    report = analyze(session.path)

    assert report.finished
    assert report.metrics["Adapter TX (Mbps)"].mean == 20
    assert report.network_bands["tx"]["10–50"] == 2
    assert report.correlations == {"stream_reset": 1, "tx_rate_drop": 1, "high_video_utilization": 1}
    assert report.biggest_frames[0][0] == 1.5
    assert "Temporal overlaps" in render_report(report)
    assert "Mean differences" in render_compare(report, report)
    series, events = timeline(session.path, report)
    assert series["Adapter TX (Mbps)"] == [(3, 20)]
    assert (1.5, 1.5, "Frame: GPU over budget", "frame_anomaly") in events
