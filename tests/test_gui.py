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


def test_analysis_stacks_independent_plots_and_syncs_event_navigation(tmp_path, monkeypatch):
    pytest.importorskip("pyqtgraph")
    from PySide6.QtWidgets import QApplication, QTreeWidgetItem
    from PySide6.QtCore import Qt

    from vr_diagnostics.gui import Window

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    window = Window(tmp_path / "settings.toml")
    window.show()
    analysis = window.analysis
    window.tabs.setCurrentWidget(analysis)
    try:
        analysis.series = {f"Metric {i}": [(10, i), (40, i + 1)] for i in range(3)}
        for index, box in enumerate(analysis.metric_boxes):
            label = f"Metric {index}"
            box.addItem(label, label)
        analysis.draw()
        app.processEvents()
        assert len(analysis.plots) == 4  # Event track and three metric plots.
        geometry = [plot.sceneBoundingRect() for plot in analysis.plots[1:]]
        assert [rect.top() for rect in geometry] == sorted({rect.top() for rect in geometry})
        assert [rect.left() for rect in geometry] == pytest.approx([geometry[0].left()] * 3)
        assert [rect.width() for rect in geometry] == pytest.approx([geometry[0].width()] * 3)
        assert [plot.viewRange()[0] for plot in analysis.plots] == [[9.95, 40.05]] * 4

        analysis.plots[2].setXRange(20, 25, padding=0)
        assert [plot.viewRange()[0] for plot in analysis.plots] == [[20, 25]] * 4
        analysis.plots[3].getViewBox().translateBy(x=2)
        assert [plot.viewRange()[0] for plot in analysis.plots] == [[22, 27]] * 4

        event = QTreeWidgetItem(["32", "Marker", "marker"])
        event.setData(0, Qt.ItemDataRole.UserRole, (32.0, 32.0))
        analysis.events.addTopLevelItem(event)
        analysis.events.setCurrentItem(event)
        assert len(analysis.focus_items) == 4
        assert [plot.viewRange()[0] for plot in analysis.plots] == [[29, 35]] * 4
        analysis.reset_zoom()
        assert [plot.viewRange()[0] for plot in analysis.plots] == [[9.95, 40.05]] * 4
    finally:
        window.close()
