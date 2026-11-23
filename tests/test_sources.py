from ctypes import sizeof
import json

import openvr
import pytest

from vr_diagnostics.config import Settings
from vr_diagnostics.sources.gpu import GPU, drm_process
from vr_diagnostics.sources.logs import SteamLogs, Tail, parse_steam_log
from vr_diagnostics.sources.network import Network
from vr_diagnostics.sources.steamvr import FrameHistory, Installation


def make_adapter(root, name, index):
    path = root / name
    for directory in ("device", "statistics"):
        (path / directory).mkdir(parents=True)
    for key, value in (("ifindex", str(index)), ("carrier", "1"), ("type", "1"),
                       ("statistics/tx_bytes", "100"), ("statistics/rx_bytes", "200")):
        (path / key).write_text(value)
    return path


def test_network_rate_uses_duration_and_resets_baseline(tmp_path):
    path = make_adapter(tmp_path, "eth-test", 1)
    network = Network(Settings(), tmp_path)
    assert network.sample(1)[0][1]["valid"] is False
    (path / "statistics/tx_bytes").write_text("2000100")
    output = network.sample(3)
    assert output[0][1]["tx_mbps"] == 8
    assert output[0][1]["duration_seconds"] == 2
    assert "eth-test" not in json.dumps(output)

    (path / "statistics/tx_bytes").write_text("10")
    assert network.sample(4)[1][1]["kind"] == "counter_reset"
    path.rename(tmp_path / "eth-renamed")
    assert network.sample(5)[1][1]["kind"] == "adapter_changed"

    configured = Network(Settings(network_adapter="missing"), tmp_path)
    assert configured.sample(6)[0][1]["available"] is False


def test_tail_skips_old_lines_and_handles_append_rotation_and_truncation(tmp_path):
    path = tmp_path / "vrserver.txt"
    path.write_text("old\nalready par")
    tail = Tail(path)
    try:
        with path.open("a") as stream:
            stream.write("tial\nnew\nincomplete")
        assert tail.read() == ["new"]
        with path.open("a") as stream:
            stream.write("\n")
        path.rename(tmp_path / "previous.txt")
        path.write_text("rotated\n")
        assert tail.read() == ["incomplete", "rotated"]
        path.write_text("same inode but different content\n")
        assert tail.read() == ["same inode but different content"]
    finally:
        tail.close()


def test_steam_log_deduplicates_across_sources_and_excludes_private_data(tmp_path, monkeypatch):
    from vr_diagnostics.sources import logs

    monkeypatch.setattr(logs, "discover", lambda override: Installation(None, tmp_path, None))
    line = "2026-01-01T02:00:00+02:00 stream reset wgpReset:5, client at 192.0.2.1\n"
    source = SteamLogs("")
    try:
        (tmp_path / "vrserver.txt").write_text(line * 2)
        (tmp_path / "driver_vrlink.txt").write_text(line * 2)
        events = [data for event, data in source.sample(10) if event == "steamvr_event"]
        assert len(events) == 2
        assert events[0]["source_timestamp"] == "2026-01-01T00:00:00+00:00"
        assert events[0]["reset_counter"] == 5
        assert "192.0.2.1" not in json.dumps(events)
    finally:
        source.close()

    report = parse_steam_log("ProblemAttribution over 500 ms: ClientRxLoss=3 NetworkSlow: 2", "driver_vrlink")
    assert report["counters"] == {"ClientRxLoss": 3, "NetworkSlow": 2}
    assert report["window_seconds"] == 0.5


def frame(index, stamp, gpu=5, flags=0):
    item = openvr.Compositor_FrameTiming(sizeof(openvr.Compositor_FrameTiming))
    item.m_nFrameIndex = index
    item.m_flSystemTimeInSeconds = stamp
    item.m_flTotalRenderGpuMs = gpu
    item.m_nReprojectionFlags = flags
    return item


def test_compositor_deduplicates_history_reports_gaps_and_tracks_frame_details():
    history = FrameHistory()
    a, b, c = frame(10, 1), frame(11, 1.01, 12, 4), frame(14, 1.04, 5, 1)
    assert history.consume([a], 50, 10)[0][1]["available"] is False
    result = history.consume([a, b, c], 50.1, 10)
    assert [name for name, _ in result] == ["frame_status", "frame_anomaly", "frame_gap", "frame_anomaly"]
    assert result[1][1]["over_budget"] and not result[1][1]["reprojected"]
    assert result[2][1]["missing_frames"] == 2
    assert result[3][1]["reprojected"]
    assert history.consume([a, b, c], 50.2, 10) == []
    summary = history.flush(50.3)[0][1]
    assert summary["count"] == 2
    assert summary["metrics"]["gpu_ms"]["max"] == 12
    assert summary["duration_seconds"] == pytest.approx(0.01)


def test_drm_process_parses_resident_vram_and_deduplicates_fds(tmp_path):
    fdinfo = tmp_path / "42/fdinfo"
    fdinfo.mkdir(parents=True)
    device = GPU("card1", tmp_path / "0000:01:00.0", "0x1002", None, "amdgpu")
    text = (
        "drm-pdev:\t0000:01:00.0\n"
        "drm-client-id:\t1\n"
        "drm-resident-vram:\t5 MiB\n"
        "drm-memory-vram:\t5 MiB\n"
        "drm-engine-enc:\t2000 ns\n"
    )
    for fd in ("1", "2"):
        (fdinfo / fd).write_text(text)
    assert drm_process(42, device, tmp_path) == {"vram_bytes": 5 * 2**20, "counters": {"1/enc": 2000}}
