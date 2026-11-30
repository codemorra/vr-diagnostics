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
        assert geometry[-1].bottom() >= 0.9 * analysis.graphics.viewport().height()
        assert min(plot.getViewBox().height() for plot in analysis.plots[1:]) > 30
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
        assert [plot.viewRange()[0] for plot in analysis.plots] == [[29.5, 34.5]] * 4
        analysis.reset_zoom()
        assert [plot.viewRange()[0] for plot in analysis.plots] == [[9.95, 40.05]] * 4
    finally:
        window.close()


def test_event_track_clicks_select_single_and_overlapping_rows(tmp_path, monkeypatch):
    pytest.importorskip("pyqtgraph")
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from vr_diagnostics.event_track import LANE_INDEX
    from vr_diagnostics.gui import Window
    from vr_diagnostics.session import Session

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    session = Session(tmp_path, {}, sync_interval=300, started=(0, "2026-01-01T00:00:00+00:00"))
    session.write("frame_anomaly", {"frame_index": 1, "previous_frame_scanouts": 1}, at=5)
    session.write("frame_anomaly", {"frame_index": 2, "previous_frame_scanouts": 2}, at=5)
    session.write("frame_anomaly", {"frame_index": 3, "gpu_ms": 112.3, "budget_ms": 8.33}, at=5.01)
    session.write("marker", {}, at=15)
    session.close()
    window = Window(tmp_path / "settings.toml")
    window.show()
    try:
        window.open_recording(session.path)
        analysis = window.analysis
        wait_for(app, lambda: analysis.pending is None and analysis.events.topLevelItemCount() == 4)
        track = analysis.plots[0]
        analysis.sync_range(None, (3, 17))
        app.processEvents()
        assert {point.data() for point in track.spots.points()} == {(0, 1, 2), (3,)}

        def click_point(x, y):
            scene = track.getViewBox().mapViewToScene(QPointF(x, y))
            point = analysis.graphics.mapFromScene(scene)
            QTest.mouseMove(analysis.graphics.viewport(), point)
            QTest.mouseClick(analysis.graphics.viewport(), Qt.MouseButton.LeftButton, pos=point)
            app.processEvents()

        analysis.details.setCurrentWidget(analysis.summary)
        click_point(15, LANE_INDEX["marker"])
        assert analysis.details.currentWidget() is analysis.events
        assert analysis.events.currentItem() == analysis.events.topLevelItem(3)
        assert len(analysis.focus_items) == 4
        assert [plot.viewRange()[0] for plot in analysis.plots] == [[3, 17]] * 4
        assert "Session marker" in track.getViewBox().toolTip()

        click_point(5, 0)
        assert track.menu is not None and track.menu.isVisible()
        assert len(track.menu.actions()) == 3
        assert "3 events in this group" in track.tooltip(5, 0, (0, 1, 2))
        assert "112.30 ms" in track.menu.actions()[2].toolTip()
        track.menu.actions()[2].trigger()
        track.menu.close()
        item = analysis.events.topLevelItem(2)
        assert analysis.events.currentItem() == item
        assert analysis.focus_items[0][1].value() == 5.01
        assert [plot.viewRange()[0] for plot in analysis.plots] == [[3, 17]] * 4

        analysis.sync_range(None, (12, 14))
        QTest.mouseClick(analysis.events.viewport(), Qt.MouseButton.LeftButton,
                         pos=analysis.events.visualItemRect(item).center())
        for plot in analysis.plots:
            assert plot.viewRange()[0] == pytest.approx([4.01, 6.01])

        analysis.sync_range(None, (4.98, 5.03))
        assert {point.data() for point in track.spots.points()} == {(0, 1), (2,)}
    finally:
        window.close()


