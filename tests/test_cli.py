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


def test_cli_records_and_marks_a_session(tmp_path):
    import json
    import os
    import signal
    import time

    cli = Path(sys.executable).with_name("vr-diagnostics")
    env = {**os.environ, "XDG_CONFIG_HOME": str(tmp_path)}
    with subprocess.Popen(
        [str(cli), "record", "--output-directory", str(tmp_path)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env,
    ) as process:
        try:
            deadline = time.monotonic() + 12
            paths = []
            while not paths and process.poll() is None and time.monotonic() < deadline:
                paths = list(tmp_path.glob("*.jsonl"))
                time.sleep(0.02)
            assert len(paths) == 1
            process.send_signal(signal.SIGUSR1)
            process.send_signal(signal.SIGINT)
            _, errors = process.communicate(timeout=8)
            assert process.returncode == 0, errors
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

    records = [json.loads(line) for line in paths[0].read_text().splitlines()]
    assert records[0]["event"] == "session_started"
    assert records[-1]["event"] == "session_ended"
    assert records[-1]["data"]["event_counts"]["marker"] == 1
    assert not any(record["event"] == "source_error" for record in records)
