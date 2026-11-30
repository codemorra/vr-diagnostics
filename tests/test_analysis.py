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
    frame = next(event for event in events if event.event == "frame_anomaly")
    assert (frame.start, frame.end, frame.data["gpu_ms"]) == (1.5, 1.5, 25)


def test_frame_statistics_separate_phases_and_plot_missing_samples(tmp_path):
    from math import isnan

    from vr_diagnostics.analysis import FRAME_KEYS

    session = Session(tmp_path, {}, sync_interval=300, started=(0, "2026-01-01T00:00:00+00:00"))

    def frames(at, phase, value):
        session.write("frames", {
            "phase": phase, "count": 1, "consecutive_frames": 1, "duration_seconds": 0.01,
            "previous_frame_scanouts": int(phase == "waiting"),
            "metrics": {"gpu_ms": {"count": 1, "sum": value, "min": value, "max": value,
                                   "bins": {int(value * 4): 1}, "max_offset_seconds": -0.2}},
            "start_offset_seconds": -0.25, "end_offset_seconds": -0.1,
        }, at=at)

    session.write("vr_phase", {"phase": "waiting"}, at=0)
    frames(1, "waiting", 56)
    session.write("vr_phase", {"phase": "active_application"}, at=2)
    frames(3, "active_application", 112.327)
    session.write("vr_phase", {"phase": "active_streaming"}, at=4)
    frames(5, "active_streaming", 36.6)
    session.write("gpu", {"available": True, "video_percent": 88}, at=5)
    session.write("gpu", {"available": False}, at=5.5)
    session.write("gpu", {"available": True, "video_percent": 77}, at=6)
    session.write("session_ended", {}, at=6)
    session.close()

    report = analyze(session.path)
    metric = FRAME_KEYS["gpu_ms"]
    assert report.metrics[metric].count == 2
    assert report.metrics[metric].maximum == 112.327
    assert report.phase_metrics["waiting"][metric].maximum == 56
    assert report.phase_counts["waiting"]["previous_frame_scanouts"] == 1
    assert report.phase_times["active_application"] == 2
    assert report.phase_times["active_streaming"] == 2
    series, _ = timeline(session.path, report)
    assert (2.8, 112.327) in series[metric]
    video = series["Combined video-engine utilization (%)"]
    assert video[0] == (5, 88) and video[-1] == (6, 77)
    assert isnan(video[1][1])


def test_legacy_session_preserves_peak_and_exposes_unverified_aggregates(tmp_path):
    session = Session(tmp_path, {"schema_version": 1}, sync_interval=300,
                      started=(0, "2026-01-01T00:00:00+00:00"))
    session.write("frames", {
        "count": 2, "duration_seconds": 0, "dropped": 5,
        "metrics": {"gpu_ms": {"count": 2, "sum": 113.327, "min": 1, "max": 112.327, "bins": {4: 1, 400: 1}}},
    }, at=1)
    spike = {"frame_index": 13669, "gpu_ms": 112.327, "dropped": 1, "timing_basis": "estimated_from_poll"}
    session.write("frame_anomaly", {**spike, "offset_seconds": -0.1}, at=1)
    session.write("frame_anomaly", {**spike, "offset_seconds": -0.2}, at=1.2)
    session.write("session_ended", {}, at=2)
    session.close()

    report = analyze(session.path)
    assert report.phase_counts["unknown"]["previous_frame_scanouts"] == 5
    assert report.events["frame_anomaly"] == 1
    assert report.biggest_frames[0][1]["gpu_ms"] == 112.327
    assert "aggregates may contain duplicates" in render_report(report)
    series, events = timeline(session.path, report)
    assert len(events) == 1
    assert series["OpenVR total render GPU time (ms)"] == [(0.9, 112.327)]


def test_timeline_keeps_overlapping_events_and_matches_network_measurements(tmp_path):
    session = Session(tmp_path, {}, sync_interval=300, started=(0, "2026-01-01T00:00:00+00:00"))
    sample = {"adapter_type": "wireless", "valid": True, "duration_seconds": 1,
              "tx_bytes": 100000, "rx_bytes": 100000, "rx_mbps": 1}
    session.write("network", {**sample, "tx_mbps": 93}, at=1)
    session.write("network", {**sample, "tx_mbps": 37}, at=2)
    session.write("network_event", {"kind": "tx_rate_drop", "duration_seconds": 1}, at=2)
    session.write("network_event", {"kind": "tx_rate_drop", "duration_seconds": 1}, at=3)
    for frame_index in (11, 12):
        session.write("frame_anomaly", {"frame_index": frame_index, "previous_frame_scanouts": 1}, at=2)
    session.close()

    _, events = timeline(session.path, analyze(session.path), limit=1)
    overlap = [event for event in events if event.end == 2]
    assert [event.data["frame_index"] for event in overlap if event.event == "frame_anomaly"] == [11, 12]
    assert overlap[0].data["tx_mbps"] == 37
    assert overlap[0].data["previous_tx_mbps"] == 93
    assert "tx_mbps" not in events[-1].data
    assert "previous_tx_mbps" not in events[-1].data


