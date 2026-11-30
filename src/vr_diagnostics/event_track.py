"""Interactive PyQtGraph event lane for the session analysis."""

from bisect import bisect_left, bisect_right
from collections import defaultdict

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QMenu
import pyqtgraph as pg

from .diagnostics import AUDIO_DROP, STEAM_AUDIO_EVENTS, attribution_value
from .event_display import SEVERITY_ORDER, event_time, event_tooltip


LANES = (
    ("Frame", {"frame_anomaly", "frame_gap"}),
    ("SteamVR / driver", {"steamvr_event", "kernel_event", "source_error"}),
    ("Network / memory", {"network_event", "memory_event"}),
    ("Audio", {"pipewire_event"}),
    ("Marker", {"marker"}),
)
LANE_INDEX = {event: index for index, (_, kinds) in enumerate(LANES) for event in kinds}
STYLES = {
    "repeat_one": ("o", "#918474"),
    "repeat_many": ("s", "#b36929"),
    "gpu": ("d", "#b83940"),
    "client": ("t1", "#8e429f"),
    "gap": ("x", "#926034"),
    "compositor": ("+", "#86604e"),
    "driver": ("s", "#8e55a0"),
    "network": ("d", "#158063"),
    "memory": ("t1", "#857016"),
    "marker": ("p", "#237096"),
}
SEVERITY_SIZE = {"Unknown": 8, "Information": 6, "Warning": 10, "Critical": 14}
GROUP_DISTANCE_PX = 16

LEGEND = (
    "● Single repeat   ■ Multiple repeats   ◆ GPU budget   ▲ Client interval   × Capture gap   + Other compositor\n"
    "⬢ Group (click to choose an event)   ·   Larger symbols highlight warnings and critical timings"
)


class EventTrack(pg.PlotItem):
    """Keep all events selectable while grouping overlapping symbols in screen space."""

    event_selected = Signal(int)

    def __init__(self, events, appearances):
        super().__init__()
        self.events = events
        self.appearances = appearances
        self.menu = None
        self.lanes = defaultdict(list)
        self.showGrid(x=True, alpha=0.2)
        self.getAxis("left").setWidth(160)
        self.getAxis("left").setTicks([[(i, lane) for i, (lane, _) in enumerate(LANES)]])
        self.setYRange(-0.5, len(LANES) - 0.5, padding=0)
        self.setMouseEnabled(y=False)
        ranges = defaultdict(list)
        for index, event in enumerate(events):
            kind = event.data.get("kind")
            audio = kind in STEAM_AUDIO_EVENTS or (
                kind == "problem_attribution" and attribution_value(event.data, AUDIO_DROP)
            )
            lane = LANE_INDEX["pipewire_event" if audio else event.event]
            self.lanes[lane].append(index)
            if event.start != event.end:
                ranges[lane].extend((event.start, event.end))
        for lane, xs in ranges.items():
            self.plot(xs, [lane] * len(xs), pen=pg.mkPen((110, 130, 140, 115), width=2), connect="pairs")

        self.spots = pg.ScatterPlotItem(hoverable=True, tip=self.tooltip, hoverPen=pg.mkPen("#263e56"))
        self.spots.sigClicked.connect(self.clicked)
        self.addItem(self.spots, ignoreBounds=True)
        view = self.getViewBox()
        view.sigXRangeChanged.connect(self.refresh)
        view.sigResized.connect(self.refresh)

    def refresh(self, *_):
        view = self.getViewBox()
        left, right = view.viewRange()[0]
        separation = GROUP_DISTANCE_PX * (right - left) / max(1, view.width())
        spots = []

        def time_at(index):
            return self.events[index].end

        for lane, indices in self.lanes.items():
            first = bisect_left(indices, left, key=time_at)
            stop = bisect_right(indices, right, key=time_at)
            while first < stop:
                x = time_at(indices[first])
                end = bisect_right(indices, x + separation, first + 1, stop, key=time_at)
                group = tuple(indices[first:end])
                style = self.appearances[max(group, key=self.severity)]
                symbol, color = STYLES[style.kind]
                size = SEVERITY_SIZE[style.severity]
                if len(group) > 1:
                    symbol = "h"
                    size = max(8, size)
                    if style.severity in {"Information", "Unknown"}:
                        color = "#758391"
                spots.append({"pos": (x, lane), "data": group, "symbol": symbol, "size": size,
                              "brush": color, "pen": pg.mkPen(color)})
                first = end
        self.spots.setData(spots=spots)

    def severity(self, index):
        return SEVERITY_ORDER[self.appearances[index].severity]

    def tooltip(self, x, y, data):
        if len(data) == 1:
            index = data[0]
            return event_tooltip(self.events[index], self.appearances[index])
        top = sorted(data, key=self.severity, reverse=True)[:3]
        lines = [f"{len(data)} events in this group"]
        for index in top:
            style = self.appearances[index]
            lines.append(f"{event_time(self.events[index])} s · {style.title} · {style.severity}")
        lines.append("Click the group to inspect any event.")
        return "\n".join(lines)

    def clicked(self, _scatter, points, mouse_event):
        indices = tuple(dict.fromkeys(index for point in points for index in point.data()))
        if len(indices) == 1:
            self.event_selected.emit(indices[0])
        elif indices:
            self.menu = QMenu(self.getViewWidget())
            self.menu.setToolTipsVisible(True)
            self.menu.aboutToHide.connect(self.menu.deleteLater)
            for number, index in enumerate(sorted(indices), 1):
                event, style = self.events[index], self.appearances[index]
                action = self.menu.addAction(f"{number}. {event_time(event)} s · {style.title}")
                action.setToolTip(event_tooltip(event, style))
                action.triggered.connect(lambda checked=False, index=index: self.event_selected.emit(index))
            self.menu.popup(mouse_event.screenPos().toPoint())
