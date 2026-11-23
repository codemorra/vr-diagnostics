"""SteamVR installation metadata and OpenVR background sampling."""

from collections import Counter, deque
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
HISTOGRAM_MAX_BIN = 4000
FRAME_INDEX_MODULUS = 1 << 32
FRAME_HISTORY_SIZE = 128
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
                "recommended_eye_size": None, "streaming": _streaming_settings()}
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
    return metadata


def _streaming_settings() -> dict:
    drivers = _setting(openvr.VRDriverManager)
    count = _setting(drivers.getDriverCount) if drivers is not None else 0
    if not any(_setting(drivers.getDriverName, i) == "vrlink" for i in range(count or 0)):
        return {}
    settings = _setting(openvr.VRSettings)
    if settings is None:
        return {}
    automatic = _setting(settings.getBool, "driver_vrlink", "automaticBandwidth")
    automatic_width = _setting(settings.getBool, "driver_vrlink", "automaticStreamFormatWidth")
    bandwidth = _setting(settings.getInt32, "driver_vrlink", "targetBandwidth") if automatic == 0 else None
    width = _setting(settings.getInt32, "driver_vrlink", "streamFormatWidth") if automatic_width == 0 else None
    return {
        "scope": "steam_link_configuration",
        "bitrate_mode": {0: "manual", 1: "automatic"}.get(automatic),
        "configured_target_mbps": bandwidth if bandwidth and bandwidth > 0 else None,
        "dynamic_target_mbps": None,
        "encoder_mbps": None,
        "encoded_width_mode": {0: "manual", 1: "automatic"}.get(automatic_width),
        "configured_encoded_width": width if width and width > 0 else None,
    }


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
        self.anchors = deque()
        self.last_progress = None
        self.state = None
        self.epoch = 0
        self.reset_candidate = None
        self.clock_rebase_pending = False

    @staticmethod
    def _stamp(frame):
        stamp = frame.m_flSystemTimeInSeconds
        return stamp if math.isfinite(stamp) and stamp > 0 else None

    def restart(self, now: float) -> list:
        events = self.flush(now)
        if self.last is not None:
            events.append(("frame_gap", {"kind": "compositor_restarted", "frame_epoch": self.epoch}))
        self.last = self.last_progress = self.state = self.reset_candidate = None
        self.clock_rebase_pending = False
        self.anchors.clear()
        self.epoch += 1
        return events

    def consume(self, frames, now: float, budget_ms: float | None, *,
                observed_at: float | None = None, poll_duration: float | None = None,
                phase_at=lambda _: "unknown") -> list[tuple[str, dict]]:
        """Use the serial frame index for identity and the runtime clock only for timing."""
        observed_at = now if observed_at is None else observed_at
        # OpenVR may return an unfilled entry; index zero is valid when it carries a timestamp.
        frames = [f for f in frames if f.m_nFrameIndex or self._stamp(f) is not None]
        if not frames:
            self.anchors.clear()
            return self.flush(now) + self._status("no_frame_history")
        if self.last is None:
            newest = frames[-1]
            self.last = newest.m_nFrameIndex, self._stamp(newest)
            return self._status("waiting_for_new_frames")

        last_index, last_stamp = self.last
        distance = lambda index: (index - last_index) % FRAME_INDEX_MODULUS
        forward = [f for f in frames if 0 < distance(f.m_nFrameIndex) < FRAME_INDEX_MODULUS // 2]
        if not forward:
            newest = frames[-1]
            backwards = (last_index - newest.m_nFrameIndex) % FRAME_INDEX_MODULUS
            # A shrinking/older buffer is normal. Require sustained progress in a disjoint
            # lower index range before accepting an unannounced reset in the same process.
            disjoint = FRAME_HISTORY_SIZE <= backwards < FRAME_INDEX_MODULUS // 2
            coherent = len(frames) > 1 and all(
                0 < (b.m_nFrameIndex - a.m_nFrameIndex) % FRAME_INDEX_MODULUS < FRAME_HISTORY_SIZE
                for a, b in zip(frames, frames[1:]))
            stamp = self._stamp(newest)
            if disjoint and coherent and stamp is not None:
                old_index, old_stamp, count = self.reset_candidate or (newest.m_nFrameIndex, stamp, 0)
                if count and newest.m_nFrameIndex > old_index and stamp > old_stamp:
                    count += 1
                else:
                    count = 1
                self.reset_candidate = newest.m_nFrameIndex, stamp, count
                if count >= 3:
                    events = self.flush(now)
                    self.last = newest.m_nFrameIndex, stamp
                    self.epoch += 1
                    self.anchors.clear()
                    self.last_progress = None
                    self.clock_rebase_pending = False
                    self.reset_candidate = None
                    return events + [("frame_gap", {"kind": "frame_index_reset", "frame_epoch": self.epoch})] + self._status("waiting_for_new_frames")
            else:
                self.reset_candidate = None
            if self.last_progress is not None and observed_at - self.last_progress > 0.5:
                self.anchors.clear()
                return self.flush(now) + self._status("no_new_frames")
            return []

        self.reset_candidate = None
        forward.sort(key=lambda f: distance(f.m_nFrameIndex))
        prior_poll = self.last_progress
        elapsed = observed_at - prior_poll if prior_poll is not None else None
        newest_stamp = self._stamp(forward[-1])
        clock_jump = (last_stamp is not None and newest_stamp is not None and
                      (newest_stamp < last_stamp or
                       (elapsed is not None and newest_stamp - last_stamp > elapsed + 0.25)))
        events = []
        if clock_jump:
            self.anchors.clear()
            self.clock_rebase_pending = True
            events.extend(self.flush(now))
            events.append(("frame_gap", {"kind": "frame_time_discontinuity", "frame_epoch": self.epoch}))
        if elapsed is not None and elapsed > 0.5:
            self.anchors.clear()
        if newest_stamp is None:
            self.anchors.clear()
        self.last_progress = observed_at
        events.extend(self._status("collecting"))
        if newest_stamp is not None and not clock_jump:
            self.anchors.append((observed_at, observed_at - newest_stamp))
        while self.anchors and self.anchors[0][0] < observed_at - 2:
            self.anchors.popleft()
        anchor = min((offset for _, offset in self.anchors), default=None)
        for frame in forward:
            stamp = self._stamp(frame)
            index = frame.m_nFrameIndex
            steps = (index - self.last[0]) % FRAME_INDEX_MODULUS
            if not 0 < steps < FRAME_INDEX_MODULUS // 2:
                continue
            previous_stamp = self.last[1]
            frame_seconds = stamp - previous_stamp if stamp is not None and previous_stamp is not None else None
            self.last = index, stamp
            coherent_time = not clock_jump and stamp is not None and newest_stamp is not None and 0 <= newest_stamp - stamp <= 2.0
            estimate = min(observed_at, stamp + anchor) if coherent_time and anchor is not None else observed_at
            basis = "estimated_from_poll" if coherent_time and anchor is not None else "observed_poll_only"
            phase = phase_at(estimate) if basis == "estimated_from_poll" else "unknown"
            if self.pending and (self.pending[-1]["phase"] != phase or
                                 self.pending[-1]["budget_ms"] != budget_ms):
                events.extend(self.flush(now))
            if steps != 1:
                self.gaps += steps - 1
                events.append(("frame_gap", {"kind": "capture_gap", "missing_indices": steps - 1,
                                             "frame_epoch": self.epoch, "phase": phase,
                                             "timing_basis": basis, "offset_seconds": estimate - now}))
            consecutive = (steps == 1 and not clock_jump and not self.clock_rebase_pending
                           and frame_seconds is not None and 0 < frame_seconds <= 0.25)
            frame_data = _frame_metrics(frame)
            flags = frame.m_nReprojectionFlags
            reprojection_reason = bool(flags & (openvr.VRCompositor_ReprojectionReason_Cpu |
                                                 openvr.VRCompositor_ReprojectionReason_Gpu))
            repeated = max(0, frame.m_nNumFramePresents - 1)
            reprojected = reprojection_reason or repeated > 0
            previous_scanouts = frame.m_nNumDroppedFrames
            late = frame.m_nNumMisPresented
            over = budget_ms is not None and frame_data.get("gpu_ms", -1) > budget_ms
            compositor_cpu_over = budget_ms is not None and frame_data.get("compositor_cpu_ms", -1) > budget_ms
            client_late = budget_ms is not None and frame_data.get("client_interval_ms", -1) > budget_ms * 1.2
            self.pending.append({
                "at": estimate, "metrics": frame_data, "budget_ms": budget_ms, "phase": phase,
                "reprojection": reprojected, "previous_frame_scanouts": previous_scanouts,
                "extra_presentations": repeated, "mis_presentations": late, "over_budget": over,
                "compositor_cpu_over_budget": compositor_cpu_over,
                "consecutive_seconds": frame_seconds if consecutive else 0,
            })
            if not clock_jump:
                self.clock_rebase_pending = False
            motion = bool(flags & openvr.VRCompositor_ReprojectionMotion)
            if (over or compositor_cpu_over or client_late or reprojected or motion or previous_scanouts or late
                    or frame_data.get("present_block_ms", 0) > 2):
                self.anomalies.append((estimate, {
                    **frame_data, "frame_index": index, "frame_epoch": self.epoch,
                    "budget_ms": budget_ms, "phase": phase,
                    "over_budget": over, "compositor_cpu_over_budget": compositor_cpu_over,
                    "reprojected": reprojected, "reprojection_flags": flags,
                    "motion_smoothing": motion, "previous_frame_scanouts": previous_scanouts,
                    "extra_presentations": repeated, "mis_presentations": late,
                    "timing_basis": basis, "frame_clock_seconds": stamp,
                    "poll_duration_seconds": poll_duration,
                }))
        if self.pending and (observed_at - self.pending[0]["at"] >= 0.5 or len(self.pending) >= 250):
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
            timed_values = [(f["metrics"][name], f["at"]) for f in frames if name in f["metrics"]]
            values = [value for value, _ in timed_values]
            if not values:
                continue
            bins = Counter(min(HISTOGRAM_MAX_BIN, int(value / HISTOGRAM_STEP_MS)) for value in values)
            peak, peak_at = max(timed_values, key=lambda point: point[0])
            summaries[name] = {"count": len(values), "sum": round(sum(values), 3), "min": min(values),
                               "max": peak, "max_offset_seconds": peak_at - now,
                               "bins": dict(sorted(bins.items()))}
        if "gpu_ms" in summaries:
            summaries["gpu_ms"]["latest"] = frames[-1]["metrics"].get("gpu_ms")
        intervals = [frame["consecutive_seconds"] for frame in frames if frame["consecutive_seconds"]]
        data = {"count": len(frames), "missed_indices": self.gaps, "metrics": summaries,
                "duration_seconds": sum(intervals), "consecutive_frames": len(intervals),
                "start_offset_seconds": min(frame["at"] for frame in frames) - now,
                "end_offset_seconds": max(frame["at"] for frame in frames) - now,
                "budget_ms": frames[-1]["budget_ms"], "phase": frames[-1]["phase"],
                "frame_epoch": self.epoch}
        data.update({key: sum(frame[key] for frame in frames)
                     for key in ("reprojection", "previous_frame_scanouts", "extra_presentations",
                                 "mis_presentations", "over_budget",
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
        for field in ("gpu_ms", "client_interval_ms", "compositor_cpu_ms", "present_block_ms", "previous_frame_scanouts"):
            peak = max(range(len(anomalies)), key=lambda index: anomalies[index][1].get(field, 0))
            chosen.add(peak)
        for index in range(len(anomalies) - 1, -1, -1):
            if len(chosen) == MAX_DETAILED_FRAMES:
                break
            chosen.add(index)
        return [anomalies[index] for index in sorted(chosen)]


def current_process(name):
    for process in psutil.process_iter():
        try:
            if process.name() == name and process.is_running():
                return process
        except (psutil.AccessDenied, psutil.NoSuchProcess):
            continue
    return None


class SteamVR:
    def __init__(self, override: str, stream_connection=lambda: None):
        self.override = override
        self.installation = discover(override)
        self.history = FrameHistory()
        self.pid = None
        self.compositor_identity = None
        self.connected_before = False
        self.stream_connection = stream_connection
        self.connection_valid_after = -math.inf
        self.scene_state = None
        self.phases = deque(maxlen=64)
        self.system = None
        self.compositor = None
        self.details = None
        self.next_metadata = 0.0
        self.scene_pid = None

    def initial_metadata(self) -> dict:
        return {"available": False, "version": None, **self.installation.metadata(),
                "runtime": None, "hardware_headset_model": None,
                "installation_detected": self.installation.runtime is not None}

    def _phase_at(self, at: float) -> str:
        return next((phase for since, phase in reversed(self.phases) if since <= at), "unknown")

    def _update_phase(self, now: float) -> list:
        phase, evidence = self._phase()
        if self.phases and self.phases[-1][1] == phase:
            return []
        if phase == "interrupted":
            self.connection_valid_after = now
        self.phases.append((now, phase))
        return [("vr_phase", {"phase": phase, "evidence": evidence})]

    def _phase(self) -> tuple[str, str]:
        if self.compositor is None:
            return (("interrupted", "runtime_lost") if self.connected_before
                    else ("unavailable", "runtime_unavailable"))
        if not self.details or not self.details.get("headset_connected"):
            return (("interrupted", "headset_disconnected") if self.connected_before
                    else ("waiting", "headset_unavailable"))
        connection = self.stream_connection()
        if connection and connection[1] and connection[0] > self.connection_valid_after:
            return "active_streaming", "steam_link_connection_active"
        if self.scene_state == openvr.EVRSceneApplicationState_Running and self.scene_pid:
            return "active_application", "openvr_running_scene"
        if self.scene_state in (openvr.EVRSceneApplicationState_Starting, openvr.EVRSceneApplicationState_Waiting):
            return "waiting", "openvr_scene_starting"
        if self.history.state == "collecting":
            return "compositor_only", "no_confirmed_scene"
        return "waiting", "waiting_for_frames"

    def sample(self, now: float) -> list[tuple[str, dict]]:
        events = []
        if now >= self.next_metadata:
            self.next_metadata = now + 1.0
            server = current_process("vrserver")
            identity = (server.pid, server.create_time()) if server else None
            compositor_process = current_process("vrcompositor")
            compositor_identity = (compositor_process.pid, compositor_process.create_time()) if compositor_process else None
            if self.pid is not None and identity != self.pid:
                events.extend(self.close(now))
                events.extend(self.history.restart(now))
            elif (self.compositor_identity is not None and compositor_identity is not None
                  and compositor_identity != self.compositor_identity):
                events.extend(self.close(now))
                events.extend(self.history.restart(now))
            self.pid = identity
            if compositor_identity is not None:
                self.compositor_identity = compositor_identity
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
                    self.scene_state = _setting(lambda: openvr.VRApplications().getSceneApplicationState())
                    if metadata["headset_connected"]:
                        self.connected_before = True
                except RUNTIME_ERRORS:
                    events.extend(self.close(now))
            if metadata != self.details:
                self.details = metadata
                events.append(("steamvr", metadata))

        events.extend(self._update_phase(now))
        if self.compositor is not None and self.details and self.details.get("headset_connected"):
            try:
                timings = (openvr.Compositor_FrameTiming * FRAME_HISTORY_SIZE)()
                timings[0].m_nSize = sizeof(openvr.Compositor_FrameTiming)
                before = time.monotonic()
                count, timings = self.compositor.getFrameTimings(timings)
                after = time.monotonic()
                hz = self.details.get("refresh_hz")
                events.extend(self.history.consume(
                    timings[:min(count, len(timings))], now, 1000 / hz if hz else None,
                    observed_at=after, poll_duration=after - before, phase_at=self._phase_at,
                ))
                events.extend(self._update_phase(now))
            except RUNTIME_ERRORS:
                events.extend(self.close(now))
                self.details = self.initial_metadata()
                events.append(("steamvr", self.details))
                events.extend(self._update_phase(now))
        elif self.history.state not in (None, "headset_unavailable"):
            events.extend(self.history.flush(now))
            self.history.anchors.clear()
            events.extend(self.history._status("headset_unavailable"))
        return events

    def close(self, now: float | None = None, *, emit_status: bool = True) -> list[tuple[str, dict]]:
        events = self.history.flush(time.monotonic() if now is None else now)
        if emit_status and self.history.state is not None:
            events.append(("frame_status", {"state": "unavailable", "available": False}))
        self.history.anchors.clear()
        if self.system is not None:
            openvr.shutdown()
        self.system = self.compositor = self.scene_pid = self.scene_state = None
        return events
