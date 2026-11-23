"""SteamVR installation metadata and OpenVR background sampling."""

from collections import Counter
from ctypes import sizeof
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import time

import openvr
import psutil

from .linux import read_text


STEAMVR_APP_ID = "250820"
RUNTIME_ERRORS = (openvr.OpenVRError, OSError, ValueError)
HISTOGRAM_STEP_MS = 0.25
HISTOGRAM_MAX_BIN = 400
MAX_DETAILED_FRAMES = 6
FRAME_METRICS = {
    "gpu_ms": "m_flTotalRenderGpuMs",
    "compositor_gpu_ms": "m_flCompositorRenderGpuMs",
    "compositor_cpu_ms": "m_flCompositorRenderCpuMs",
    "client_interval_ms": "m_flClientFrameIntervalMs",
    "present_block_ms": "m_flPresentCallCpuMs",
}


@dataclass(frozen=True)
class Installation:
    runtime: Path | None
    logs: Path | None
    manifest: Path | None

    def metadata(self, started: float | None = None) -> dict:
        data = {"build_id": None, "channel": None}
        if self.manifest is None:
            return data
        try:
            manifest = _vdf(self.manifest).get("AppState", {})
            updated = int(manifest.get("LastUpdated", "0"))
            if started is not None and updated > started:
                return data
            build = manifest.get("buildid", "")
            branch = manifest.get("MountedConfig", {}).get("BetaKey", "").lower()
            return {"build_id": build if build.isdecimal() else None,
                    "channel": {"public": "stable", "beta": "beta"}.get(branch)}
        except (AttributeError, OSError, ValueError):
            return data


def _vdf(path: Path) -> dict:
    """Read the quoted keys and nested sections of a local Steam manifest."""
    def section(tokens, nested=False):
        result = {}
        for key in tokens:
            if key == "}" and nested:
                return result
            if not key.startswith('"'):
                raise ValueError("Invalid Steam manifest key")
            value = next(tokens, None)
            if value == "{":
                value = section(tokens, nested=True)
            elif value and value.startswith('"'):
                value = value[1:-1].replace(r"\\", "\\").replace(r'\"', '"')
            else:
                raise ValueError("Invalid Steam manifest value")
            result[key[1:-1]] = value
        if nested:
            raise ValueError("Unclosed Steam manifest section")
        return result

    text = path.read_text(encoding="utf-8-sig")
    tokens = (match[0] for match in re.finditer(r'"(?:\\.|[^"\\])*"|[{}]|//[^\n]*', text)
              if not match[0].startswith("//"))
    return section(tokens)


def _registry_path(key: str) -> Path | None:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    if not config_home.is_absolute():
        config_home = Path.home() / ".config"
    try:
        settings = json.loads((config_home / "openvr/openvrpaths.vrpath").read_text())
        value = settings[key][0]
        return Path(value) if isinstance(value, str) and Path(value).is_absolute() else None
    except (IndexError, KeyError, OSError, TypeError, ValueError):
        return None


def discover(override: str = "", executable: str | None = None) -> Installation:
    home = Path.home()
    roots = [home / ".local/share/Steam", home / ".steam/steam",
             home / ".var/app/com.valvesoftware.Steam/data/Steam"]
    running = None
    if executable:
        binary = Path(executable)
        if binary.name == "vrserver" and binary.parent.parent.name == "bin":
            running = binary.parents[2]
    explicit = Path(override).expanduser() if override else None
    registered = _registry_path("runtime")
    candidates = [explicit] if explicit else [running, registered]
    if not explicit:
        for root in roots:
            candidates.append(root / "steamapps/common/SteamVR")
            try:
                libraries = _vdf(root / "steamapps/libraryfolders.vdf").get("libraryfolders", {})
                for library in libraries.values():
                    if isinstance(library, dict) and "path" in library:
                        candidates.append(Path(library["path"]) / "steamapps/common/SteamVR")
            except (AttributeError, OSError, ValueError):
                continue
    runtime = next((p for p in candidates if p and (p / "bin/linux64/vrserver").is_file()), None)
    manifest = None
    if runtime:
        candidate = runtime.resolve().parents[1] / f"appmanifest_{STEAMVR_APP_ID}.acf"
        if candidate.is_file() and runtime.parent.name == "common":
            manifest = candidate
    log_override = os.environ.get("VR_LOG_PATH")
    log_candidates = [Path(log_override).expanduser()] if log_override else []
    log_candidates.extend([_registry_path("log"), *(root / "logs" for root in roots)])
    if explicit and runtime:
        log_candidates.insert(0, runtime / "logs")
    logs = next((p for p in log_candidates if p and p.is_dir()), None)
    return Installation(runtime, logs, manifest)


