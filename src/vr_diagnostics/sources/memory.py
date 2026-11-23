"""Host memory, privacy-filtered processes and sustained growth detection."""

from collections import defaultdict
import getpass
import heapq
import os
import re

import psutil

from .gpu import drm_process


STEAMVR_PROCESSES = frozenset({"vrserver", "vrcompositor", "vrdashboard", "vrmonitor", "vrwebhelper", "vrstartup"})


class Memory:
    def __init__(self, settings, graphics, scene_pid):
        self.settings = settings
        self.graphics = graphics
        self.scene_pid = scene_pid
        self.growth = {}
        self.engines = {}
        self.redacted_names = {os.uname().nodename.casefold()}
        try:
            self.redacted_names.add(getpass.getuser().casefold())
        except OSError:
            pass

    def sample(self, now: float) -> list[tuple[str, dict]]:
        ram = psutil.virtual_memory()
        swap = psutil.swap_memory()
        data = {
            "available": True,
            "ram_total_bytes": ram.total,
            "ram_available_bytes": ram.available,
            "ram_used_bytes": ram.total - ram.available,
            "swap_total_bytes": swap.total,
            "swap_used_bytes": swap.used,
            "processes": [],
        }
        candidates = [p for p in psutil.process_iter(["memory_info", "name", "create_time"], ad_value=None)
                      if p.info["memory_info"] is not None and p.info["create_time"] is not None]
        largest = heapq.nlargest(5, candidates, key=lambda p: p.info["memory_info"].rss)
        biggest = {p.pid for p in largest}
        scene_pid = self.scene_pid()
        gpu = self.graphics.device()
        events = [("memory", data)]
        next_growth = {}
        next_engines = {}
        for process in candidates:
            pid, start = process.pid, process.info["create_time"]
            own = pid == os.getpid()
            steamvr = process.info["name"] in STEAMVR_PROCESSES
            active_vr = pid == scene_pid
            if pid not in biggest and not (own or steamvr or active_vr):
                continue
            name = "vr-diagnostics" if own else process.info["name"] if steamvr else None
            if name is None:
                try:
                    executable = os.path.basename(process.exe())
                    if (executable.casefold().removesuffix(".exe") not in self.redacted_names
                            and re.fullmatch(r"[A-Za-z0-9_-]+(?:\.exe)?", executable, re.IGNORECASE)):
                        name = executable
                except (psutil.AccessDenied, psutil.NoSuchProcess):
                    pass
            rss = process.info["memory_info"].rss
            info = {"pid": pid, "started_unix_seconds": start, "name": name, "rss_bytes": rss, "top_rss": pid in biggest,
                    "role": "diagnostics" if own else "steamvr" if steamvr else "vr_application" if active_vr else "top_rss"}
            try:
                info["uss_bytes"] = process.memory_full_info().uss
                if not process.is_running():
                    continue
            except psutil.AccessDenied:
                pass
            except psutil.NoSuchProcess:
                continue
            key = (pid, start, gpu.device if gpu else None)
            gpu_data = drm_process(pid, gpu) if gpu else {}
            counters = gpu_data.pop("counters", {})
            info.update(gpu_data)
            next_engines[key] = now, counters
            previous_at, previous_counters = self.engines.get(key, (now, {}))
            if now > previous_at:
                activity = defaultdict(int)
                for engine, value in counters.items():
                    previous = previous_counters.get(engine)
                    if previous is not None and value >= previous:
                        activity[engine.split("/", 1)[1]] += value - previous
                if activity:
                    info["video_engine_active_ns"] = dict(activity)
                    info["video_engine_duration_seconds"] = now - previous_at
            data["processes"].append(info)
            for metric in ("rss_bytes", "vram_bytes"):
                current = info.get(metric)
                if current is None:
                    continue
                trend_key = (key, metric)
                threshold = self.settings.memory_growth_mib * 2**20
                stable_for = max(2 * self.settings.memory_interval,
                                 min(30, self.settings.memory_growth_seconds / 4))
                since, baseline, peak, increases, last_rise, previous_at, warned = self.growth.get(
                    trend_key, (now, current, current, 0, now, now, False))
                if peak - current >= threshold:
                    events.append(("memory_event", {"kind": "process_memory_peak", "metric": metric,
                                                     "pid": pid, "peak_bytes": peak}))
                if (now - previous_at > 2.5 * self.settings.memory_interval
                        or now - last_rise >= stable_for or peak - current >= threshold / 4
                        or current < baseline):
                    since, baseline, peak, increases, last_rise, warned = now, current, current, 0, now, False
                rising = current > peak
                if rising:
                    peak = current
                    increases += 1
                    last_rise = now
                increase = current - baseline
                if (rising and not warned and increases >= 3 and now - since >= self.settings.memory_growth_seconds
                        and increase >= threshold
                        and increase >= baseline * self.settings.memory_growth_percent / 100):
                    events.append(("memory_event", {"kind": "sustained_growth", "metric": metric,
                                                     "pid": pid, "bytes": increase, "duration_seconds": now - since}))
                    warned = True
                next_growth[trend_key] = since, baseline, peak, increases, last_rise, now, warned
        self.growth = next_growth
        self.engines = next_engines
        data["processes"].sort(key=lambda p: p["rss_bytes"], reverse=True)
        return events
