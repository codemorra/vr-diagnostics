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
    assert records[0]["data"]["application_version"] == version("vr-diagnostics")
    assert records[-1]["event"] == "session_ended"
    assert records[-1]["data"]["event_counts"]["marker"] == 1
    assert not any(record["event"] == "source_error" for record in records)


def test_cli_report_and_compare_distinguish_reported_values_from_missing_coverage(tmp_path):
    from datetime import UTC, datetime, timedelta

    from vr_diagnostics.session import Session

    start = datetime(2026, 1, 1, tzinfo=UTC)

    def session(duration, *, drop_count=None):
        recording = Session(tmp_path, {"steamvr": {"build_id": "1000"},
                                       "sources": {"steamvr_logs": True}}, sync_interval=300,
                            started=(0, start.isoformat()))

        def write(event, at, data):
            recording.write(event, data, at=at, timestamp=(start + timedelta(seconds=at)).isoformat())

        if drop_count is not None:
            write("steamvr_event", 15, {
                "kind": "problem_attribution", "report_scope": "reported_window", "window_seconds": 10,
                "source_timestamp": (start + timedelta(seconds=11)).isoformat(),
                "causes": {"AudioClientDrop": drop_count},
            })
            write("pipewire_audio", 15, {
                "available": True, "counter_status": "sampled", "xrun_error_delta": 0, "counter_duration_seconds": 5,
            })
        else:
            write("steamvr_event", 15, {"kind": "problem_attribution", "report_scope": "unknown_window",
                                       "causes": {"NetworkSlow": 10}})
        write("session_ended", duration, {})
        recording.close()
        return recording.path

    a = session(30, drop_count=3)
    b = session(60)
    c = session(75, drop_count=2)
    cli = Path(sys.executable).with_name("vr-diagnostics")

    def run(subcommand, *paths):
        return subprocess.run([str(cli), subcommand, *map(str, paths)],
                              capture_output=True, text=True, check=True).stdout

    report = run("report", a)
    assert "Reports 1 | Reported sum 3 | Max 3 | Mean 3.00 | 18.00 per covered min" in report
    assert "PipeWire combined XRUN/error increase  0" in report
    compare = run("compare", a, b)
    assert "not reported" in next(line for line in compare.splitlines() if "AudioClientDrop" in line)
    assert "not recorded" in next(line for line in compare.splitlines() if "PipeWire system audio" in line)
    rates = run("compare", a, c)
    assert "18.00" in rates and "12.00" in rates