def _setting(call, *args):
    try:
        return call(*args)
    except RUNTIME_ERRORS:
        return None


def runtime_details(system) -> dict:
    index = openvr.k_unTrackedDeviceIndex_Hmd
    connected = bool(system.isTrackedDeviceConnected(index))
    metadata = {"runtime_reported_headset_model": None, "hardware_headset_model": None,
                "headset_connected": connected, "refresh_hz": None,
                "recommended_eye_size": None, "streaming": {}}
    if not connected:
        return metadata
    model = _setting(system.getStringTrackedDeviceProperty, index, openvr.Prop_ModelNumber_String)
    if isinstance(model, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9 +_()\-]{0,79}", model):
        metadata["runtime_reported_headset_model"] = model
    hz = _setting(system.getFloatTrackedDeviceProperty, index, openvr.Prop_DisplayFrequency_Float)
    if hz is not None and math.isfinite(hz) and 0 < hz < 1000:
        metadata["refresh_hz"] = round(hz, 3)
    size = _setting(system.getRecommendedRenderTargetSize)
    if size and all(0 < n < 32768 for n in size):
        metadata["recommended_eye_size"] = list(size)
    drivers = _setting(openvr.VRDriverManager)
    count = _setting(drivers.getDriverCount) if drivers is not None else 0
    if not any(_setting(drivers.getDriverName, i) == "vrlink" for i in range(count or 0)):
        return metadata
    settings = _setting(openvr.VRSettings)
    if settings is None:
        return metadata
    automatic = _setting(settings.getBool, "driver_vrlink", "automaticBandwidth")
    automatic_width = _setting(settings.getBool, "driver_vrlink", "automaticStreamFormatWidth")
    bandwidth = _setting(settings.getInt32, "driver_vrlink", "targetBandwidth") if automatic == 0 else None
    width = _setting(settings.getInt32, "driver_vrlink", "streamFormatWidth") if automatic_width == 0 else None
    metadata["streaming"] = {
        "scope": "steam_link_configuration",
        "bitrate_mode": {0: "manual", 1: "automatic"}.get(automatic),
        "configured_target_mbps": bandwidth if bandwidth and bandwidth > 0 else None,
        "dynamic_target_mbps": None,
        "encoder_mbps": None,
        "encoded_width_mode": {0: "manual", 1: "automatic"}.get(automatic_width),
        "configured_encoded_width": width if width and width > 0 else None,
    }
    return metadata


def _frame_metrics(frame) -> dict:
    metrics = {}
    for key, field in FRAME_METRICS.items():
        value = getattr(frame, field)
        if math.isfinite(value) and value >= 0 and (key != "client_interval_ms" or value > 0):
            metrics[key] = round(value, 3)
    return metrics


