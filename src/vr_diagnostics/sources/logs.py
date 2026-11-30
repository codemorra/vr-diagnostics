"""Incremental and privacy-filtered SteamVR and kernel log sources."""

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import time

from ..steam_events import SteamEventDuplicates
from .attribution import extend_report, parse_attribution
from .linux import command
from .steamvr import discover


LOG_NAMES = ("vrserver", "driver_vrlink", "vrcompositor", "vrcompositor-linux")
STEAMVR_PATTERNS = {
    "unexpected_video_frame_id": r"\bframe id was not what we expected\b|\bUnexpected video frame id\b",
    "stream_reset": r"\bstream reset\b|\breset(?:ting)? (?:the )?video stream\b",
    "vulkan_video_error": r"\bVulkan[ _-]Video\b.{0,110}\b(?:err(?:or)?|fail(?:ed|ure)?)\b|\bVK_ERROR_VIDEO_[A-Z_]+",
    "encoder_error": r"\b(?:encoder|encod(?:e|ing))\b.{0,60}\b(?:error|fail(?:ed|ure))\b|\bfailed to encod(?:e|ing)\b",
    "decoder_error": r"\b(?:decoder|decod(?:e|ing))\b.{0,60}\b(?:error|fail(?:ed|ure))\b|\bfailed to decod(?:e|ing)\b",
    "stream_disconnected": r"\b(?:stream|client)\b.{0,45}\bdisconnect(?:ed|ion)\b|\blost (?:streaming )?connection\b",
    "stream_reconnected": r"\b(?:stream|client)\b.{0,45}\breconnect(?:ed|ion)\b|\bconnection restored\b",
}
AUDIO_JITTER_BUFFER = re.compile(r"^CAudioJitterBuffer (underflow\b|init:)", re.IGNORECASE)
AUDIO_STREAM_STATE = re.compile(
    r"^SVLAudioPipewire: (Sink \(input\)|Source \(output\)) stream \(-?\d+\)"
    r" state changed: (connecting|paused|streaming|unconnected)\s*$",
    re.IGNORECASE,
)
LOG_PREFIX = re.compile(r"^(?:\[(?:Info|Warning|Error|Debug)\]\s*-\s*)?(?:vrlink:\s*)?", re.IGNORECASE)
KERNEL_PATTERNS = {
    "video_engine_error": r"\b(?:VCN|NVENC|NVDEC|VCE|UVD|video engine)\b.{0,80}\b(?:error|fault|timeout|reset|fail(?:ed|ure))\b",
    "gpu_reset": r"\bGPU (?:has been )?reset\b|\bresetting (?:the )?GPU\b",
    "gpu_hang": r"\bGPU (?:hang|has fallen off the bus)\b|\bring \w+ timeout\b|\bjob timed out\b",
    "gpu_memory_fault": r"\b(?:VM|GPU|GPU page) fault\b|\b(?:VM|GPU)_FAULT\b",
    "gpu_driver_error": r"\[drm(?::[^\]]+)?\].{0,30}\*ERROR\*|\bNVRM:\s+Xid\b",
}
GPU_DRIVERS = re.compile(r"\b(amdgpu|i915|xe|nouveau|nvidia|nvrm|drm)\b", re.IGNORECASE)


def _local_utc(date: datetime) -> datetime | None:
    # Try both DST states and retain only round-trips to an unambiguous local time.
    candidates = set()
    for dst in (0, 1):
        try:
            seconds = time.mktime((*date.timetuple()[:8], dst))
            if datetime.fromtimestamp(seconds) == date.replace(microsecond=0):
                candidates.add(seconds + date.microsecond / 1e6)
        except (OverflowError, OSError):
            continue
    if len(candidates) == 1:
        return datetime.fromtimestamp(candidates.pop(), UTC)
    return None


def split_timestamp(line: str) -> tuple[str | None, str]:
    iso = re.match(r"^\[?(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:[.,]\d{1,6})?(?:Z|[+-]\d\d:?\d\d)?)\]?\s+", line)
    native = re.match(r"^(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) ([A-Z][a-z]{2})\s+(\d{1,2}) (\d{4}) (\d\d:\d\d:\d\d(?:\.\d{1,6})?)\s+", line)
    match = iso or native
    if match is None:
        return None, line
    try:
        if iso:
            date = datetime.fromisoformat(iso[1])
        else:
            months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
            date = datetime.fromisoformat(f"{native[3]}-{months.index(native[1])+1:02d}-{int(native[2]):02d}T{native[4]}")
        utc = date.astimezone(UTC) if date.tzinfo else _local_utc(date)
    except ValueError:
        utc = None
    precision = "microseconds" if re.search(r"[.,]\d", match[0]) else "auto"
    return utc.isoformat(timespec=precision) if utc else None, line[match.end():]


