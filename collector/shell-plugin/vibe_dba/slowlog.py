"""Slow query log summary: statements grouped by shape, ranked by total time.

Pure Python with no shell imports, so it can be tested on its own. The log holds
literal values from every statement; only the summary leaves the server, with
literals replaced by `?`.
"""

import datetime
import os
import re

# How much of the end of a slow log file to read. The newest entries matter most,
# and a log nobody rotates can be many gigabytes.
MAX_BYTES = 64 * 1024 * 1024
# Statement shapes kept in the summary.
TOP = 30
# Characters of each statement shape kept.
SHAPE_CHARS = 400

TABLE_SQL = (
    "SELECT UNIX_TIMESTAMP(start_time), db, TIME_TO_SEC(query_time), "
    "TIME_TO_SEC(lock_time), rows_sent, rows_examined, sql_text "
    "FROM mysql.slow_log ORDER BY start_time DESC LIMIT 50000")

COLUMNS = ["schema", "statement", "count", "total_s", "avg_s", "max_s",
           "avg_rows_examined", "max_rows_examined", "avg_rows_sent",
           "first_seen", "last_seen"]

# Lines the server writes when it (re)opens the log file.
_BANNER = re.compile(r"^(\S+, Version: |Tcp port: |Time\s+Id\s+Command\s+Argument)")
_FIELD = re.compile(r"(\w+): (\S+)")


def read_tail(path, max_bytes=MAX_BYTES):
    """The last `max_bytes` of the file as lines, starting at an entry.

    Returns (lines, bytes read, file size)."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
        data = f.read()
    text = data.decode("utf-8", "replace")
    if size > max_bytes:
        start = re.search(r"(?m)^# (Time|User@Host): ", text)
        text = text[start.start():] if start else ""
    return text.splitlines(), len(data), size


def parse(lines):
    """Entries from slow log lines, as dicts."""
    entry = None
    sql = []

    def finish():
        if entry is not None and sql:
            entry["sql"] = "\n".join(sql)
            return entry
        return None

    for line in lines:
        if line.startswith("# "):
            # An "administrator command", such as Quit, has these lines and no statement.
            if line.startswith(("# Time: ", "# User@Host: ")) and (
                    sql or "user_host" in (entry or {})):
                done = finish()
                if done:
                    yield done
                entry, sql = None, []
            if entry is None:
                entry = {}
            if line.startswith("# User@Host: "):
                entry["user_host"] = line[13:].strip()
            elif not line.startswith("# Time: "):
                for key, value in _FIELD.findall(line):
                    entry.setdefault(key.lower(), value)
            continue
        if entry is None or _BANNER.match(line):
            continue
        stripped = line.strip()
        if stripped.startswith("SET timestamp=") and not sql:
            try:
                entry["time"] = float(stripped[14:].rstrip(";"))
            except ValueError:
                pass
            continue
        if stripped.lower().startswith("use ") and not sql:
            continue
        sql.append(line)
    done = finish()
    if done:
        yield done


def entries_from_rows(rows):
    """Entries from mysql.slow_log rows fetched with TABLE_SQL."""
    for start, db, query_time, lock_time, sent, examined, text in rows:
        if isinstance(text, (bytes, bytearray)):
            text = bytes(text).decode("utf-8", "replace")
        yield {"time": _number(start), "schema": db or "",
               "query_time": query_time, "lock_time": lock_time,
               "rows_sent": sent, "rows_examined": examined, "sql": text or ""}


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


_STRING = re.compile(r"'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.|\"\")*\"", re.S)
_NUMBER = re.compile(r"(?<![\w`$.])(?:0x[0-9a-fA-F]+|\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\b")
_LIST = re.compile(r"\(\s*\?(?:\s*,\s*\?)+\s*\)")
_ROWS = re.compile(r"(\(\?(?:, \?)*\)|\(\?\+\))(?:\s*,\s*(?:\(\?(?:, \?)*\)|\(\?\+\)))+")


def shape(sql):
    """A statement with its literals replaced, so repeats of it group together."""
    text = re.sub(r"/\*(?!\+).*?\*/", " ", sql, flags=re.S)
    text = _STRING.sub("?", text)
    text = re.sub(r"(?m)(--\s|#).*$", " ", text)
    text = _NUMBER.sub("?", text)
    text = re.sub(r"\s+", " ", text).strip().rstrip(";").strip()
    text = _LIST.sub("(?+)", text)
    text = _ROWS.sub(r"\1, ...", text)
    return text


def _time_text(epoch):
    if not epoch:
        return ""
    return datetime.datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")


def summarize(entries, top=TOP):
    """(columns, rows, stats): statement shapes ranked by total time."""
    groups = {}
    count = 0
    first = last = None
    total = 0.0
    for entry in entries:
        count += 1
        seconds = _number(entry.get("query_time"))
        total += seconds
        when = entry.get("time") or 0.0
        if when:
            first = when if first is None else min(first, when)
            last = when if last is None else max(last, when)
        key = (entry.get("schema", ""), shape(entry.get("sql", ""))[:SHAPE_CHARS])
        g = groups.get(key)
        if g is None:
            g = groups[key] = {"count": 0, "total": 0.0, "max": 0.0, "examined": 0.0,
                               "max_examined": 0.0, "sent": 0.0, "first": when, "last": when}
        examined = _number(entry.get("rows_examined"))
        g["count"] += 1
        g["total"] += seconds
        g["max"] = max(g["max"], seconds)
        g["examined"] += examined
        g["max_examined"] = max(g["max_examined"], examined)
        g["sent"] += _number(entry.get("rows_sent"))
        if when:
            g["first"] = min(g["first"] or when, when)
            g["last"] = max(g["last"] or when, when)

    ranked = sorted(groups.items(), key=lambda item: item[1]["total"], reverse=True)
    rows = []
    for (schema, statement), g in ranked[:top]:
        n = g["count"]
        rows.append((schema, statement, n, f"{g['total']:.3f}", f"{g['total'] / n:.3f}",
                     f"{g['max']:.3f}", f"{g['examined'] / n:.0f}", f"{g['max_examined']:.0f}",
                     f"{g['sent'] / n:.0f}", _time_text(g["first"]), _time_text(g["last"])))
    stats = {"entries": count, "statement_shapes": len(groups),
             "total_s": f"{total:.3f}", "first": _time_text(first), "last": _time_text(last)}
    return COLUMNS, rows, stats