class FrameHistory:
    """Deduplicate the compositor's rolling history and aggregate short intervals."""

    def __init__(self):
        self.last = None
        self.pending = []
        self.anomalies = []
        self.gaps = 0
        self.anchor = None
        self.last_progress = None
        self.state = None

    def consume(self, frames, now: float, budget_ms: float | None) -> list[tuple[str, dict]]:
        frames = [frame for frame in frames if math.isfinite(frame.m_flSystemTimeInSeconds)
                  and frame.m_flSystemTimeInSeconds > 0]
        events = []
        if not frames:
            return self.flush(now) + self._status("no_frame_history")
        newest = frames[-1]
        clock = newest.m_flSystemTimeInSeconds
        if self.last is None or clock < self.last[0]:
            events.extend(self.flush(now))
            if self.last is not None:
                events.append(("frame_gap", {"kind": "compositor_clock_reset"}))
            self.last = (clock, newest.m_nFrameIndex)
            self.anchor = None
            self.last_progress = None
            return events + self._status("waiting_for_new_frames")
        fresh = [frame for frame in frames if frame.m_flSystemTimeInSeconds > self.last[0]
                 and frame.m_nFrameIndex != self.last[1]]
        if not fresh:
            if self.last_progress is not None and now - self.last_progress > 0.5:
                events.extend(self.flush(now))
                self.anchor = None
                events.extend(self._status("no_new_frames"))
            return events
        if self.anchor is None or self.last_progress is None or now - self.last_progress > 0.5:
            self.anchor = now - clock
        else:
            self.anchor = min(self.anchor, now - clock)
        self.last_progress = now
        events.extend(self._status("collecting"))
        for frame in fresh:
            stamp = frame.m_flSystemTimeInSeconds
            index = frame.m_nFrameIndex
            if stamp <= self.last[0]:
                continue
            steps = (index - self.last[1]) % (1 << 32)
            if steps == 0:
                continue
            frame_seconds = stamp - self.last[0]
            estimate = min(now, stamp + self.anchor)
            self.last = stamp, index
            if steps != 1:
                lost = steps - 1 if 1 < steps < (1 << 31) else None
                self.gaps += lost or 0
                events.append(("frame_gap", {"kind": "frame_index_gap", "missing_frames": lost,
                                             "offset_seconds": round(estimate - now, 6)}))
            consecutive = steps == 1 and 0 < frame_seconds <= 0.25
            frame_data = _frame_metrics(frame)
            reprojected = bool(frame.m_nReprojectionFlags & 0x03) or frame.m_nNumFramePresents > 1
            dropped = frame.m_nNumDroppedFrames
            repeated = max(0, frame.m_nNumFramePresents - 1)
            late = frame.m_nNumMisPresented
            over = budget_ms is not None and frame_data.get("gpu_ms", -1) > budget_ms
            compositor_cpu_over = budget_ms is not None and frame_data.get("compositor_cpu_ms", -1) > budget_ms
            client_late = budget_ms is not None and frame_data.get("client_interval_ms", -1) > budget_ms * 1.2
            self.pending.append({
                "at": estimate, "metrics": frame_data, "budget_ms": budget_ms, "reprojection": reprojected,
                "dropped": dropped, "repeated": repeated, "late": late, "over_budget": over,
                "compositor_cpu_over_budget": compositor_cpu_over,
                "consecutive_seconds": frame_seconds if consecutive else 0,
            })
            if (over or compositor_cpu_over or client_late or reprojected or dropped or late
                    or frame_data.get("present_block_ms", 0) > 2):
                self.anomalies.append((estimate, {
                    **frame_data, "frame_index": index, "budget_ms": budget_ms,
                    "over_budget": over, "compositor_cpu_over_budget": compositor_cpu_over,
                    "reprojected": reprojected, "dropped": dropped,
                    "repeated": repeated, "mis_presented": late,
                    "timing_basis": "estimated_from_poll",
                }))
        if self.pending and (now - self.pending[0]["at"] >= 0.5 or len(self.pending) >= 250):
            events.extend(self.flush(now))
        return events

    def _status(self, state: str) -> list[tuple[str, dict]]:
        if state == self.state:
            return []
        self.state = state
        return [("frame_status", {"state": state, "available": state == "collecting"})]

    def flush(self, now: float) -> list[tuple[str, dict]]:
        if not self.pending:
            return []
        frames, self.pending = self.pending, []
        summaries = {}
        for name in FRAME_METRICS:
            values = [f["metrics"][name] for f in frames if name in f["metrics"]]
            if not values:
                continue
            bins = Counter(min(HISTOGRAM_MAX_BIN, int(value / HISTOGRAM_STEP_MS)) for value in values)
            summaries[name] = {"count": len(values), "sum": round(sum(values), 3), "min": min(values),
                               "max": max(values), "bins": dict(sorted(bins.items()))}
        intervals = [frame["consecutive_seconds"] for frame in frames if frame["consecutive_seconds"]]
        data = {"count": len(frames), "missed_indices": self.gaps, "metrics": summaries,
                "duration_seconds": sum(intervals), "consecutive_frames": len(intervals),
                "start_offset_seconds": min(frame["at"] for frame in frames) - now,
                "end_offset_seconds": max(frame["at"] for frame in frames) - now,
                "budget_ms": frames[-1]["budget_ms"]}
        data.update({key: sum(frame[key] for frame in frames)
                     for key in ("reprojection", "dropped", "repeated", "late", "over_budget",
                                 "compositor_cpu_over_budget")})
        anomalies, self.anomalies = self.anomalies, []
        detailed = self._select_anomalies(anomalies)
        data.update(flagged_frames=len(anomalies), detailed_frames=len(detailed),
                    bin_width_ms=HISTOGRAM_STEP_MS)
        self.gaps = 0
        return [("frames", data), *[
            ("frame_anomaly", {**detail, "offset_seconds": round(at - now, 6)})
            for at, detail in detailed
        ]]

    @staticmethod
    def _select_anomalies(anomalies: list) -> list:
        if len(anomalies) <= MAX_DETAILED_FRAMES:
            return anomalies
        # Keep onset and the peaks of each independent timing or presentation metric.
        chosen = {0}
        for field in ("gpu_ms", "client_interval_ms", "compositor_cpu_ms", "present_block_ms", "dropped"):
            peak = max(range(len(anomalies)), key=lambda index: anomalies[index][1].get(field, 0))
            chosen.add(peak)
        for index in range(len(anomalies) - 1, -1, -1):
            if len(chosen) == MAX_DETAILED_FRAMES:
                break
            chosen.add(index)
        return [anomalies[index] for index in sorted(chosen)]


