"""Streaming JSONL storage for a single diagnosis session."""

from collections import Counter
from datetime import UTC, datetime
import json
import math
import os
from pathlib import Path
import time
from typing import Iterator
from uuid import UUID, uuid4


SCHEMA_VERSION = 1


def utc_timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


class Session:
    """Own an exclusive session file and flush each complete event."""

    def __init__(self, directory: Path, metadata: dict, sync_interval: float, *,
                 session_id: str | None = None, started: tuple[float, str] | None = None):
        self.id = uuid4().hex if session_id is None else UUID(session_id).hex
        self.start_monotonic, self.start_time = started or (time.monotonic(), utc_timestamp())
        self.last_sync = self.start_monotonic
        self.sync_interval = sync_interval
        self.counts: Counter[str] = Counter()
        directory.mkdir(parents=True, exist_ok=True)
        stamp = self.start_time[:19].replace(":", "")
        self.path = directory / f"{stamp}Z-{self.id}.jsonl"
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        self.stream = os.fdopen(fd, "w", encoding="utf-8")
        try:
            self.write("session_started", {
                "schema_version": SCHEMA_VERSION,
                "session_id": self.id,
                **metadata,
            }, at=self.start_monotonic, timestamp=self.start_time)
            self.sync()
        except BaseException:
            self.close()
            raise

    def write(self, event: str, data: dict, *, at: float | None = None,
              timestamp: str | None = None) -> None:
        now = time.monotonic() if at is None else at
        record = {
            "event": event,
            "timestamp": utc_timestamp() if timestamp is None else timestamp,
            "elapsed_seconds": now - self.start_monotonic,
            "data": data,
        }
        self.stream.write(json.dumps(record, allow_nan=False, ensure_ascii=False, separators=(",", ":")) + "\n")
        self.stream.flush()
        self.counts[event] += 1
        if now - self.last_sync >= self.sync_interval:
            self.sync()

    def sync(self) -> None:
        self.stream.flush()
        os.fsync(self.stream.fileno())
        self.last_sync = time.monotonic()

    def finish(self) -> None:
        """Write the final summary, synchronize and close."""
        try:
            self.write("session_ended", {"event_counts": dict(self.counts)})
            self.sync()
        finally:
            self.close()

    def close(self) -> None:
        self.stream.close()


def records(path: Path) -> Iterator[dict]:
    """Yield complete records, tolerating an incomplete final write."""
    with path.open("rb") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.endswith(b"\n"):
                return
            try:
                record = json.loads(line)
            except (ValueError, UnicodeError) as error:
                raise ValueError(f"Invalid JSONL record on line {line_number}") from error
            if (
                not isinstance(record, dict)
                or not isinstance(record.get("event"), str)
                or not isinstance(record.get("data"), dict)
                or type(record.get("elapsed_seconds")) not in (int, float)
                or not 0 <= record["elapsed_seconds"] < math.inf
                or not isinstance(record.get("timestamp"), str)
            ):
                raise ValueError(f"Invalid session record on line {line_number}")
            yield record
