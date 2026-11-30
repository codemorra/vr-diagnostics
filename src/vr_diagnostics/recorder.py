"""Run independent diagnostic samplers and persist their observations."""

from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from importlib.metadata import version
import math
import os
from pathlib import Path
import platform
import select
import signal
import sys
from threading import Event
import time
from typing import Callable

from .config import Settings
from .session import Session, utc_timestamp
from .sources.audio import PIPEWIRE_INTERVAL, PipeWireAudio
from .sources.gpu import Graphics, gpus
from .sources.logs import KernelLogs, SteamLogs
from .sources.memory import Memory
from .sources.network import Network
from .sources.steamvr import SteamVR


@dataclass
class Observation:
    at: float
    timestamp: str
    entries: list[tuple[str, dict]]
    error: str | None = None


@dataclass
class Sampler:
    name: str
    interval: float
    sample: Callable[[float], list[tuple[str, dict]]]
    due: float = 0.0
    pending: Future | None = None
    error: str | None = None

    def observe(self) -> Observation:
        at, stamp = time.monotonic(), utc_timestamp()
        try:
            return Observation(at, stamp, self.sample(at))
        except Exception as error:
            return Observation(at, stamp, [], type(error).__name__)

    def collect(self) -> Observation:
        result = self.pending.result()
        self.pending = None
        if result.error and result.error != self.error:
            result.entries.append(("source_error", {"source": self.name, "error_type": result.error}))
        elif self.error and not result.error:
            result.entries.insert(0, ("source_recovered", {"source": self.name}))
        self.error = result.error
        return result

    def schedule(self, now: float, executor: ThreadPoolExecutor) -> None:
        if now >= self.due and self.pending is None:
            remaining = 1 + math.floor((now - self.due) / self.interval)
            self.due += remaining * self.interval
            self.pending = executor.submit(self.observe)


def _system_metadata() -> dict:
    try:
        release = platform.freedesktop_os_release()
    except OSError:
        release = {}
    return {"os": platform.system(), "distribution": release.get("ID"),
            "distribution_version": release.get("VERSION_ID"), "kernel": platform.release()}


def live_status(latest: dict) -> str:
    steam = latest.get("steamvr", {})
    frame_status = latest.get("frame_status", {})
    frames = latest.get("frames", {}) if frame_status.get("available") else {}
    network = latest.get("network", {})
    gpu = latest.get("gpu", {})
    memory = latest.get("memory", {})

    def format_value(value, scale=1, unit=""):
        return f"{value / scale:.1f}{unit}" if value is not None else "—"

    render_time = frames.get("metrics", {}).get("gpu_ms")
    cadence = frames["consecutive_frames"] / frames["duration_seconds"] if frames.get("duration_seconds") else None
    return (
        f"SteamVR {steam.get('version') or ('connected' if steam.get('available') else 'waiting')}"
        f" | frames {format_value(render_time['max'] if render_time else None, unit=' ms peak')}"
        f" / {format_value(cadence, unit=' FPS')}"
        f" | adapter TX/RX {format_value(network.get('tx_mbps'))}/{format_value(network.get('rx_mbps'), unit=' Mbps')}"
        f" | GPU {format_value(gpu.get('gpu_percent'), unit='%')}"
        f" | video {format_value(gpu.get('video_percent'), unit='%')}"
        f" | encode/decode {format_value(gpu.get('encode_percent'))}/{format_value(gpu.get('decode_percent'), unit='%')}"
        f" | RAM {format_value(memory.get('ram_used_bytes'), 2**30, ' GiB')}"
        f" | VRAM {format_value(gpu.get('vram_used_bytes'), 2**30, ' GiB')}"
    )


