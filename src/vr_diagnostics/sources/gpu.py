"""GPU inventory and optional driver-specific counters."""

import csv
from dataclasses import dataclass
from pathlib import Path
import re

from .linux import command, number, read_text


DRM = Path("/sys/class/drm")
SYSFS_SOURCES = {
    "gpu_percent": "DRM sysfs gpu_busy_percent (%)",
    "video_percent": "AMDGPU sysfs vcn_busy_percent (combined VCN %)",
    "vram_total_bytes": "DRM sysfs mem_info_vram_total (bytes)",
    "vram_used_bytes": "DRM sysfs mem_info_vram_used (bytes)",
    "vram_available_bytes": "DRM sysfs VRAM total minus used (bytes)",
    "gpu_clock_mhz": "AMDGPU sysfs pp_dpm_sclk active state (MHz)",
    "memory_clock_mhz": "AMDGPU sysfs pp_dpm_mclk active state (MHz)",
    "temperature_c": "GPU hwmon temp1_input (m°C → °C)",
    "power_w": "GPU hwmon power1_average (µW → W)",
}
NVIDIA_COLUMNS = {
    "utilization.gpu": "gpu_percent",
    "memory.total": "vram_total_bytes",
    "memory.used": "vram_used_bytes",
    "memory.free": "vram_available_bytes",
    "clocks.gr": "gpu_clock_mhz",
    "clocks.mem": "memory_clock_mhz",
    "temperature.gpu": "temperature_c",
    "power.draw": "power_w",
    "utilization.encoder": "encode_percent",
    "utilization.decoder": "decode_percent",
}


@dataclass(frozen=True)
class GPU:
    card: str
    device: Path
    vendor_id: str | None
    model_id: str | None
    driver: str | None

    @property
    def vendor(self) -> str | None:
        return {"0x1002": "AMD", "0x10de": "NVIDIA", "0x8086": "Intel"}.get(self.vendor_id)

    def metadata(self) -> dict:
        driver_version = read_text(Path("/sys/module") / self.driver / "version") if self.driver else None
        address = self.device.name
        return {"vendor": self.vendor, "model_id": self.model_id, "drm_card": self.card,
                "pci_address": address if re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", address) else None,
                "driver": self.driver, "driver_version": driver_version}


def gpus(root: Path = DRM) -> list[GPU]:
    result = []
    for card in sorted(root.glob("card*")):
        if not re.fullmatch(r"card\d+", card.name) or not (card / "device").exists():
            continue
        device = (card / "device").resolve()
        driver = device / "driver"
        result.append(GPU(card.name, device, read_text(device / "vendor"),
                          read_text(device / "device"), driver.resolve().name if driver.exists() else None))
    return result


def select_gpu(options: list[GPU], selection: str) -> GPU | None:
    if selection:
        return next((gpu for gpu in options if selection in (gpu.card, gpu.device.name)), None)
    if len(options) == 1:
        return options[0]
    # The largest dedicated memory pool is a default selection, not a claim about the active renderer.
    sizes = [(number(read_text(gpu.device / "mem_info_vram_total")) or 0, gpu) for gpu in options]
    largest = max((size for size, _ in sizes), default=0)
    winners = [gpu for size, gpu in sizes if size == largest and size > 0]
    return winners[0] if len(winners) == 1 else None


def _nvidia_metrics(gpu: GPU) -> dict:
    query = ",".join(NVIDIA_COLUMNS)
    output = command("nvidia-smi", "-i", gpu.device.name, f"--query-gpu={query}",
                     "--format=csv,noheader,nounits")
    if not output:
        return {}
    row = next(csv.reader(output.splitlines()), [])
    if len(row) != len(NVIDIA_COLUMNS) or len(output.splitlines()) != 1:
        return {}
    values = {}
    for key, raw in zip(NVIDIA_COLUMNS.values(), row):
        value = number(raw.strip())
        if value is not None and (not key.endswith("_percent") or value <= 100):
            values[key] = int(value * 2**20) if key.endswith("_bytes") else value
    return values


def _clock(path: Path) -> int | None:
    value = read_text(path) or ""
    match = re.search(r"(\d+)\s*MHz\s+\*", value, re.IGNORECASE)
    return int(match[1]) if match else None


def _sysfs_metrics(gpu: GPU) -> dict:
    device = gpu.device
    values = {
        "gpu_percent": number(read_text(device / "gpu_busy_percent")),
        "video_percent": number(read_text(device / "vcn_busy_percent")) if gpu.driver == "amdgpu" else None,
        "vram_total_bytes": number(read_text(device / "mem_info_vram_total")),
        "vram_used_bytes": number(read_text(device / "mem_info_vram_used")),
        "gpu_clock_mhz": _clock(device / "pp_dpm_sclk"),
        "memory_clock_mhz": _clock(device / "pp_dpm_mclk"),
    }
    if gpu.vendor == "Intel":
        paths = Path("/sys/class/drm") / gpu.card
        values["gpu_clock_mhz"] = number(read_text(paths / "gt_cur_freq_mhz"))
        if values["gpu_clock_mhz"] is None:
            # Only use a single GT's clock when there is no ambiguity about the tile.
            frequencies = list(paths.glob("device/tile*/gt*/freq0/cur_freq"))
            if len(frequencies) == 1:
                values["gpu_clock_mhz"] = number(read_text(frequencies[0]))
    for hwmon in sorted(device.glob("hwmon/hwmon*")):
        temperature = number(read_text(hwmon / "temp1_input"))
        power = number(read_text(hwmon / "power1_average"))
        if temperature is not None and "temperature_c" not in values:
            values["temperature_c"] = temperature / 1000
        if power is not None and "power_w" not in values:
            values["power_w"] = power / 1e6
    total, used = values["vram_total_bytes"], values["vram_used_bytes"]
    if total is not None and used is not None and total >= used:
        values["vram_available_bytes"] = total - used
    return {key: value for key, value in values.items()
            if value is not None and (not key.endswith("_percent") or value <= 100)}


