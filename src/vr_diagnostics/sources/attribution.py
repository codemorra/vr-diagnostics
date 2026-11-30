"""Parse the structured parts of SteamVR ProblemAttribution text reports."""

from datetime import datetime
import re


REPORT = re.compile(
    r"(?:\[ProblemAttribution(?:\s+([^\]]*))?\]|ProblemAttribution\b)\s*(.*)$",
    re.IGNORECASE,
)
CATEGORY = r"[A-Za-z][A-Za-z0-9_]{0,63}"
NUMBER = r"[0-9]{1,12}"
COUNTER = re.compile(
    rf"(?:^|[\s,;])({CATEGORY})(?:\s*[:=]\s*|\s+|(?=\())"
    rf"(?:\(({NUMBER})\)|({NUMBER}))(?=[\s,;]|$)"
)
FRAMES = re.compile(rf"^({NUMBER})\s+frames?,\s*(.*)$", re.IGNORECASE)
DETAIL = re.compile(r"\s+with:\s*", re.IGNORECASE)
WINDOW = re.compile(r"^(?:last|over|window(?:\s*[:=])?)\s+(\d+(?:\.\d+)?)\s*(ms|seconds?|s)\b",
                    re.IGNORECASE)


def _counters(body: str) -> dict[str, int]:
    return {name: int(wrapped or bare) for name, wrapped, bare in COUNTER.findall(body)}


def parse_attribution(message: str) -> dict | None:
    """Extract one report section. Preserve totals and per-outcome causes separately."""
    match = REPORT.fullmatch(message.strip())
    if match is None:
        return None
    label, body = match.groups()
    label = (label or "").strip().lower()
    result = {"kind": "problem_attribution", "report_scope": "unknown_window"}
    if label == "session total":
        result["report_scope"] = "steamvr_session_total"
    elif window := WINDOW.match(label or body):
        seconds = float(window[1]) / (1000 if window[2].lower() == "ms" else 1)
        if 0 < seconds <= 86400:
            result.update(report_scope="reported_window", window_seconds=seconds)
        if not label:
            body = body[window.end():].lstrip(": ")

    if frames := FRAMES.fullmatch(body):
        result["reported_frames"] = int(frames[1])
        body = frames[2]
    section, _, values = body.partition(":")
    if section.lower() in {"outcomes", "causes"}:
        result[section.lower()] = _counters(values)
    elif len(parts := DETAIL.split(body, maxsplit=1)) == 2:
        details = _counters(parts[1])
        result["outcome_details"] = {
            name: {"count": count, "causes": details} for name, count in _counters(parts[0]).items()
        }
    elif body.lower() == "no problems":
        result["reported_no_problems"] = True
    else:
        result["counters"] = _counters(body)
    return result


def extend_report(report: dict, section: dict) -> bool:
    """Join consecutive summary and breakdown lines within the same log."""
    if any(report.get(key) != section.get(key) for key in ("report_scope", "window_seconds")):
        return False
    if {"reported_frames", "reported_no_problems", "counters"} & section.keys():
        return False
    if {"reported_no_problems", "counters"} & report.keys():
        return False
    if not (report.get("source_timestamp") and section.get("source_timestamp")):
        return False
    first = datetime.fromisoformat(report["source_timestamp"])
    current = datetime.fromisoformat(section["source_timestamp"])
    if not 0 <= (current - first).total_seconds() <= 0.010:
        return False
    keys = ("outcomes", "causes", "outcome_details")
    if any(report.get(key, {}).keys() & section.get(key, {}).keys() for key in keys):
        return False
    for key in keys:
        if key in section:
            report[key] = {**report.get(key, {}), **section[key]}
    return True