def record(settings: Settings, *, session_id: str | None = None, status: bool = True) -> Path:
    """Record in the foreground. SIGINT/SIGTERM stop and SIGUSR1 marks an event."""
    stopping = Event()
    markers = deque()

    def stop(_signum, _frame):
        stopping.set()

    def mark(_signum=None, _frame=None):
        markers.append((time.monotonic(), utc_timestamp()))

    handlers = {signal.SIGINT: stop, signal.SIGTERM: stop, signal.SIGUSR1: mark}
    previous = {sig: signal.signal(sig, handler) for sig, handler in handlers.items()}
    terminal = sys.stdin.isatty()
    started = time.monotonic(), utc_timestamp()
    session = None
    steam = None
    steam_logs = None
    try:
        steam_logs = SteamLogs(settings.steamvr_dir)
        steam = SteamVR(settings.steamvr_dir, lambda: steam_logs.connection)
        graphics = Graphics(settings.gpu)
        samplers = [
            Sampler("steamvr", settings.frame_interval, steam.sample),
            Sampler("steamvr_logs", settings.log_interval, steam_logs.sample),
            Sampler("kernel_logs", settings.log_interval, KernelLogs().sample),
            Sampler("pipewire_audio", PIPEWIRE_INTERVAL, PipeWireAudio().sample),
            Sampler("network", settings.network_interval, Network(settings).sample),
            Sampler("gpu", settings.gpu_interval, graphics.sample),
            Sampler("memory", settings.memory_interval, Memory(settings, graphics, lambda: steam.scene_pid).sample),
        ]
        if status:
            print("Starting VR Diagnostics…", flush=True)
        latest = {}
        with ThreadPoolExecutor(max_workers=len(samplers)) as executor:
            for task in samplers:
                task.due = started[0]
                task.schedule(started[0], executor)
            initial = [task.collect() for task in samplers]
            for result in initial:
                latest.update(result.entries)
            metadata = {
                "application_version": version("vr-diagnostics"),
                **{f"{name}_interval": getattr(settings, f"{name}_interval")
                   for name in ("frame", "network", "wireless", "gpu", "memory", "log")},
                "pipewire_audio_interval": PIPEWIRE_INTERVAL,
                "system": _system_metadata(),
                "steamvr": latest.get("steamvr", steam.initial_metadata()),
                "gpus": [gpu.metadata() for gpu in gpus()],
                "selected_gpu": latest.get("gpu", {}).get("device"),
                "sources": {name: bool(latest.get(name, {}).get("available")) for name in
                            ("steamvr", "frame_status", "steamvr_logs", "kernel_logs", "network",
                             "wireless", "gpu", "memory", "pipewire_audio")},
            }
            session = Session(settings.sessions, metadata, settings.sync_interval,
                              session_id=session_id, started=started)
            if status:
                print(f"Recording {session.path}", flush=True)
                print("Press Ctrl+C to stop." + (" Enter m to mark an event." if terminal else ""), flush=True)

            def write(result: Observation) -> None:
                for event, data in result.entries:
                    session.write(event, data, at=result.at, timestamp=result.timestamp)
                    latest[event] = data
                    if event == "source_error":
                        latest.pop(data["source"], None)
                        if data["source"] == "steamvr":
                            latest.pop("frame_status", None)
                    if event == "source_error" and status:
                        print(f"{data['source']} unavailable ({data['error_type']})", file=sys.stderr, flush=True)

            def write_markers() -> None:
                while markers:
                    at, timestamp = markers.popleft()
                    if at >= started[0]:
                        session.write("marker", {}, at=at, timestamp=timestamp)

            for result in sorted(initial, key=lambda item: item.at):
                write(result)
            next_status = 0.0
            while not stopping.is_set():
                now = time.monotonic()
                if terminal and select.select([sys.stdin], [], [], 0)[0]:
                    data = os.read(sys.stdin.fileno(), 4096)
                    terminal = bool(data)
                    for line in data.splitlines():
                        if line.strip().lower() == b"m":
                            mark()
                write_markers()
                for task in samplers:
                    if task.pending and task.pending.done():
                        write(task.collect())
                    task.schedule(now, executor)
                if status and now >= next_status:
                    print(live_status(latest), flush=True)
                    next_status = now + 2
                stopping.wait(min(0.02, settings.frame_interval))
            for task in samplers:
                if task.pending:
                    write(task.collect())
            now = time.monotonic()
            write(Observation(now, utc_timestamp(), steam_logs.finish(now)))
            write(Observation(now, utc_timestamp(), steam.close(now, emit_status=False)))
            write_markers()
            session.finish()
        if status:
            print(f"Saved {session.path}", flush=True)
        return session.path
    finally:
        try:
            if steam is not None:
                steam.close()
            if steam_logs is not None:
                steam_logs.close()
            if session is not None:
                session.close()
        finally:
            for sig, original in previous.items():
                signal.signal(sig, original)
