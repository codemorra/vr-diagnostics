"""Exercise the optional desktop interface without a display server."""

import signal
import time

import pytest

from vr_diagnostics.config import Settings, save_settings
from vr_diagnostics.session import records


def wait_for(app, predicate, seconds=8):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(0.02)
    pytest.fail("Timed out waiting for the desktop action")


def test_gui_records_analyzes_and_leaves_worker_running_on_close(tmp_path, monkeypatch):
    pytest.importorskip("pyqtgraph")
    from PySide6.QtWidgets import QApplication

    from vr_diagnostics.gui import Window

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    cfg = tmp_path / "config.toml"
    save_settings(cfg, Settings(session_dir=str(tmp_path)))
    window = Window(cfg)
    window.show()
    capture = window.capture
    capture.start()
    child = capture.child
    assert child is not None
    try:
        wait_for(app, lambda: capture.path is not None)
        capture.mark()
        wait_for(app, lambda: "marker" in capture.latest)
        path = capture.path
        window.open_recording(path)
        wait_for(app, lambda: window.analysis.pending is None)
        assert window.analysis.events.topLevelItemCount() == 1
        window.analysis.events.setCurrentItem(window.analysis.events.topLevelItem(0))
        assert window.analysis.focus_items
        assert "incomplete" in window.analysis.summary.toPlainText()

        window.close()
        assert child.poll() is None
        child.send_signal(signal.SIGINT)
        assert child.wait(timeout=8) == 0
        assert list(records(path))[-1]["event"] == "session_ended"
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        window.close()
