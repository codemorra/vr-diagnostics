import json

from vr_diagnostics.sources import audio


def graph(cookie=1, *, driver_serial=100, driver_state="running", node_state="running", link_state="active"):
    def item(kind, info, object_id=0):
        return {"type": f"PipeWire:Interface:{kind}", "id": object_id, "info": info}

    def node(object_id, serial, media_class, state):
        return item("Node", {"state": state, "error": "private error message",
                             "props": {"object.serial": serial, "media.class": media_class,
                                       "node.name": "Private device"}}, object_id)

    def link(serial, output_id):
        return item("Link", {"state": link_state, "input-node-id": 40, "output-node-id": output_id,
                             "props": {"object.serial": serial}})

    return json.dumps([
        item("Core", {"cookie": cookie, "user-name": "Private user"}),
        node(40, driver_serial, "Audio/Sink", driver_state),
        node(42, 102, "Stream/Output/Audio", node_state),
        node(43, 103, "Video/Source", "running"),
        link(104, 42),
        link(105, 43),
    ])


def counters(count):
    header = "S   ID  QUANT   RATE    WAIT    BUSY   W/Q   B/Q  ERR FORMAT           NAME"
    def row(node, error_count, name, format="F32P 2 48000"):
        return f"R {node:4d}   1024  48000  12.0us   4.0us  0.01  0.00  {error_count:3d} {format:>16} {name}"

    return "\n".join([
        header, row(40, 99, "Private device"),
        header, row(40, count, "Private device"), row(42, 80, " + Private stream"),
        row(43, 70, "Private camera", "RGB 1920x1080"),
    ])


def test_pipewire_samples_audio_graph_and_compares_only_continuous_driver_counters(monkeypatch):
    dumps = iter([
        graph(),
        graph(node_state="error", link_state="error"),
        graph(node_state="error", link_state="error"),
        graph(),  # Counter reset on the same node.
        graph(driver_serial=200),  # Reused global ID belongs to a different node.
        graph(cookie=2, driver_serial=200),  # New daemon, including reused serials.
        None,
        graph(cookie=2, driver_serial=200),
    ])
    top = iter(map(counters, (50, 52, 52, 1, 8, 20, 23)))
    monkeypatch.setattr(audio, "which", lambda tool: tool)
    monkeypatch.setattr(audio, "command", lambda tool, *args, timeout: next(dumps if tool == "pw-dump" else top))
    source = audio.PipeWireAudio()

    baseline, = source.sample(0)
    assert baseline == ("pipewire_audio", {"available": True, "audio_nodes": 2, "nodes_in_error": 0,
                                           "links_in_error": 0, "active_links": 1,
                                           "counter_status": "sampled", "counter_nodes": 1})
    sample, graph_error, links_changed, increase = source.sample(5)
    assert sample[1]["xrun_error_delta"] == 2
    assert sample[1]["comparable_counter_nodes"] == 1
    assert graph_error == ("pipewire_event", {"kind": "pipewire_graph_error", "nodes": 1, "links": 1,
                                             "duration_seconds": 5})
    assert links_changed == ("pipewire_event", {"kind": "pipewire_active_links_changed", "activated": 0,
                                               "deactivated": 1, "duration_seconds": 5})
    assert increase == ("pipewire_event", {"kind": "pipewire_xrun_error_increase", "count": 2,
                                         "driver_nodes": 1, "duration_seconds": 5})
    assert "Private" not in json.dumps([baseline, sample, graph_error, links_changed, increase])

    unchanged, = source.sample(10)
    assert unchanged[1]["xrun_error_delta"] == 0
    for now in (15, 20, 25):
        state = source.sample(now)[0][1]
        assert "xrun_error_delta" not in state
    assert source.sample(30) == [("pipewire_audio", {"available": False})]
    assert "xrun_error_delta" not in source.sample(35)[0][1]


def test_pipewire_is_optional_and_distinguishes_missing_graph_and_counters(monkeypatch):
    monkeypatch.setattr(audio, "which", lambda tool: None)
    source = audio.PipeWireAudio()
    assert source.sample(0) == [("pipewire_audio", {"available": False})]
    assert source.sample(5) == []

    monkeypatch.setattr(audio, "which", lambda tool: tool if tool == "pw-dump" else None)
    monkeypatch.setattr(audio, "command", lambda tool, *, timeout: graph())
    state = audio.PipeWireAudio().sample(0)[0][1]
    assert state["available"]
    assert state["counter_status"] == "unavailable"
    assert "xrun_error_delta" not in state

    monkeypatch.setattr(audio, "which", lambda tool: tool)
    monkeypatch.setattr(audio, "command", lambda tool, *args, timeout: graph() if tool == "pw-dump" else None)
    assert audio.PipeWireAudio().sample(0)[0][1]["counter_status"] == "unavailable"

    monkeypatch.setattr(audio, "command", lambda tool, *args, timeout: graph() if tool == "pw-dump" else "")
    assert audio.PipeWireAudio().sample(0)[0][1]["counter_status"] == "no_measurement"

    monkeypatch.setattr(audio, "command", lambda tool, *, timeout: graph(driver_state="idle", node_state="idle"))
    assert audio.PipeWireAudio().sample(0)[0][1]["counter_status"] == "no_running_audio_nodes"
