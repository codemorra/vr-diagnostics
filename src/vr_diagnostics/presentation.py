"""Terminal-friendly views shared with the desktop interface."""

from .analysis import FRAME_KEYS, GIB, METRICS, Report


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
    components = [gpu.get(key) for key in ("reported_model_name", "vulkan_driver", "vulkan_driver_info")]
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
    if report.frame_counts:
        lines.append("\nCompositor counts")
        headings = {
            "count": "sampled frames", "missed_indices": "missing frame indices",
            "reprojection": "frames with reprojection", "dropped": "reported dropped frames",
            "repeated": "extra presentations", "late": "mis-presentations", "over_budget": "GPU over budget",
            "compositor_cpu_over_budget": "compositor CPU over budget",
            "flagged_frames": "flagged frames", "detailed_frames": "flagged frames saved in detail",
        }
        lines.extend(f"  {headings[key]}  {value}" for key, value in report.frame_counts.items())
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
            lines.append(f"  +{at:.3f} s   frame {frame['frame_index']:>8} "
                         f" | GPU {_format(frame.get('gpu_ms'))} ms"
                         f" | client interval {_format(frame.get('client_interval_ms'))} ms")
    if report.busiest_windows:
        lines.append("\nMost detailed frame anomalies per 10 s window")
        lines.extend(f"  +{start}s–{start + 10}s  {count}" for start, count in report.busiest_windows)
    if report.correlations:
        lines.append("\nTemporal overlaps with frame anomalies (saved detail)")
        lines.extend(f"  {name.replace('_', ' '):<36} {count}" for name, count in report.correlations.most_common())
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
    equal_refresh = _same_value(_runtime_series(left, "refresh_hz"), _runtime_series(right, "refresh_hz"))
    gpu_pair = tuple(tuple((g.get("vendor"), g.get("model_id")) for g in report.gpu_devices) for report in (left, right))
    equal_gpu = (len(gpu_pair[0]) == len(gpu_pair[1]) == 1
                 and all(gpu_pair[0][0]) and gpu_pair[0] == gpu_pair[1])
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
            delta = f"{values[1][1] - values[0][1]:+.2f}" if equal_refresh and all(item is not None for item in stats) else "—"
            lines.append(f"  {name:<35} P95 {_format(values[0][0]):>7}/{_format(values[1][0]):<7}"
                         f"  P99 {_format(values[0][1]):>7}/{_format(values[1][1]):<7}  Δ P99 {delta}")
    if left.frame_counts or right.frame_counts:
        lines.append("\nCompositor events per 1,000 observed frames")
        for key in ("dropped", "repeated", "reprojection", "late", "over_budget", "compositor_cpu_over_budget"):
            a = left.frame_counts[key] * 1000 / left.frame_counts["count"] if left.frame_counts["count"] else None
            b = right.frame_counts[key] * 1000 / right.frame_counts["count"] if right.frame_counts["count"] else None
            lines.append(f"  {key.replace('_', ' '):<30} {_format(a):>10}  {_format(b):>10}")
    if any(name.startswith("Adapter") for name in left.metrics.keys() | right.metrics.keys()):
        lines.append("Adapter values describe total interface traffic. Session files identify adapter types only.")
    return "\n".join(lines)
