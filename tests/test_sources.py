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
    assert [name for name, _ in result] == ["frame_status", "frame_gap"]
    assert result[1][1]["missing_frames"] == 2
    assert history.consume([a, b, c], 50.2, 10) == []
    (_, summary), (_, spike), (_, reprojection) = history.flush(50.3)
    assert spike["over_budget"] and not spike["reprojected"]
    assert reprojection["reprojected"]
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



def test_dense_frame_anomalies_keep_counts_and_peaks():
    history = FrameHistory()
    history.consume([frame(0, 1)], 60, 10)
    more = [frame(index, 1 + index / 120, gpu=30 if index == 8 else 11) for index in range(1, 41)]
    history.consume(more, 60.34, 10)
    results = history.flush(60.5)
    _, data = results[0]
    assert data["flagged_frames"] == 40
    assert data["detailed_frames"] == 6
    assert 8 in {sample["frame_index"] for _, sample in results[1:]}


def test_steam_link_automatic_mode_skips_saved_manual_values(monkeypatch):
    from types import SimpleNamespace

    from vr_diagnostics.sources.steamvr import runtime_details

    system = SimpleNamespace(
        isTrackedDeviceConnected=lambda _index: True,
        getStringTrackedDeviceProperty=lambda *_: "Runtime Headset",
        getFloatTrackedDeviceProperty=lambda *_: 90,
        getRecommendedRenderTargetSize=lambda: [1000, 1100],
    )
    monkeypatch.setattr(openvr, "VRDriverManager", lambda: SimpleNamespace(
        getDriverCount=lambda: 1, getDriverName=lambda _: "vrlink",
    ))

    def unexpected_manual_setting(*args):
        pytest.fail(f"Automatic mode accessed a saved manual value: {args}")

    monkeypatch.setattr(openvr, "VRSettings", lambda: SimpleNamespace(
        getBool=lambda *_: 1, getInt32=unexpected_manual_setting,
    ))
    details = runtime_details(system)
    assert details["runtime_reported_headset_model"] == "Runtime Headset"
    assert details["hardware_headset_model"] is None
    assert details["streaming"]["bitrate_mode"] == "automatic"
    assert details["streaming"]["configured_target_mbps"] is None
    assert details["streaming"]["configured_encoded_width"] is None


def test_process_growth_is_measured_without_recording_paths(monkeypatch):
    from types import SimpleNamespace

    from vr_diagnostics.sources import memory

    mib = 2**20
    monkeypatch.setattr(memory.psutil, "virtual_memory", lambda: SimpleNamespace(total=10*mib, available=8*mib))
    monkeypatch.setattr(memory.psutil, "swap_memory", lambda: SimpleNamespace(total=0, used=0))
    process = SimpleNamespace(
        pid=987654, exe=lambda: "/home/private/bin/vr_app", is_running=lambda: True,
        memory_full_info=lambda: SimpleNamespace(uss=mib),
    )
    monkeypatch.setattr(memory.psutil, "process_iter", lambda *_args, **_kwargs: [process])
    source = memory.Memory(
        Settings(memory_growth_mib=1, memory_growth_percent=10, memory_growth_seconds=3),
        SimpleNamespace(device=lambda: None), lambda: process.pid,
    )
    for index in range(4):
        process.info = {"name": "vr_app", "create_time": 123, "memory_info": SimpleNamespace(rss=(1+index)*mib)}
        rows = source.sample(index)
    assert rows[0][1]["processes"][0]["role"] == "vr_application"
    assert "/home/private" not in json.dumps(rows)
    assert rows[1][1] == {"kind": "sustained_growth", "metric": "rss_bytes", "pid": process.pid,
                          "bytes": 3*mib, "duration_seconds": 3}


def test_vulkan_metadata_matches_pci_model_without_recording_full_output(monkeypatch):
    from vr_diagnostics.sources import gpu

    summary = """Devices:
GPU0:
    vendorID = 0x1002
    deviceID = 0x1234
    deviceName = Example GPU
    driverName = radv
    driverInfo = Mesa 26.3.1
    driverPath = /home/private/example.so
GPU1:
    vendorID = 0x8086
    deviceID = 0x4321
    deviceName = Another GPU
    driverInfo = /home/private/example.so
"""
    monkeypatch.setattr(gpu, "command", lambda *_args, **_kwargs: summary)
    devices = gpu.vulkan_devices()
    assert devices[("0x1002", "0x1234")]["vulkan_driver_info"] == "Mesa 26.3.1"
    assert "vulkan_driver_info" not in devices[("0x8086", "0x4321")]


@pytest.mark.parametrize(("branch", "channel"), [("public", "stable"), ("beta", "beta"), ("private", None)])
def test_manifest_uses_mounted_branch_and_rejects_build_newer_than_process(tmp_path, branch, channel):
    manifest = tmp_path / "appmanifest.acf"
    manifest.write_text(
        '"AppState" {\n'
        '  "buildid" "12345"\n'
        '  "LastUpdated" "75"\n'
        '  "UserConfig" { "BetaKey" "unmounted" }\n'
        f'  "MountedConfig" {{ "BetaKey" "{branch}" }}\n'
        '}\n'
    )
    installation = Installation(None, None, manifest)
    assert installation.metadata(100) == {"build_id": "12345", "channel": channel}
    assert installation.metadata(70) == {"build_id": None, "channel": None}
