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
    assert result[1][1]["missing_indices"] == 2
    assert history.consume([a, b, c], 50.2, 10) == []
    (_, summary), (_, spike), (_, reprojection) = history.flush(50.3)
    assert spike["over_budget"] and not spike["reprojected"]
    assert reprojection["reprojected"]
    assert summary["count"] == 2
    assert summary["metrics"]["gpu_ms"]["max"] == 12
    assert summary["metrics"]["gpu_ms"]["latest"] == 5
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

    startup = memory.Memory(
        Settings(memory_interval=2, memory_growth_mib=1, memory_growth_percent=10, memory_growth_seconds=12),
        SimpleNamespace(device=lambda: None), lambda: process.pid,
    )
    diagnostics = []
    for index, value in enumerate((1, 4, 8, 12, 12, 12, 12, 12, 12, 2)):
        process.info["memory_info"] = SimpleNamespace(rss=value*mib)
        diagnostics.extend(item for kind, item in startup.sample(index*2) if kind == "memory_event")
    assert [item["kind"] for item in diagnostics] == ["process_memory_peak"]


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


def test_replayed_or_shorter_history_cannot_count_frames_again():
    history = FrameHistory()
    baseline = frame(13667, 10)
    first = frame(13669, 10.02, 56)
    second = frame(13694, 10.24, 112.327)
    stamp = 100.0
    history.consume([baseline], stamp, 8.33)
    history.consume([baseline, first, second], stamp + .24, 8.33)
    assert history.consume([baseline, first], stamp + .28, 8.33) == []
    assert history.consume([first, frame(13694, 10.245, 112.327)], stamp + .30, 8.33) == []
    assert history.consume([openvr.Compositor_FrameTiming()], stamp + .35, 8.33)
    assert history.consume([baseline, first, second], stamp + .40, 8.33) == []
    rows = history.consume([first, second, frame(13695, 10.25, 50)], stamp + .45, 8.33)
    rows += history.flush(stamp + .48)
    assert [data["frame_index"] for event, data in rows if event == "frame_anomaly"] == [13695]


def test_scanouts_reprojection_and_index_gaps_have_separate_counters():
    history = FrameHistory()
    history.consume([frame(20, 1)], 5, 10)
    item = frame(22, 1.02, 56, openvr.VRCompositor_ReprojectionAsync)
    item.m_nNumDroppedFrames = 2
    item.m_nNumFramePresents = 1
    item.m_nNumMisPresented = 1
    rows = history.consume([item], 5.02, 10) + history.flush(5.03)
    by_event = dict(rows)
    assert by_event["frame_gap"]["missing_indices"] == 1
    assert by_event["frame_gap"]["kind"] == "capture_gap"
    assert by_event["frames"]["count"] == 1
    assert by_event["frames"]["previous_frame_scanouts"] == 2
    assert by_event["frames"]["mis_presentations"] == 1
    assert by_event["frames"]["reprojection"] == 0
    assert by_event["frames"]["flagged_frames"] == 1
    assert by_event["frame_anomaly"]["over_budget"] is True
    assert not by_event["frame_anomaly"]["reprojected"]


def test_frame_clock_discontinuity_keeps_forward_indices_and_avoids_cadence():
    history = FrameHistory()
    history.consume([frame(502, 100)], 500, 10)
    history.consume([frame(503, 100.01)], 500.02, 10)
    rows = history.consume([frame(504, 1, 112.327)], 500.04, 10)
    assert [data["kind"] for event, data in rows if event == "frame_gap"] == ["frame_time_discontinuity"]
    invalid = frame(505, float("nan"), 36)
    rows.extend(history.consume([invalid], 500.05, 10))
    rows.extend(history.flush(500.1))
    anomalies = [data for event, data in rows if event == "frame_anomaly"]
    assert [entry["frame_index"] for entry in anomalies] == [504, 505]
    assert [entry["timing_basis"] for entry in anomalies] == ["observed_poll_only"] * 2
    assert all(frame["duration_seconds"] == 0 for event, frame in rows if event == "frames" and frame["count"] == 2)
    assert history.restart(500.2)[0][1]["kind"] == "compositor_restarted"
    history.consume([frame(503, 1)], 500.3, 10)
    history.consume([frame(504, 1.01, 56)], 500.32, 10)
    assert history.flush(500.4)[1][1]["frame_epoch"] == 1