def parse_steam_log(line: str, source: str) -> dict | None:
    stamp, message = split_timestamp(line)
    precision = 1.0 if stamp and "." not in stamp else 0.0
    core = {"source": source, "source_timestamp": stamp, "time_precision_seconds": precision}
    if source == "driver_vrlink":
        connection = re.search(r"\bConnection (active|inactive) at \d+(?:\.\d+)?\s*$", message)
        if connection:
            return {**core, "kind": f"vrlink_connection_{connection[1]}"}
    diagnostic = LOG_PREFIX.sub("", message, count=1)
    if attribution := parse_attribution(diagnostic):
        return {**core, **attribution}
    if audio := AUDIO_JITTER_BUFFER.match(diagnostic):
        kind = ("audio_jitter_buffer_underflow" if audio[1].lower() == "underflow"
                else "audio_jitter_buffer_initialized")
        return {**core, "kind": kind}
    if stream := AUDIO_STREAM_STATE.fullmatch(diagnostic):
        return {**core, "kind": "audio_stream_state", "stream_role": stream[1].split()[0].lower(),
                "state": stream[2].lower()}
    for kind, pattern in STEAMVR_PATTERNS.items():
        if re.search(pattern, message, re.IGNORECASE):
            data = {**core, "kind": kind}
            if kind == "stream_reset" and re.search(
                r"\bReset video stream because we had a stream reset request\b", message, re.IGNORECASE
            ):
                data["reason"] = "reset_request"
            for key, expression in (
                ("frame_id", r"\bwgp id\s*\((\d{1,12})\)"),
                ("previous_frame_id", r"\blast id\s*\((\d{1,12})\)"),
                ("reset_counter", r"\bwgpReset:(\d{1,12})\b"),
            ):
                match = re.search(expression, message, re.IGNORECASE)
                if match:
                    data[key] = int(match[1])
            return data
    return None


class Tail:
    """Follow a named file across replacement and truncation."""

    def __init__(self, path: Path):
        self.path = path
        self.stream = None
        self.anchor = b""
        self.discard = False
        self.open(at_end=True)

    def open(self, at_end=False):
        try:
            self.stream = self.path.open("rb")
        except OSError:
            return
        self.anchor = b""
        self.discard = False
        if at_end:
            end = self.stream.seek(0, 2)
            self.stream.seek(max(0, end - 64))
            self.anchor = self.stream.read()
            self.discard = bool(self.anchor and not self.anchor.endswith(b"\n"))

    def close(self):
        if self.stream:
            self.stream.close()
            self.stream = None

    def _drain(self, *, limit=256 * 1024) -> list[str]:
        if self.stream is None:
            return []
        position = self.stream.tell()
        text = self.stream.read(limit)
        last = text.rfind(b"\n")
        if last < 0 and len(text) < limit:
            self.stream.seek(position)
            return []
        if last < 0:
            self.discard = True
            self.anchor = text[-64:]
            return []
        self.stream.seek(position + last + 1)
        complete = text[:last+1]
        if self.discard:
            self.discard = False
            complete = complete.split(b"\n", 1)[1]
        self.anchor = (self.anchor + text[:last+1])[-64:]
        return [line.decode("utf-8", errors="replace") for line in complete.splitlines()]

    def read(self) -> list[str]:
        if self.stream is None:
            self.open()
        if self.stream is None:
            return []
        try:
            target = self.path.stat()
        except FileNotFoundError:
            return self._drain()
        original = os.fstat(self.stream.fileno())
        if (target.st_dev, target.st_ino) != (original.st_dev, original.st_ino):
            old = self._drain()
            # Drain a bounded batch from the old inode before switching.
            if self.stream.tell() < original.st_size and old:
                return old
            self.close()
            self.open()
            return old + self._drain()
        position = self.stream.tell()
        self.stream.seek(max(0, position - len(self.anchor)))
        if self.anchor != self.stream.read(len(self.anchor)) or target.st_size < position:
            self.stream.seek(0)
            self.anchor = b""
            self.discard = False
        else:
            self.stream.seek(position)
        return self._drain()


