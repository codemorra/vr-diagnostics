import pytest

from vr_diagnostics.config import Settings, load_settings, save_settings
from vr_diagnostics.session import Session, records


def test_session_is_readable_during_recording_and_ends_with_summary(tmp_path):
    session = Session(tmp_path, {"application_version": "test"}, sync_interval=10)
    session.write("marker", {}, at=session.start_monotonic + 1)
    assert [item["event"] for item in records(session.path)] == ["session_started", "marker"]
    session.finish()

    start, marker, end = records(session.path)
    assert start["data"]["schema_version"] == 1
    assert start["timestamp"].endswith("+00:00")
    assert marker["elapsed_seconds"] == 1
    assert end["data"]["event_counts"] == {"session_started": 1, "marker": 1}


def test_partial_last_line_preserves_complete_records(tmp_path):
    session = Session(tmp_path, {}, sync_interval=10)
    session.close()
    with session.path.open("ab") as stream:
        stream.write(b'{"event":"mark')
    assert [item["event"] for item in records(session.path)] == ["session_started"]


def test_toml_roundtrip_and_validation(tmp_path):
    path = tmp_path / "config.toml"
    settings = Settings(session_dir='sessions "VR"', network_usb_id="1234:abcd", frame_interval=0.1)
    save_settings(path, settings)
    assert load_settings(path) == settings

    path.write_text("frame_interval = nan\n")
    with pytest.raises(ValueError, match="frame_interval"):
        load_settings(path)