def test_system_audio_events_keep_polling_interval_and_separate_source(tmp_path):
    from vr_diagnostics.event_display import classify_event, event_tooltip

    session = Session(tmp_path, {}, sync_interval=300, started=(0, "2026-01-01T00:00:00+00:00"))
    session.write("pipewire_audio", {"available": True, "counter_status": "sampled"}, at=2)
    session.write("pipewire_event", {
        "kind": "pipewire_xrun_error_increase", "count": 4, "driver_nodes": 1, "duration_seconds": 5,
    }, at=7)
    session.write("pipewire_audio", {"available": False}, at=12)
    session.close()

    report = analyze(session.path)
    assert report.sources["pipewire_audio"] == {True, False}
    assert report.events["pipewire_xrun_error_increase"] == 1
    _, events = timeline(session.path, report)
    event, = events
    assert (event.start, event.end, event.timing) == (2, 7, "poll_interval")
    appearance = classify_event(event)
    assert appearance.severity == "Warning"
    tooltip = event_tooltip(event, appearance)
    assert "System audio" in tooltip
    assert "polling interval" in tooltip
    assert "XRUN/error count increase: 4" in tooltip


def test_attribution_statistics_and_plots_preserve_scope_missing_values_and_time(tmp_path):
    from vr_diagnostics.diagnostics import FRAME_REPEATS, RESET_REQUESTS, attribution_label

    start = datetime(2026, 1, 1, tzinfo=UTC)
    session = Session(tmp_path, {}, sync_interval=300, started=(0, start.isoformat()))

    def write(event, at, data):
        session.write(event, data, at=at, timestamp=(start + timedelta(seconds=at)).isoformat())

    def attribution(at, logged, causes, *, scope="reported_window", duration=None):
        data = {"kind": "problem_attribution", "report_scope": scope, "causes": causes}
        if logged is not None:
            data["source_timestamp"] = (start + timedelta(seconds=logged)).isoformat()
        if duration is not None:
            data["window_seconds"] = duration
        write("steamvr_event", at, data)

    attribution(4, 3, {"Clipped": 8}, duration=5)
    attribution(16, 15, {"AudioClientDrop": 0, "Overlap": 3}, duration=5)
    attribution(18, 17, {"Overlap": 2}, duration=5)
    attribution(21, 20, {"AudioClientDrop": 4}, duration=5)
    attribution(22, 21, {"AudioClientDrop": 6}, scope="unknown_window")
    attribution(25, 24, {"AudioClientDrop": 80}, scope="steamvr_session_total")
    attribution(32, None, {"UnreadTimestamp": 1}, duration=5)
    write("steamvr_event", 26, {"kind": "stream_reset", "reason": "reset_request",
                                "source_timestamp": (start + timedelta(seconds=25)).isoformat()})
    write("frames", 23, {"duration_seconds": 1, "consecutive_frames": 3, "previous_frame_scanouts": 2, "metrics": {}})
    write("frame_anomaly", 19, {"frame_index": 35, "offset_seconds": 0, "previous_frame_scanouts": 2})
    write("session_ended", 35, {})
    session.close()

    report = analyze(session.path)
    key = ("AudioClientDrop", "cause", "reported_window")
    stats = report.attribution[key]
    assert (stats.reports, stats.total, stats.maximum, stats.mean, stats.per_minute) == (2, 4, 4, 2, 24)
    assert stats.positive_windows == {20: 1}
    for name in ("Overlap", "Clipped", "UnreadTimestamp"):
        assert report.attribution[(name, "cause", "reported_window")].per_minute is None
    assert report.attribution[("AudioClientDrop", "cause", "unknown_window")].total == 6
    assert report.attribution[("AudioClientDrop", "cause", "steamvr_session_total")].per_minute is None
    assert report.correlations["SteamVR AudioClientDrop reported window"] == 1

    series, markers = timeline(session.path, report)
    assert series[attribution_label(key)] == [(15, 0), (20, 4)]
    assert series[FRAME_REPEATS] == [(23, 2)]
    assert series[RESET_REQUESTS] == [(25, 1)]
    visible_reports = [marker for marker in markers if marker.data.get("kind") == "problem_attribution"]
    assert len(visible_reports) == 1
    assert (visible_reports[0].start, visible_reports[0].end) == (15, 20)


def test_older_attribution_recordings_keep_their_counters_and_missing_audio_sources(tmp_path):
    from vr_diagnostics.diagnostics import attribution_label

    session = Session(tmp_path, {"schema_version": 2}, sync_interval=300, started=(0, "2026-01-01T00:00:00+00:00"))
    session.write("steamvr_event", {"kind": "problem_attribution", "counters": {"NetworkSlow": 3}}, at=1)
    session.close()

    report = analyze(session.path)
    key = ("NetworkSlow", "counter", "legacy")
    assert report.attribution[key].mean == 3
    assert report.attribution[key].per_minute is None
    assert "PipeWire system audio not recorded" in render_report(report)
    assert timeline(session.path, report)[0][attribution_label(key)] == [(1, 3)]