class SteamLogs:
    def __init__(self, override: str):
        self.override = override
        self.directory = discover(override).logs
        self.tails = self._tails()
        self.duplicates = SteamEventDuplicates()
        self.status = None
        self.connection = None
        self.open_reports = {}
        self.attribution = SteamEventDuplicates()
        self.pending_reports = []
        self.waiting_reports = []

    def _tails(self) -> dict:
        if self.directory is None:
            return {}
        return {name: Tail(self.directory / f"{name}.txt") for name in LOG_NAMES}

    def sample(self, now: float) -> list[tuple[str, dict]]:
        events = []
        path = discover(self.override).logs
        if path != self.directory:
            events.extend(self.finish(now))
            self.close()
            self.directory = path
            self.tails = self._tails()
        ready = self.waiting_reports
        self.waiting_reports, self.pending_reports = self.pending_reports, []
        for source, tail in self.tails.items():
            try:
                lines = tail.read()
            except OSError:
                tail.close()
                lines = []
            report = self.open_reports.pop(source, None)
            for line in lines:
                data = parse_steam_log(line, source)
                if data and data["kind"] == "problem_attribution":
                    if report and extend_report(report, data):
                        continue
                    if report:
                        self._queue_report(report, now)
                    report = data
                    continue
                if report:
                    self._queue_report(report, now)
                    report = None
                if data is None:
                    continue
                if data["kind"] in {"vrlink_connection_active", "vrlink_connection_inactive"}:
                    self.connection = now, data["kind"] == "vrlink_connection_active"
                if self.duplicates.duplicate(data, now):
                    continue
                events.append(("steamvr_event", data))
            if report:
                if lines:
                    self.open_reports[source] = report
                else:
                    self._queue_report(report, now)
        # A mirrored report can start one poll later and finish on the following poll.
        events.extend(("steamvr_event", data) for data in ready)
        available = tuple(source for source, tail in self.tails.items() if tail.stream)
        if "driver_vrlink" not in available:
            self.connection = None
        if available != self.status:
            self.status = available
            events.insert(0, ("steamvr_logs", {"available": bool(available), "sources": list(available)}))
        return events

    def _queue_report(self, report: dict, now: float) -> None:
        if not self.attribution.duplicate(report, now):
            self.pending_reports.append(report)

    def finish(self, now: float) -> list[tuple[str, dict]]:
        """Emit reports already read when a recording stops or the log directory changes."""
        for report in self.open_reports.values():
            self._queue_report(report, now)
        self.open_reports.clear()
        events = [("steamvr_event", data) for batch in (self.waiting_reports, self.pending_reports) for data in batch]
        self.waiting_reports.clear()
        self.pending_reports.clear()
        return events

    def close(self):
        self.connection = None
        for tail in self.tails.values():
            tail.close()


class KernelLogs:
    def __init__(self):
        self.cursor = None
        self.available = None

    def sample(self, now: float) -> list[tuple[str, dict]]:
        args = ["journalctl", "-k", "-b", "--quiet", "--no-pager", "-o", "json",
                "--output-fields=MESSAGE,__REALTIME_TIMESTAMP,__CURSOR"]
        args += ["--after-cursor", self.cursor, "--lines=+500"] if self.cursor else ["-n", "1"]
        output = command(*args, timeout=1.5)
        events = []
        for line in (output or "").splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            cursor = record.get("__CURSOR")
            if not isinstance(cursor, str):
                continue
            previous = self.cursor
            self.cursor = cursor
            message = record.get("MESSAGE")
            if previous is None or not isinstance(message, str):
                continue
            driver = GPU_DRIVERS.search(message)
            if not driver:
                continue
            for kind, pattern in KERNEL_PATTERNS.items():
                if re.search(pattern, message, re.IGNORECASE):
                    stamp = record.get("__REALTIME_TIMESTAMP", "")
                    source_time = datetime.fromtimestamp(int(stamp) / 1e6, UTC).isoformat() if stamp.isdecimal() else None
                    events.append(("kernel_event", {"kind": kind, "driver": driver[1].lower(),
                                                    "source_timestamp": source_time}))
                    break
        available = bool(self.cursor and output is not None)
        if available != self.available:
            self.available = available
            events.insert(0, ("kernel_logs", {"available": available}))
        return events
