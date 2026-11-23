"""Local TOML configuration and its shared validation rules."""

from dataclasses import asdict, dataclass, fields
import json
import math
import os
from pathlib import Path
import tempfile
import tomllib


def _xdg_directory(variable: str, fallback: str) -> Path:
    value = Path(os.environ.get(variable, ""))
    return value if value.is_absolute() else Path.home() / fallback


def config_path() -> Path:
    return _xdg_directory("XDG_CONFIG_HOME", ".config") / "vr-diagnostics/config.toml"


@dataclass(frozen=True)
class Settings:
    """Recording settings. Empty device selections enable automatic discovery."""

    session_dir: str = ""
    steamvr_dir: str = ""
    network_adapter: str = ""
    network_usb_id: str = ""
    gpu: str = ""
    frame_interval: float = 0.05
    network_interval: float = 0.5
    wireless_interval: float = 10.0
    gpu_interval: float = 1.0
    memory_interval: float = 10.0
    log_interval: float = 1.0
    sync_interval: float = 5.0
    memory_growth_mib: float = 256.0
    memory_growth_percent: float = 25.0
    memory_growth_seconds: float = 120.0

    @property
    def sessions(self) -> Path:
        if self.session_dir:
            return Path(self.session_dir).expanduser()
        return _xdg_directory("XDG_DATA_HOME", ".local/share") / "vr-diagnostics/sessions"

    @classmethod
    def from_values(cls, values: dict) -> "Settings":
        defaults = asdict(cls())
        for key, value in values.items():
            if key not in defaults:
                raise ValueError(f"Unknown setting: {key}")
            default = defaults[key]
            if isinstance(default, str):
                if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
                    raise ValueError(f"{key} must be a string without control characters")
            elif (
                type(value) not in (int, float)
                or value <= 0
                or value > 1e12
                or not math.isfinite(value)
                or (key.endswith("_interval") and not 0.01 <= value <= 3600)
            ):
                raise ValueError(f"Invalid value for {key}: {value!r}")
        if values.get("network_usb_id"):
            import re

            if not re.fullmatch(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{4}", values["network_usb_id"]):
                raise ValueError("network_usb_id must use the format vendor:product")
        return cls(**values)


def load_settings(path: Path) -> Settings:
    try:
        with path.open("rb") as stream:
            return Settings.from_values(tomllib.load(stream))
    except FileNotFoundError:
        return Settings()


def convert_setting(key: str, value: str) -> str | float:
    for field in fields(Settings):
        if field.name == key:
            return value if isinstance(field.default, str) else float(value)
    raise ValueError(f"Unknown setting: {key}")


def save_settings(path: Path, settings: Settings) -> None:
    """Atomically replace the local settings file with validated values."""
    values = asdict(settings)
    Settings.from_values(values)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temp_path = Path(stream.name)
            for key, value in values.items():
                stream.write(f"{key} = {json.dumps(value, ensure_ascii=False)}\n")
            stream.flush()
            os.fsync(stream.fileno())
        temp_path.replace(path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