def test_frame_counter_wrap_and_confirmed_index_reset_are_distinct():
    history = FrameHistory()
    history.consume([frame(2**32 - 1, 50)], 100, 10)
    assert not any(event == "frame_gap" for event, _ in history.consume([frame(0, 50.01)], 100.01, 10))
    history = FrameHistory()
    history.consume([frame(1000, 50)], 100, 10)
    for index in (1, 2, 3):
        rows = history.consume([frame(index, 1 + index / 100), frame(index + 1, 1.02 + index / 100)],
                               100 + index / 10, 10)
    assert [data["kind"] for event, data in rows if event == "frame_gap"] == ["frame_index_reset"]


def test_runtime_phases_use_application_or_confirmed_connection(monkeypatch):
    from vr_diagnostics.sources import steamvr

    connection = None
    monkeypatch.setattr(steamvr, "discover", lambda override: Installation(None, None, None))
    source = steamvr.SteamVR("", lambda: connection)
    assert source._update_phase(1)[0][1]["phase"] == "unavailable"
    source.compositor = object()
    source.details = {"headset_connected": True}
    source.connected_before = True
    assert source._update_phase(2)[0][1]["phase"] == "waiting"
    source.history.state = "collecting"
    assert source._update_phase(3)[0][1]["phase"] == "compositor_only"
    source.scene_state = openvr.EVRSceneApplicationState_Running
    source.scene_pid = 42
    assert source._update_phase(4)[0][1]["phase"] == "active_application"
    connection = (4.5, True)
    assert source._update_phase(5)[0][1]["phase"] == "active_streaming"
    assert source._phase_at(3.5) == "compositor_only"
    source.details["headset_connected"] = False
    assert source._update_phase(6)[0][1]["phase"] == "interrupted"
    source.details["headset_connected"] = True
    assert source._update_phase(7)[0][1]["phase"] == "active_application"


def test_steam_logs_merge_near_matching_copies_one_to_one(tmp_path, monkeypatch):
    from vr_diagnostics.sources import logs

    monkeypatch.setattr(logs, "discover", lambda override: Installation(None, tmp_path, None))
    source = SteamLogs("")
    try:
        def log(stamp, frame_id):
            return (f"2026-11-23T14:18:14.{stamp}+00:00 "
                    f"Reset video stream because frame ID was not what we expected. wgp id ({frame_id}) - last id (10974)\n")

        (tmp_path / "vrserver.txt").write_text(log("157731", 1) + log("162000", 1))
        (tmp_path / "driver_vrlink.txt").write_text(log("157687", 1) + log("158777", 2) +
                                                  "2026-11-23T14:18:14.170000+00:00 [Info] - Connection active at 1960.140893\n")
        rows = [data for event, data in source.sample(10) if event == "steamvr_event"]
        assert [data["frame_id"] for data in rows if "frame_id" in data] == [1, 1, 2]
        assert rows[0]["sources"] == ["driver_vrlink", "vrserver"]
        assert source.connection == (10, True)
    finally:
        source.close()