def test_recording_dashboard_streaming_modes_and_live_metrics(tmp_path, monkeypatch):
    pytest.importorskip("pyqtgraph")
    from PySide6.QtWidgets import QApplication, QGroupBox, QScrollArea

    from vr_diagnostics import gui
    from vr_diagnostics.session import Session

    class Recorder:
        exit_code = None

        def __init__(self):
            self.signals = []

        def poll(self):
            return self.exit_code

        def send_signal(self, sig):
            self.signals.append(sig)

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    config = tmp_path / "settings.toml"
    save_settings(config, Settings(session_dir=str(tmp_path)))
    child = Recorder()
    monkeypatch.setattr(gui.subprocess, "Popen", lambda *_args, **_kwargs: child)
    capture = gui.CaptureTab(config)
    capture.resize(520, 260)
    capture.show()
    app.processEvents()

    text = lambda field: capture.indicators[field].text()
    session = None
    try:
        assert capture.status.text() == "Idle"
        assert capture.start_button.isEnabled()
        assert [box.title() for box in capture.findChildren(QGroupBox)] == [
            "SteamVR / Streaming", "Rendering", "Network", "Hardware",
        ]
        assert capture.findChild(QScrollArea).verticalScrollBar().maximum() > 0
        capture.start()
        assert capture.status.text() == "Waiting for SteamVR"
        assert not capture.stop_button.isEnabled()
        session = Session(tmp_path, {}, 30, session_id=capture.session_id)
        steam = {"available": True, "version": "2.18.4", "headset_connected": True,
                 "runtime_reported_headset_model": "Test headset", "refresh_hz": 120}
        manual = {"bitrate_mode": "manual", "configured_target_mbps": 30,
                  "encoded_width_mode": "manual", "configured_encoded_width": 1216}
        session.write("steamvr", {**steam, "streaming": manual})
        capture.poll()
        assert capture.status.text() == "Waiting for SteamVR"
        assert text("SteamVR version") == "2.18.4"
        assert text("Headset") == "Test headset"
        assert text("Bitrate mode") == "Manual"
        assert text("Configured bitrate") == "30 Mbit/s"
        assert text("Dynamic target") == "—"
        assert text("Encoded video size") == "1216 px wide (configured)"
        assert text("Frame budget") == "8.33 ms"
        assert session.path.name in capture.session_label.text()
        assert capture.stop_button.isEnabled() and capture.mark_button.isEnabled()
        assert not capture.open_button.isEnabled()
        capture.mark()
        assert child.signals == [signal.SIGUSR1]

        configured_auto = {**manual, "bitrate_mode": "automatic", "encoded_width_mode": "automatic"}
        session.write("steamvr", {**steam, "refresh_hz": 90, "streaming": configured_auto})
        capture.poll()
        assert text("Bitrate mode") == "Automatic"
        assert text("Configured bitrate") == "—"
        assert text("Dynamic target") == "Unavailable"
        assert text("Encoded video size") == "Unavailable"
        assert text("Frame budget") == "11.11 ms"

        session.write("steamvr", {**steam, "streaming": {**configured_auto, "dynamic_target_mbps": 55}})
        session.write("vr_phase", {"phase": "waiting"})
        session.write("frame_status", {"available": True})
        frame = {"consecutive_frames": 60, "duration_seconds": 0.5, "phase": "waiting",
                 "previous_frame_scanouts": 3, "extra_presentations": 7, "flagged_frames": 2,
                 "metrics": {"gpu_ms": {"latest": 2.5, "max": 20}}}
        session.write("frames", frame)
        session.write("frame_anomaly", {"gpu_ms": 20})
        capture.poll()
        assert capture.status.text() == "Recording"
        app.processEvents()
        assert capture.info.height() >= capture.info.fontMetrics().height()
        dashboard_top = capture.findChild(QScrollArea).y()
        assert text("Dynamic target") == "55.0 Mbit/s"
        assert text("Compositor FPS") == "120.0"
        assert text("Current GPU frame time") == "2.50 ms"
        assert text("Frame repeats") == "3"
        assert text("Frame anomalies") == "2"
        assert text("Counter scope") == "Initializing / waiting"

        session.write("vr_phase", {"phase": "active_streaming"})
        session.write("frames", {**frame, "phase": "active_streaming", "previous_frame_scanouts": 5,
                                 "flagged_frames": 1, "metrics": {"gpu_ms": {"latest": 3, "max": 10}}})
        session.write("network", {"valid": True, "connected": True, "adapter_type": "wireless",
                                  "tx_mbps": 112.4, "rx_mbps": 1.8})
        session.write("wireless", {"available": True, "signal_dbm": -52,
                                   "tx_phy_mbps": 1730, "rx_phy_mbps": 1153})
        session.write("gpu", {"device": {"reported_model_name": "Test GPU A", "drm_card": "card1"},
                              "gpu_percent": 33, "video_percent": 66, "vram_used_bytes": 4 * 2**30})
        session.write("memory", {"ram_used_bytes": 16 * 2**30})
        capture.poll()
        capture.poll()
        assert text("Current GPU frame time") == "3.00 ms"
        assert text("Peak GPU frame time") == "20.00 ms"
        assert text("Frame repeats") == "5"
        assert text("Frame anomalies") == "1"
        assert text("Counter scope") == "Active Steam Link connection"
        assert text("Adapter") == "Wireless · Up"
        assert text("Adapter TX / RX") == "112.4 / 1.8 Mbit/s"
        assert text("WLAN signal") == "-52 dBm"
        assert text("WLAN TX / RX PHY") == "1730.0 / 1153.0 Mbit/s"
        assert text("GPU") == "Test GPU A · card1"
        assert text("Video engine (combined)") == "66.0%"
        assert text("Encode / decode") == "—"

        started = capture.started
        capture.started -= 5
        capture.poll()
        assert capture.status.text() == "Waiting for SteamVR"
        assert text("Current GPU frame time") == text("GPU utilization") == text("Adapter TX / RX") == "—"
        assert text("Peak GPU frame time") == "20.00 ms"
        capture.started = started

        session.write("network", {"valid": False, "connected": True, "adapter_type": "ethernet"})
        session.write("gpu", {"device": {"reported_model_name": "Test GPU B", "drm_card": "card2"},
                              "encode_percent": 15, "decode_percent": 10})
        session.write("steamvr", {"available": False})
        session.write("vr_phase", {"phase": "interrupted"})
        capture.poll()
        assert capture.status.text() == "Waiting for SteamVR"
        assert text("Bitrate mode") == "Unknown"
        assert text("Current GPU frame time") == "—"
        assert text("Adapter") == "Ethernet · Up"
        assert text("WLAN signal") == text("WLAN TX / RX PHY") == "—"
        assert text("Adapter TX / RX") == "—"
        assert text("GPU") == "Test GPU B · card2"
        assert text("Video engine (combined)") == "—"
        assert text("Encode / decode") == "15.0 / 10.0%"

        capture.stop()
        assert child.signals[-1] == signal.SIGINT
        assert not capture.stop_button.isEnabled()
        session.finish()
        child.exit_code = 0
        capture.poll()
        assert capture.status.text() == "Stopped"
        assert capture.info.text() == "Saved · Final session values"
        app.processEvents()
        assert capture.findChild(QScrollArea).y() == dashboard_top
        assert text("RAM used") == "16.00 GiB"
        assert text("Peak GPU frame time") == "20.00 ms"
        elapsed = capture.elapsed.text()
        capture.poll()
        assert capture.elapsed.text() == elapsed
        assert capture.start_button.isEnabled() and capture.open_button.isEnabled()
        assert not capture.mark_button.isEnabled()
    finally:
        if session is not None:
            session.close()
        capture.close()


