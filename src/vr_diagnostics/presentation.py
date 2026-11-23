"""Terminal-friendly views shared with the desktop interface."""

from collections import Counter

from .analysis import ACTIVE_PHASES, FRAME_KEYS, GIB, METRICS, PHASE_NAMES, Report


def _format(value) -> str:
    if value is None:
        return "unknown"
    if isinstance(value, float):
        return f"{value:.2f}"
    if isinstance(value, list):
        return " × ".join(map(str, value))
    return str(value)


def _device_text(gpu: dict) -> str:
    base = " ".join(_format(gpu.get(key)) for key in ("vendor", "model_id", "driver", "driver_version"))
    components = [gpu.get(key) for key in ("drm_card", "pci_address", "reported_model_name",
                                           "vulkan_driver", "vulkan_driver_info")]
    return " | ".join([base, *(item for item in components if item)])


def _stream_value(runtime: dict, key: str):
    return runtime.get("streaming", {}).get(key)


def render_report(report: Report) -> str:
    lines = [
        f"Session {report.path.name}",
        f"Started {report.started}  |  Duration {report.duration:.2f} s  |  "
        + ("completed" if report.finished else "incomplete"),
        f"VR Diagnostics {_format(report.header.get('application_version'))}",
    ]
    system = report.header.get("system", {})
    lines.append("System  " + " / ".join(_format(system.get(key)) for key in
                                        ("os", "distribution", "distribution_version", "kernel")))
    runtimes = report.steam or [report.header.get("steamvr", {})]
    for runtime in runtimes:
        lines.append("SteamVR  " + " | ".join(_format(runtime.get(key)) for key in
                                              ("version", "build_id", "channel", "runtime")))
        lines.append(
            f"  Runtime headset {_format(runtime.get('runtime_reported_headset_model'))}"
            f" | Verified headset {_format(runtime.get('hardware_headset_model'))}"
            f" | Refresh {_format(runtime.get('refresh_hz'))} Hz"
            f" | Recommended size per eye {_format(runtime.get('recommended_eye_size'))}"
        )
        if runtime.get("installation_matches_runtime") is False:
            lines.append("  The discovered SteamVR installation differs from the running installation.")
        if runtime.get("streaming"):
            lines.append(
                f"  Steam Link configuration  |  Bitrate mode {_format(_stream_value(runtime, 'bitrate_mode'))}"
                f" | Configured target {_format(_stream_value(runtime, 'configured_target_mbps'))} Mbps"
                f" | Dynamic target {_format(_stream_value(runtime, 'dynamic_target_mbps'))} Mbps"
                f" | Encoder {_format(_stream_value(runtime, 'encoder_mbps'))} Mbps"
            )
            lines.append(
                f"  Encoded width mode {_format(_stream_value(runtime, 'encoded_width_mode'))}"
                f" | Configured width {_format(_stream_value(runtime, 'configured_encoded_width'))} px"
            )
    for gpu in report.gpu_devices:
        lines.append(f"Selected GPU  {_device_text(gpu)}")

    lines.append("\nSources observed")
    for key, states in sorted(report.sources.items()):
        state = "available" if states == {True} else "intermittent" if True in states else "unavailable"
        counts = report.coverage.get(key)
        coverage = " · " + ", ".join(f"{name} {count}" for name, count in counts.items()) if counts else ""
        lines.append(f"  {key:<18} {state}{coverage}")
    lines.append("\nMetrics")
    if report.metrics:
        lines.append(f"  {'Metric':<35} {'Count':>8} {'Mean':>9} {'Min':>9} "
                     f"{'Max':>9} {'Median':>9} {'P95':>9} {'P99':>9} {'Span (s)':>10}")
        for name, stats in report.metrics.items():
            median, p95, p99 = stats.percentiles()
            duration = f"{stats.weight:10.2f}" if stats.weighted else f"{'—':>10}"
            lines.append(f"  {name:<35} {stats.count:>8d} {stats.mean:>9.2f} {stats.minimum:>9.2f} "
                         f"{stats.maximum:>9.2f} {median:>9.2f} {p95:>9.2f} {p99:>9.2f} {duration}")
        lines.append("  Frame percentiles use histogram estimates. Network rates and frame cadence are time-weighted.")
    else:
        lines.append("  No valid measurements.")
    legacy = report.header["schema_version"] == 1
    if legacy:
        lines.append("\nSchema 1: phase unknown. Stored frame aggregates may contain duplicates and cannot be reconstructed.")
    else:
        lines.append("\nFrame metrics above cover active VR applications and confirmed Steam Link connections. "
                     "GPU, memory and adapter metrics cover the session.")
    if report.phase_times or report.phase_counts:
        lines.append("\nVR phases and compositor measurements")
        headings = {
            "count": "sampled frames", "missed_indices": "uncaptured frame indices",
            "previous_frame_scanouts": "additional scanouts of the previous frame",
            "reprojection": "frames with reprojection evidence", "extra_presentations": "extra presentations",
            "mis_presentations": "mis-presentations", "over_budget": "total GPU render time over budget",
            "compositor_cpu_over_budget": "compositor CPU submission time over budget",
            "flagged_frames": "flagged frames", "detailed_frames": "flagged frames saved in detail",
        }
        for phase in sorted(report.phase_times.keys() | report.phase_counts.keys()):
            seconds = report.phase_times[phase]
            if seconds == 0 and not report.phase_counts.get(phase):
                continue
            lines.append(f"  {PHASE_NAMES.get(phase, phase)} ({seconds:.1f} s observed phase)")
            counts = report.phase_counts.get(phase, {})
            lines.extend(f"    {label}  {counts[key]}" for key, label in headings.items() if key in counts)
            for name, stats in report.phase_metrics.get(phase, {}).items():
                p95, p99 = stats.percentiles((0.95, 0.99))
                lines.append(f"    {name}  avg {stats.mean:.2f} | P95 {p95:.2f} | P99 {p99:.2f} | max {stats.maximum:.2f}")
    if report.gpu_sources:
        lines.append("\nGPU metric sources")
        lines.extend(f"  {key}  {', '.join(sorted(sources))}" for key, sources in sorted(report.gpu_sources.items()))
    if report.network_counts:
        lines.append("\nAdapter coverage")
        lines.append(f"  Valid intervals {report.network_counts['valid']} | Invalid intervals {report.network_counts['invalid']}")
        for direction in ("tx", "rx"):
            values = report.network_bands.get(direction)
            if values:
                lines.append(f"  {direction.upper()} {report.network_counts[f'{direction}_bytes']:,} bytes")
                lines.append("    Seconds in Mbps bands  " + ", ".join(
                    f"{band}: {values[band]:.2f}" for band in ("0–10", "10–50", "50–100", "100–200", "200+")
                ))
    if report.memory_endpoints:
        label_map = {key: label for source in ("memory", "gpu") for key, (label, _) in METRICS[source].items()}
        lines.append("\nMemory start → end")
        for key, (first, last) in report.memory_endpoints.items():
            label = label_map[key]
            lines.append(f"  {label:<25} {first / GIB:.2f} → {last / GIB:.2f}")
    if report.process_changes:
        lines.append("\nLargest observed process memory changes")
        changes = sorted(report.process_changes.items(), key=lambda item: abs(item[1].last - item[1].first), reverse=True)
        for (pid, _, metric), change in changes[:8]:
            unit = "RSS" if metric == "rss_bytes" else "VRAM"
            lines.append(
                f"  {change.name} ({pid}, {change.role}) {unit}"
                f"  {change.first / 2**20:.1f} → {change.last / 2**20:.1f} MiB"
                f" | peak {change.peak / 2**20:.1f} MiB"
            )
    if report.events:
        lines.append("\nDiagnostic events")
        lines.extend(f"  {name.replace('_', ' '):<36} {count}" for name, count in report.events.most_common())
    if report.biggest_frames:
        lines.append("\nLongest flagged frames")
        for at, frame in report.biggest_frames:
            phase = PHASE_NAMES.get(frame.get("phase"), "Activity unknown")
            lines.append(f"  ~{at:.1f} s   frame {frame['frame_index']:>8} "
                         f" | GPU {_format(frame.get('gpu_ms'))} ms"
                         f" | client interval {_format(frame.get('client_interval_ms'))} ms | {phase}")
    if report.phase_windows:
        lines.append("\nMost detailed frame anomalies per 10 s window (estimated time)")
        for phase, windows in sorted(report.phase_windows.items()):
            lines.append(f"  {PHASE_NAMES.get(phase, phase)}")
            lines.extend(f"    +{start}s–{start + 10}s  {count}" for start, count in windows.most_common(5))
    if report.phase_correlations:
        lines.append("\nTemporal overlaps (count of detailed frames, estimated time)")
        for phase, matches in sorted(report.phase_correlations.items()):
            lines.append(f"  {PHASE_NAMES.get(phase, phase)}")
            lines.extend(f"    {name.replace('_', ' '):<36} {count}" for name, count in matches.most_common())
    return "\n".join(lines)