def test_gpu_uses_selected_device_and_keeps_combined_vcn_separate(tmp_path, monkeypatch):
    from vr_diagnostics.sources import gpu

    devices = []
    for index, address in enumerate(("0000:01:00.0", "0000:02:00.0")):
        device = tmp_path / address
        (device / "hwmon/hwmon0").mkdir(parents=True)
        for name, value in {"gpu_busy_percent": str(10 + index), "vcn_busy_percent": "80",
                            "mem_info_vram_total": str(1024 * (index + 1)),
                            "mem_info_vram_used": "128", "pp_dpm_sclk": "0: 400Mhz\n1: 800Mhz *",
                            "hwmon/hwmon0/power1_average": "65000000"}.items():
            (device / name).write_text(value)
        devices.append(GPU(f"card{index}", device, "0x1002", "0x1234", "amdgpu"))
    monkeypatch.setattr(gpu, "gpus", lambda: devices)
    monkeypatch.setattr(gpu, "vulkan_devices", lambda: {})
    _, data = gpu.Graphics("0000:01:00.0").sample(1)[0]
    assert data["device"]["drm_card"] == "card0"
    assert data["gpu_percent"] == 10 and data["video_percent"] == 80
    assert data["gpu_clock_mhz"] == 800 and data["power_w"] == 65
    assert data["vram_available_bytes"] == 896
    assert data["metric_sources"]["video_percent"].endswith("(combined VCN %)")
    assert "encode_percent" not in data and "decode_percent" not in data
    (devices[1].device / "vcn_busy_percent").write_text("199")
    _, auto = gpu.Graphics("").sample(1)[0]
    assert auto["device"]["drm_card"] == "card1"
    assert "video_percent" not in auto


def test_steam_link_reads_changed_settings_with_no_headset(monkeypatch):
    from types import SimpleNamespace

    from vr_diagnostics.sources.steamvr import runtime_details

    values = {"automaticBandwidth": 0, "targetBandwidth": 30,
              "automaticStreamFormatWidth": 0, "streamFormatWidth": 1216}
    system = SimpleNamespace(isTrackedDeviceConnected=lambda _index: False)
    monkeypatch.setattr(openvr, "VRDriverManager", lambda: SimpleNamespace(
        getDriverCount=lambda: 1, getDriverName=lambda _: "vrlink",
    ))
    monkeypatch.setattr(openvr, "VRSettings", lambda: SimpleNamespace(
        getBool=lambda _, key: values[key], getInt32=lambda _, key: values[key],
    ))
    manual = runtime_details(system)
    assert manual["headset_connected"] is False
    assert manual["streaming"]["bitrate_mode"] == "manual"
    assert manual["streaming"]["configured_target_mbps"] == 30
    assert manual["streaming"]["configured_encoded_width"] == 1216
    values["automaticBandwidth"] = values["automaticStreamFormatWidth"] = 1
    auto = runtime_details(system)["streaming"]
    assert auto["bitrate_mode"] == "automatic"
    assert auto["configured_target_mbps"] is None
    assert auto["configured_encoded_width"] is None


def test_problem_attribution_parses_report_scopes_and_counter_syntax():
    report = parse_steam_log(
        "2026-01-01T02:00:00+02:00 [Info] - vrlink: [ProblemAttribution last 15 seconds] "
        "NetworkSlow 2 AudioClientDrop (0) NewCategory=7 Other_Category: 8 "
        "Missing Invalid=bad Negative=-1 Decimal=2.5 TooLarge=1234567890123 Address=192.0.2.1",
        "driver_vrlink",
    )
    assert report["source_timestamp"] == "2026-01-01T00:00:00+00:00"
    assert report["report_scope"] == "reported_window"
    assert report["window_seconds"] == 15
    assert report["counters"] == {"NetworkSlow": 2, "AudioClientDrop": 0, "NewCategory": 7, "Other_Category": 8}

    total = parse_steam_log("[ProblemAttribution session total]   NotEncoded (40) with: AppSlow 33", "vrserver")
    assert total["report_scope"] == "steamvr_session_total"
    assert "window_seconds" not in total
    assert total["outcome_details"] == {"NotEncoded": {"count": 40, "causes": {"AppSlow": 33}}}

    no_problems = parse_steam_log("[ProblemAttribution] 0 frames, no problems", "vrserver")
    assert no_problems["reported_frames"] == 0
    assert no_problems["reported_no_problems"]
    assert no_problems["report_scope"] == "unknown_window"
    assert "counters" not in no_problems
    assert parse_steam_log("[ProblemAttribution] Missing", "vrserver")["counters"] == {}
    assert parse_steam_log("Unrelated diagnostic NetworkSlow: 5", "vrserver") is None