def test_new_audio_diagnostics_metrics_and_event_tooltips_in_analysis(tmp_path, monkeypatch):
    pytest.importorskip("pyqtgraph")
    from PySide6.QtWidgets import QApplication

    from vr_diagnostics.diagnostics import PIPEWIRE_XRUNS, attribution_label
    from vr_diagnostics.event_track import LANE_INDEX
    from vr_diagnostics.gui import Window
    from vr_diagnostics.session import Session

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    session = Session(tmp_path, {}, sync_interval=300, started=(0, "2026-01-01T00:00:00+00:00"))
    session.write("steamvr_logs", {"available": True}, at=0)
    drop = {"kind": "problem_attribution", "report_scope": "unknown_window",
            "causes": {"AudioClientDrop": 2}, "source": "vrserver", "sources": ["driver_vrlink", "vrserver"]}
    session.write("steamvr_event", drop, at=4)
    session.write("pipewire_audio", {"available": True, "xrun_error_delta": 0, "counter_duration_seconds": 5}, at=5)
    session.close()

    window = Window(tmp_path / "settings.toml")
    window.show()
    try:
        window.capture._ingest({"event": "steamvr_logs", "data": {"available": True}, "elapsed_seconds": 0})
        window.capture._ingest({"event": "steamvr_event", "data": drop, "elapsed_seconds": 4})
        window.capture._display()
        assert window.capture.indicators["SteamVR diagnostics"].text() == "Logs available · Report received"
        assert window.capture.indicators["Last AudioClientDrop"].text() == "2 · unknown window"
        window.open_recording(session.path)
        analysis = window.analysis
        wait_for(app, lambda: analysis.pending is None and analysis.events.topLevelItemCount() == 1)
        label = attribution_label(("AudioClientDrop", "cause", "unknown_window"))
        assert analysis.metric_boxes[0].findData(label) >= 0
        assert analysis.metric_boxes[1].findData(PIPEWIRE_XRUNS) >= 0
        analysis.metric_boxes[0].setCurrentIndex(analysis.metric_boxes[0].findData(label))
        plot_item, = analysis.plots[1].listDataItems()
        assert plot_item.opts["pen"] is None
        assert analysis.plots[0].lanes[LANE_INDEX["pipewire_event"]] == [0]
        item = analysis.events.topLevelItem(0)
        assert item.text(3) == "driver_vrlink, vrserver"
        assert "Cause AudioClientDrop: 2" in item.toolTip(1)
    finally:
        window.close()