def vulkan_devices() -> dict:
    """Read Vulkan driver information once, retaining only unambiguous model matches."""
    output = command("vulkaninfo", "--summary", timeout=1.5)
    if not output:
        return {}
    matches = {}
    for section in re.split(r"^GPU\d+:\s*$", output, flags=re.MULTILINE)[1:]:
        values = dict(re.findall(r"^\s*(vendorID|deviceID|deviceName|driverName|driverInfo)"
                                 r"[^\S\n]*=[^\S\n]*([^\n]+)", section, re.MULTILINE))
        key = tuple(values.get(name, "").strip().lower() for name in ("vendorID", "deviceID"))
        if not all(re.fullmatch(r"0x[0-9a-f]{4,8}", part) for part in key):
            continue
        metadata = {}
        for field, label in (("deviceName", "reported_model_name"), ("driverName", "vulkan_driver"),
                             ("driverInfo", "vulkan_driver_info")):
            value = values.get(field, "").strip()
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .+_()\-]{0,119}", value):
                metadata[label] = value
        if key not in matches:
            matches[key] = metadata
        elif matches[key] != metadata:
            matches[key] = {}
    return matches


class Graphics:
    def __init__(self, selection: str):
        self.selection = selection
        self.vulkan = None

    def device(self) -> GPU | None:
        return select_gpu(gpus(), self.selection)

    def sample(self, now: float) -> list[tuple[str, dict]]:
        gpu = self.device()
        if gpu is None:
            return [("gpu", {"available": False})]
        if self.vulkan is None:
            self.vulkan = vulkan_devices()
        metrics = _sysfs_metrics(gpu)
        sources = {key: SYSFS_SOURCES[key] for key in metrics}
        if gpu.driver == "amdgpu" and "power_w" in metrics:
            sources["power_w"] = "AMDGPU hwmon power1_average (SoC µW → W; includes CPU on APUs)"
        if gpu.vendor == "Intel" and "gpu_clock_mhz" in metrics:
            sources["gpu_clock_mhz"] = "Intel DRM sysfs GT clock (MHz)"
        if gpu.vendor == "NVIDIA":
            nvidia = _nvidia_metrics(gpu)
            metrics.update(nvidia)
            sources.update({key: f"nvidia-smi {column}" for column, key in NVIDIA_COLUMNS.items() if key in nvidia})
            if {"vram_used_bytes", "vram_total_bytes"} & nvidia.keys() and "vram_available_bytes" not in nvidia:
                # Avoid combining two VRAM accounting interfaces in one derived value.
                metrics.pop("vram_available_bytes", None)
                sources.pop("vram_available_bytes", None)
        device = {**gpu.metadata(), **self.vulkan.get((gpu.vendor_id, gpu.model_id), {})}
        return [("gpu", {"available": bool(metrics), "device": device, "metric_sources": sources, **metrics})]


def drm_process(pid: int, gpu: GPU, proc: Path = Path("/proc")) -> dict:
    """Read process-owned DRM client data, coalescing duplicate descriptors."""
    clients = {}
    try:
        for entry in (proc / str(pid) / "fdinfo").iterdir():
            text = read_text(entry)
            if not text:
                continue
            info = {key: value.strip() for key, _, value in (line.partition(":") for line in text.splitlines())}
            if info.get("drm-pdev", "").strip() == gpu.device.name and info.get("drm-client-id"):
                clients[info["drm-client-id"].strip()] = info
    except OSError:
        return {}
    memory = 0
    observed_memory = False
    engines = {}
    for client, info in clients.items():
        for key, value in info.items():
            if re.fullmatch(r"drm-(?:resident-vram\d*|memory-vram)", key):
                if key == "drm-memory-vram" and "drm-resident-vram" in info:
                    continue
                match = re.fullmatch(r"\s*(\d+)\s+(KiB|MiB)", value)
                if match:
                    observed_memory = True
                    memory += int(match[1]) * (1024 if match[2] == "KiB" else 2**20)
            elif re.fullmatch(r"drm-engine-(?:enc(?:ode)?|dec(?:ode)?|video(?:-enhance)?)\d*", key):
                match = re.fullmatch(r"\s*(\d+)\s+ns", value)
                if match:
                    engines[f"{client}/{key.removeprefix('drm-engine-')}"] = int(match[1])
    result = {"counters": engines} if engines else {}
    if observed_memory and len(clients) == 1:
        result["vram_bytes"] = memory
    return result