def test_steam_logs_assemble_reports_across_polls_and_handle_rotation(tmp_path, monkeypatch):
    from vr_diagnostics.sources import logs

    monkeypatch.setattr(logs, "discover", lambda override: Installation(None, tmp_path, None))
    server, driver = (tmp_path / f"{name}.txt" for name in ("vrserver", "driver_vrlink"))
    source = SteamLogs("")

    def line(seconds, suffix, mirror=False):
        prefix = "vrlink: " if mirror else ""
        return f"Thu Jan  1 2026 00:00:{seconds} [Info] - {prefix}[ProblemAttribution] {suffix}\n"

    def reports(entries):
        return [data for event, data in entries if event == "steamvr_event"]

    try:
        server.write_text(line("01.000100", "1347 frames, outcomes: NotEncoded 40"))
        assert reports(source.sample(2)) == []
        with server.open("a") as stream:
            stream.write(line("01.000200", "causes: StreamReset 1 NetworkSlow 137 AudioClientDrop 1"))
            stream.write(line("01.000300", "NotEncoded (40) with: NetworkSlow 5"))
        driver.write_text(
            line("01.000150", "1347 frames, outcomes: NotEncoded 40", mirror=True)
            + line("01.000250", "causes: StreamReset 1 NetworkSlow 137 AudioClientDrop 1", mirror=True)
            + line("01.000350", "NotEncoded (40) with: NetworkSlow 5", mirror=True)
        )
        assert reports(source.sample(3)) == []

        driver.rename(tmp_path / "driver_vrlink.previous.txt")
        driver.write_text(line("03.000100", "0 frames, no problems"))
        entries = source.sample(4) + source.finish(4.1)
        report, restarted = reports(entries)
        assert report["kind"] == "problem_attribution"
        assert report["sources"] == ["driver_vrlink", "vrserver"]
        assert report["outcomes"] == {"NotEncoded": 40}
        assert report["causes"] == {"StreamReset": 1, "NetworkSlow": 137, "AudioClientDrop": 1}
        assert report["outcome_details"] == {"NotEncoded": {"count": 40, "causes": {"NetworkSlow": 5}}}
        assert restarted["reported_frames"] == 0
        assert restarted["source"] == "driver_vrlink"
        assert source.finish(4.2) == []
    finally:
        source.close()


def test_steam_audio_diagnostics_expose_only_structured_fields():
    underflow = parse_steam_log(
        "[Info] - vrlink: CAudioJitterBuffer underflow 1024 65", "vrserver"
    )
    assert underflow["kind"] == "audio_jitter_buffer_underflow"
    assert set(underflow) == {"kind", "source", "source_timestamp", "time_precision_seconds"}
    setup = parse_steam_log("[Info] - CAudioJitterBuffer init: 48000,1,1,2400", "driver_vrlink")
    assert setup["kind"] == "audio_jitter_buffer_initialized"
    transition = parse_steam_log(
        "[Info] - vrlink: SVLAudioPipewire: Sink (input) stream (104) state changed: paused", "vrserver"
    )
    assert transition["kind"] == "audio_stream_state"
    assert transition["stream_role"] == "sink"
    assert transition["state"] == "paused"
    assert "104" not in json.dumps(transition)


def test_problem_attribution_preserves_sources_when_mirror_finishes_a_poll_later(tmp_path, monkeypatch):
    from vr_diagnostics.sources import logs

    monkeypatch.setattr(logs, "discover", lambda override: Installation(None, tmp_path, None))
    source = SteamLogs("")
    server, driver = (tmp_path / f"{name}.txt" for name in ("vrserver", "driver_vrlink"))
    row = "2026-01-01T00:00:01.000000Z [ProblemAttribution] causes: NetworkSlow 1\n"

    try:
        server.write_text(row + "unrelated log line\n")
        assert not any(event == "steamvr_event" for event, _ in source.sample(2))
        driver.write_text(row)
        assert not any(event == "steamvr_event" for event, _ in source.sample(3))
        report, = [data for event, data in source.sample(4) if event == "steamvr_event"]
        assert report["sources"] == ["driver_vrlink", "vrserver"]
        assert report["time_precision_seconds"] == 0
        assert source.finish(4) == []
    finally:
        source.close()
