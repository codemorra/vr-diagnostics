"""Read aggregate system audio diagnostics from the user's PipeWire instance."""

from dataclasses import dataclass
import json
import re
from shutil import which

from .linux import command


PIPEWIRE_INTERVAL = 5.0
NODE_STATES = {"creating", "suspended", "idle", "running", "error"}
LINK_STATES = {"error", "unlinked", "init", "negotiating", "allocating", "paused", "active"}
TOP_HEADER = "S ID QUANT RATE WAIT BUSY W/Q B/Q ERR FORMAT NAME".split()
TOP_ROW = re.compile(
    r"^\s*[RtT]\s+([0-9]+)\s+[0-9]+\s+([0-9]+)\s+"
    r"\S+\s+\S+\s+\S+\s+\S+\s+([0-9]+) (.{16}) (.*)$"
)


@dataclass
class Graph:
    cookie: int
    nodes: dict[int, tuple[int, str]]
    links: dict[int, str]


def _graph(output: str | None) -> Graph | None:
    if not output:
        return None
    try:
        objects = json.loads(output)
    except ValueError:
        return None
    if not isinstance(objects, list):
        return None

    cookie = None
    nodes = {}
    links = []
    for item in objects:
        if not isinstance(item, dict) or not isinstance(info := item.get("info"), dict):
            continue
        kind = item.get("type")
        if kind == "PipeWire:Interface:Core":
            cookie = info.get("cookie")
            continue
        props = info.get("props")
        if not isinstance(props, dict) or type(serial := props.get("object.serial")) is not int:
            continue
        state = info.get("state")
        if kind == "PipeWire:Interface:Node":
            media_class = props.get("media.class")
            if (isinstance(media_class, str)
                    and media_class.startswith(("Audio/", "Stream/Input/Audio", "Stream/Output/Audio"))
                    and type(node_id := item.get("id")) is int
                    and isinstance(state, str) and state in NODE_STATES):
                nodes[node_id] = serial, state
        elif kind == "PipeWire:Interface:Link" and isinstance(state, str) and state in LINK_STATES:
            links.append((serial, state, info.get("input-node-id"), info.get("output-node-id")))
    if type(cookie) is not int:
        return None
    audio_links = {serial: state for serial, state, input_id, output_id in links
                   if type(input_id) is int and type(output_id) is int and input_id in nodes and output_id in nodes}
    return Graph(cookie, nodes, audio_links)


def _driver_counters(output: str, graph: Graph) -> dict[int, int]:
    """Select active audio drivers from the last complete pw-top refresh."""
    counters = {}
    started = False
    for line in output.splitlines():
        if line.split() == TOP_HEADER:
            counters = {}
            started = True
            continue
        if not started or (row := TOP_ROW.match(line)) is None:
            continue
        node_id, rate, count = map(int, row.group(1, 2, 3))
        node = graph.nodes.get(node_id)
        # Followers can display their driver's counter. Use only driver rows.
        if node and node[1] == "running" and rate > 0 and not row[5].startswith((" + ", " = ")):
            counters[node[0]] = count
    return counters


class PipeWireAudio:
    """Poll audio graph state and compare driver error counters within one daemon lifetime."""

    def __init__(self):
        self.dump = which("pw-dump")
        self.top = which("pw-top")
        self.available = None
        self.previous = None
        self.counters = {}
        self.previous_at = None

    def sample(self, now: float) -> list[tuple[str, dict]]:
        graph = _graph(command(self.dump, timeout=1.0)) if self.dump else None
        if graph is None:
            self.previous = None
            self.counters = {}
            self.previous_at = None
            if self.available is False:
                return []
            self.available = False
            return [("pipewire_audio", {"available": False})]

        self.available = True
        data = {
            "available": True,
            "audio_nodes": len(graph.nodes),
            "nodes_in_error": sum(state == "error" for _, state in graph.nodes.values()),
            "links_in_error": sum(state == "error" for state in graph.links.values()),
            "active_links": sum(state == "active" for state in graph.links.values()),
        }
        events = [("pipewire_audio", data)]
        status, counters = self._read_counters(graph)
        data.update(counter_status=status, counter_nodes=len(counters))
        if self.previous and self.previous.cookie == graph.cookie and now > self.previous_at:
            duration = now - self.previous_at
            self._graph_events(graph, self.previous, duration, events)
            deltas = [value - self.counters[serial] for serial, value in counters.items()
                      if serial in self.counters and value >= self.counters[serial]]
            if deltas:
                delta = sum(deltas)
                data.update(comparable_counter_nodes=len(deltas), xrun_error_delta=delta,
                            counter_duration_seconds=duration)
                if delta:
                    events.append(("pipewire_event", {
                        "kind": "pipewire_xrun_error_increase", "count": delta,
                        "driver_nodes": len(deltas), "duration_seconds": duration,
                    }))

        self.previous, self.counters, self.previous_at = graph, counters, now
        return events

    def _read_counters(self, graph: Graph) -> tuple[str, dict[int, int]]:
        if not self.top:
            return "unavailable", {}
        if not any(state == "running" for _, state in graph.nodes.values()):
            return "no_running_audio_nodes", {}
        output = command(self.top, "--batch-mode", "--iterations=2", timeout=2.0)
        if output is None:
            return "unavailable", {}
        counters = _driver_counters(output, graph)
        return ("sampled" if counters else "no_measurement"), counters

    @staticmethod
    def _graph_events(graph: Graph, previous: Graph, duration: float, events: list[tuple[str, dict]]) -> None:
        previous_nodes = dict(previous.nodes.values())
        node_errors = sum(state == "error" and previous_nodes.get(serial) != "error"
                          for serial, state in graph.nodes.values())
        link_errors = sum(state == "error" and previous.links.get(serial) != "error"
                          for serial, state in graph.links.items())
        if node_errors or link_errors:
            events.append(("pipewire_event", {
                "kind": "pipewire_graph_error", "nodes": node_errors, "links": link_errors,
                "duration_seconds": duration,
            }))
        active = {serial for serial, state in graph.links.items() if state == "active"}
        old_active = {serial for serial, state in previous.links.items() if state == "active"}
        if active != old_active:
            events.append(("pipewire_event", {
                "kind": "pipewire_active_links_changed", "activated": len(active - old_active),
                "deactivated": len(old_active - active), "duration_seconds": duration,
            }))
