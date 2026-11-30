"""Identity matching shared by SteamVR collection and legacy analysis."""

from collections import deque
from datetime import datetime


class SteamEventDuplicates:
    """Match complementary log copies one-to-one using source time and technical identity."""

    def __init__(self):
        self.recent = deque(maxlen=2048)

    @staticmethod
    def _identity(data):
        return {key: value for key, value in data.items()
                if key not in ("source", "sources", "source_timestamp", "time_precision_seconds")}

    def duplicate(self, data: dict, observed: float) -> bool:
        while self.recent and observed - self.recent[0][0] > 5:
            self.recent.popleft()
        try:
            stamp = datetime.fromisoformat(data["source_timestamp"])
        except (TypeError, ValueError, KeyError):
            return False
        if stamp.tzinfo is None:
            return False
        source = data.get("source")
        if not source:
            return False
        identity = self._identity(data)
        strong = (data.get("kind") in {"problem_attribution", "audio_jitter_buffer_initialized",
                                       "audio_jitter_buffer_underflow", "audio_stream_state"}
                  or (data.get("kind") == "unexpected_video_frame_id"
                   and {"frame_id", "previous_frame_id"} <= data.keys())
                  or (data.get("kind") == "stream_reset" and "reset_counter" in data))
        matches = [
            (abs((stamp - other_stamp).total_seconds()), original, sources)
            for _, other_stamp, other_identity, original, sources in self.recent
            if other_identity == identity and source not in sources
        ]
        if matches:
            difference, original, sources = min(matches, key=lambda match: match[0])
            if difference <= (0.010 if strong else 0):
                sources.add(source)
                original["sources"] = sorted(sources)
                return True
        self.recent.append((observed, stamp, identity, data, {source}))
        return False
