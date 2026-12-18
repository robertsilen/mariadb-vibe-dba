"""Error log summary: messages grouped by kind, with when the server started.

Pure Python with no shell imports, so it can be tested on its own. A tail of the
log is not enough: one flood of the same warning, such as a connection storm's
"Too many connections", pushes everything else out of it. The summary reads the
whole log (up to MAX_BYTES of its end) and counts every kind of message.
"""

import os
import re

# How much of the end of the log to read. A log nobody rotates can be large.
MAX_BYTES = 64 * 1024 * 1024
# Message kinds kept in the summary.
TOP = 40
# Characters kept of each kind and of each example.
KIND_CHARS = 200
EXAMPLE_CHARS = 300

COLUMNS = ["severity", "count", "first_seen", "last_seen", "message", "example"]
# Minutes kept of the per-minute counts: the last day that had errors or warnings.
MINUTES_KEPT = 1440
MINUTE_COLUMNS = ["minute", "severity", "message", "count"]

# 2026-12-14 15:53:38 0 [Warning] ...   (10.1.? and later)
# 201214 15:53:38 [Warning] ...         (older)
_LINE = re.compile(
    r"^(?P<time>\d{4}-\d{2}-\d{2}\s+\d{1,2}:\d{2}:\d{2}|\d{6}\s+\d{1,2}:\d{2}:\d{2})"
    r"(?:\s+\S+)?\s+\[(?P<severity>[A-Za-z]+)\]\s?(?P<message>.*)$")

_SEVERITY = {"error": "ERROR", "warning": "Warning", "note": "Note", "system": "Note"}
_ORDER = {"ERROR": 0, "Warning": 1, "Note": 2}

_QUOTED = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|`[^`]*`")
_HEX = re.compile(r"\b0x[0-9a-fA-F]+\b")
_NUMBER = re.compile(r"\b\d+(?:\.\d+)*\b")

# Messages that mark the server's life: start, crash recovery, clean shutdown.
# (count key, key of the last one's time, pattern)
MILESTONES = (
    ("starts", "last_start", re.compile(r"ready for connections")),
    ("crash_recoveries", "last_crash_recovery",
     re.compile(r"Starting crash recovery|Recovering after a crash")),
    ("shutdowns", "last_shutdown", re.compile(r"Shutdown complete")),
)


def read_tail(path, max_bytes=MAX_BYTES):
    """The last `max_bytes` of the file as lines. Returns (lines, bytes read, size)."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
        data = f.read()
    lines = data.decode("utf-8", "replace").splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]  # the first is probably cut
    return lines, len(data), size


def parse_line(line):
    """(time, severity, message) for a line that starts a message, else None.

    Lines with no timestamp continue the message before them, or are banners
    such as "Version: ..."; they are not counted."""
    match = _LINE.match(line)
    if not match:
        return None
    severity = _SEVERITY.get(match.group("severity").lower(), match.group("severity"))
    return " ".join(match.group("time").split()), severity, match.group("message").strip()


# Who was refused or cut off is what a reader wants from these messages, so the account
# stays in the kind and only the host is replaced: one group per account.
_ACCOUNT = re.compile(r"(user:? )'([^'\\]*)'(@'[^']*')?")


def kind(message):
    """A message with its names and numbers replaced, so repeats of it group together."""
    text = _ACCOUNT.sub(lambda m: f"{m.group(1)}{m.group(2) or '(none)'}" + ("@?" if m.group(3) else ""), message)
    text = _QUOTED.sub("?", text)
    text = _HEX.sub("?", text)
    text = _NUMBER.sub("?", text)
    return re.sub(r"\s+", " ", text).strip()[:KIND_CHARS]


def _clean(text, limit):
    return re.sub(r"\s+", " ", text).strip()[:limit]


def summarize(lines, top=TOP, minutes=None):
    """(columns, rows, stats): message kinds, errors first, then by count.

    Given a dict as `minutes`, also counts the errors and warnings of each kind per
    minute into it, {(minute, severity, kind): count}: when they came is what tells a
    connection storm's order, and first and last seen do not."""
    groups = {}
    stats = {"lines": 0, "messages": 0, "first": "", "last": ""}
    for count_key, last_key, _ in MILESTONES:
        stats[count_key] = 0
        stats[last_key] = ""
    recovering = False
    for line in lines:
        stats["lines"] += 1
        parsed = parse_line(line)
        if parsed is None:
            continue
        when, severity, message = parsed
        stats["messages"] += 1
        if not stats["first"]:
            stats["first"] = when
        stats["last"] = when
        for count_key, last_key, pattern in MILESTONES:
            if not pattern.search(message):
                continue
            # InnoDB and the binary log each report their own recovery from
            # the same crash: count one per start.
            if count_key == "crash_recoveries":
                if recovering:
                    continue
                recovering = True
            elif count_key == "starts":
                recovering = False
            stats[count_key] += 1
            stats[last_key] = when
        key = (severity, kind(message))
        if minutes is not None and severity in ("ERROR", "Warning"):
            at = (when[:-3], severity, key[1])
            minutes[at] = minutes.get(at, 0) + 1
        g = groups.get(key)
        if g is None:
            g = groups[key] = {"count": 0, "first": when, "last": when, "example": ""}
        g["count"] += 1
        g["last"] = when
        g["example"] = message
    ranked = sorted(groups.items(),
                    key=lambda item: (_ORDER.get(item[0][0], 3), -item[1]["count"]))
    rows = [(severity, g["count"], g["first"], g["last"], message,
             _clean(g["example"], EXAMPLE_CHARS))
            for (severity, message), g in ranked[:top]]
    stats["kinds"] = len(groups)
    for severity in ("ERROR", "Warning", "Note"):
        stats[severity.lower() + "s"] = sum(
            g["count"] for (s, _), g in groups.items() if s == severity)
    return COLUMNS, rows, stats


def minute_rows(minutes, kept=MINUTES_KEPT):
    """(columns, rows) of the per-minute counts, for the last `kept` minutes that had
    any, oldest first."""
    order = sorted({minute for minute, _, _ in minutes}, key=_minute_key)[-kept:]
    keep = set(order)
    rows = [(minute, severity, message, count)
            for (minute, severity, message), count in minutes.items() if minute in keep]
    rows.sort(key=lambda row: (_minute_key(row[0]), _ORDER.get(row[1], 3), -row[3]))
    return MINUTE_COLUMNS, rows


def _minute_key(minute):
    """Sort key for a minute as the log writes it: "2026-12-18 9:48" or "201218 9:48"."""
    day, _, clock = minute.partition(" ")
    hour, _, mins = clock.partition(":")
    return day, int(hour or 0), int(mins or 0)