def _runtime_series(report: Report, key: str, streaming: bool = False) -> tuple:
    runtimes = report.steam or [report.header.get("steamvr", {})]
    values = [_stream_value(item, key) if streaming else item.get(key) for item in runtimes]
    return tuple(dict.fromkeys(values))


def _same_value(first: tuple, second: tuple) -> bool:
    return len(first) == len(second) == 1 and first[0] is not None and first == second


def render_compare(left: Report, right: Report) -> str:
    lines = [f"A  {left.path.name}", f"B  {right.path.name}"]
    lines.append(f"\n{'Context':<30} {'A':<24} B")

    def row(label, a, b):
        lines.append(f"{label:<30} {a:<24} {b}")

    row("Duration (s)", _format(left.duration), _format(right.duration))
    row("Completed", str(left.finished), str(right.finished))
    row("Kernel", _format(left.header.get("system", {}).get("kernel")),
        _format(right.header.get("system", {}).get("kernel")))
    for label, key, streaming in (
        ("SteamVR version", "version", False), ("SteamVR build", "build_id", False),
        ("SteamVR channel", "channel", False), ("Refresh (Hz)", "refresh_hz", False),
        ("Bitrate mode", "bitrate_mode", True), ("Configured target (Mbps)", "configured_target_mbps", True),
        ("Encoded width mode", "encoded_width_mode", True), ("Configured width (px)", "configured_encoded_width", True),
    ):
        row(label, ", ".join(map(_format, _runtime_series(left, key, streaming))),
            ", ".join(map(_format, _runtime_series(right, key, streaming))))
    for report, label in ((left, "A"), (right, "B")):
        lines.append(f"GPU {label}  " + (" | ".join(map(_device_text, report.gpu_devices)) or "unknown"))
        observed = ", ".join(source for source, valid in sorted(report.sources.items()) if True in valid)
        lines.append(f"Available sources {label}  {observed or 'none'}")
    a_counts, b_counts = (sum((report.phase_counts.get(phase, Counter()) for phase in ACTIVE_PHASES), Counter())
                          for report in (left, right))
    comparable_frame_phases = a_counts["count"] > 0 and b_counts["count"] > 0
    equal_refresh = _same_value(_runtime_series(left, "refresh_hz"), _runtime_series(right, "refresh_hz"))
    a_gpus, b_gpus = left.gpu_devices, right.gpu_devices
    equal_gpu = False
    if len(a_gpus) == len(b_gpus) == 1:
        a_gpu, b_gpu = a_gpus[0], b_gpus[0]
        identity = ("vendor", "model_id")
        if a_gpu.get("pci_address") and b_gpu.get("pci_address"):
            identity += ("pci_address",)
        equal_gpu = all(a_gpu.get(key) and a_gpu[key] == b_gpu.get(key) for key in identity)
    same_adapter_type = len(left.network_types) == len(right.network_types) == 1 and left.network_types == right.network_types
    gpu_labels = {label for label, _ in METRICS["gpu"].values()}
    frame_labels = set(FRAME_KEYS.values()) | {"Compositor frame cadence (FPS)"}
    lines.append("\nMean differences (B − A)")
    for name in sorted(left.metrics.keys() | right.metrics.keys()):
        a, b = left.metrics.get(name), right.metrics.get(name)
        a_value, b_value = a.mean if a else None, b.mean if b else None
        reason = ""
        if a_value is None or b_value is None:
            reason = "missing coverage"
        elif name in frame_labels and not comparable_frame_phases:
            reason = "active phase unverified"
        elif name in frame_labels and not equal_refresh:
            reason = "refresh differs or is unknown"
        elif name in gpu_labels and not equal_gpu:
            reason = "GPU differs or is unknown"
        elif name.startswith("Adapter") and not same_adapter_type:
            reason = "adapter type differs or is unknown"
        delta = reason or f"{b_value - a_value:+.2f}"
        lines.append(f"  {name:<35} {_format(a_value):>10} {_format(b_value):>10}   {delta}")
    if any(name in left.metrics or name in right.metrics for name in frame_labels):
        lines.append("\nFrame timing percentiles (approximate)")
        for name in sorted(frame_labels & (left.metrics.keys() | right.metrics.keys()) - {"Compositor frame cadence (FPS)"}):
            stats = [report.metrics.get(name) for report in (left, right)]
            values = [item.percentiles((0.95, 0.99)) if item is not None else [None, None] for item in stats]
            delta = f"{values[1][1] - values[0][1]:+.2f}" if comparable_frame_phases and equal_refresh and all(item is not None for item in stats) else "—"
            lines.append(f"  {name:<35} P95 {_format(values[0][0]):>7}/{_format(values[1][0]):<7}"
                         f"  P99 {_format(values[0][1]):>7}/{_format(values[1][1]):<7}  Δ P99 {delta}")
    if comparable_frame_phases:
        lines.append("\nCompositor events per 1,000 observed active frames")
        for key in ("previous_frame_scanouts", "extra_presentations", "reprojection", "mis_presentations",
                    "over_budget", "compositor_cpu_over_budget"):
            a = a_counts[key] * 1000 / a_counts["count"]
            b = b_counts[key] * 1000 / b_counts["count"]
            lines.append(f"  {key.replace('_', ' '):<30} {_format(a):>10}  {_format(b):>10}")
    if any(name.startswith("Adapter") for name in left.metrics.keys() | right.metrics.keys()):
        lines.append("Adapter values describe total interface traffic. Session files identify adapter types only.")
    return "\n".join(lines)
