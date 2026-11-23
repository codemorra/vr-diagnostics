from importlib.metadata import version
from pathlib import Path
import subprocess
import sys


def test_installed_cli_reports_version():
    cli = Path(sys.executable).with_name("vr-diagnostics")
    result = subprocess.run(
        [str(cli), "--version"], capture_output=True, text=True, check=True
    )

    assert result.stdout.strip() == f"vr-diagnostics {version('vr-diagnostics')}"
