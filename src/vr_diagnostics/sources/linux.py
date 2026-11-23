"""Small helpers for read-only Linux interfaces."""

import math
import os
from pathlib import Path
import subprocess


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(errors="replace").strip()
    except OSError:
        return None


def number(value: str | None) -> int | float | None:
    if value is None:
        return None
    try:
        result = int(value) if "." not in value else float(value)
        return result if 0 <= result < math.inf else None
    except ValueError:
        return None


def command(*args: str, timeout: float = 2.0) -> str | None:
    try:
        result = subprocess.run(
            args, capture_output=True, encoding="utf-8", errors="replace",
            timeout=timeout, env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None