def current_server():
    for process in psutil.process_iter():
        try:
            if process.name() == "vrserver" and process.is_running():
                return process
        except (psutil.AccessDenied, psutil.NoSuchProcess):
            continue
    return None


class SteamVR:
    def __init__(self, override: str):
        self.override = override
        self.installation = discover(override)
        self.history = FrameHistory()
        self.pid = None
        self.system = None
        self.compositor = None
        self.details = None
        self.next_metadata = 0.0
        self.scene_pid = None

    def initial_metadata(self) -> dict:
        return {"available": False, "version": None, **self.installation.metadata(),
                "runtime": None, "hardware_headset_model": None,
                "installation_detected": self.installation.runtime is not None}

    def sample(self, now: float) -> list[tuple[str, dict]]:
        events = []
        if now >= self.next_metadata:
            self.next_metadata = now + 1.0
            server = current_server()
            identity = (server.pid, server.create_time()) if server else None
            if identity != self.pid:
                events.extend(self.close(now))
                self.pid = identity
            if self.system is None and server is not None:
                try:
                    self.system = openvr.init(openvr.VRApplication_Background)
                    self.compositor = openvr.VRCompositor()
                except RUNTIME_ERRORS:
                    self.close(now)
            # Check source availability independently of OpenVR IPC.
            executable = None
            if server:
                try:
                    executable = server.exe()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            self.installation = discover(self.override, executable)
            metadata = self.initial_metadata()
            if self.system is not None:
                try:
                    reported = self.system.getRuntimeVersion()
                    version = reported if isinstance(reported, str) and re.fullmatch(r"\d+(?:\.\d+){1,4}", reported) else None
                    metadata.update(runtime_details(self.system), available=True, version=version, runtime="OpenVR / SteamVR")
                    same_installation = None
                    if executable and self.installation.runtime:
                        same_installation = Path(executable).resolve().is_relative_to(
                            self.installation.runtime.resolve())
                    metadata["installation_matches_runtime"] = same_installation
                    if same_installation is True:
                        metadata.update(self.installation.metadata(identity[1]))
                    else:
                        metadata.update(build_id=None, channel=None)
                    self.scene_pid = self.compositor.getCurrentSceneFocusProcess() or None
                except RUNTIME_ERRORS:
                    events.extend(self.close(now))
            if metadata != self.details:
                self.details = metadata
                events.append(("steamvr", metadata))

        if self.compositor is not None and self.details and self.details.get("headset_connected"):
            try:
                timings = (openvr.Compositor_FrameTiming * 128)()
                timings[0].m_nSize = sizeof(openvr.Compositor_FrameTiming)
                count, timings = self.compositor.getFrameTimings(timings)
                hz = self.details.get("refresh_hz")
                events.extend(self.history.consume(timings[:min(count, len(timings))], now, 1000 / hz if hz else None))
            except RUNTIME_ERRORS:
                events.extend(self.close(now))
                self.details = self.initial_metadata()
                events.append(("steamvr", self.details))
        elif self.history.last is not None:
            events.extend(self.history.flush(now))
            self.history = FrameHistory()
            events.append(("frame_status", {"state": "headset_unavailable", "available": False}))
        return events

    def close(self, now: float | None = None, *, emit_status: bool = True) -> list[tuple[str, dict]]:
        events = self.history.flush(time.monotonic() if now is None else now)
        if emit_status and self.history.state is not None:
            events.append(("frame_status", {"state": "unavailable", "available": False}))
        self.history = FrameHistory()
        if self.system is not None:
            openvr.shutdown()
        self.system = self.compositor = self.scene_pid = None
        return events
