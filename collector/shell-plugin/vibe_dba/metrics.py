"""Time-series collection over a window: SQL counters, OS streams, disk stats.

Every SQL sample is preceded by a `#TS` marker line so the report can compute
rates from real elapsed time.

The SQL samples share one session and run from a single scheduler loop on the
main thread: shell sessions are not thread-safe, and Ctrl-C reaches Python only
on the main thread. External tools (vmstat, mpstat, iostat) run as
child processes writing plain files, which are compressed when the window ends.
"""

import gzip
import math
import os
import re
import shutil
import subprocess
import time

from vibe_dba import redact
from vibe_dba.common import open_private, timestamp

# (file name, interval in seconds, statement, output mode)
SQL_STREAMS = (
    ("global_status.out.gz", 1, "SHOW GLOBAL STATUS", "plain"),
    # MariaDB exposes ENABLED (0/1); STATUS ('enabled') is the MySQL spelling.
    ("innodb_metrics.out.gz", 1,
     "SELECT name, subsystem, count, enabled FROM information_schema.INNODB_METRICS WHERE enabled=1",
     "batch"),
    ("innodb_status.out.gz", 60, "SHOW ENGINE INNODB STATUS", "vertical"),
    ("processlist.out.gz", 60, "SHOW FULL PROCESSLIST", "vertical"),
    # The process list sees what is running at one instant; these totals count every call.
    # The text is already free of literals. Empty when Performance Schema is off.
    ("statements.out.gz", 60,
     "SELECT digest, schema_name, SUBSTR(digest_text,1,300) AS statement, count_star, "
     "ROUND(sum_timer_wait/1e9,1) AS total_ms, sum_rows_examined, first_seen, "
     # The server's clock and time zone may differ from the collector's.
     "TIMESTAMPDIFF(SECOND, first_seen, NOW()) AS age_s "
     "FROM performance_schema.events_statements_summary_by_digest "
     "ORDER BY sum_timer_wait DESC LIMIT 100",
     "batch"),
    # Rows read and written per table. Counted where the storage engine is called, so they
    # include prepared statements, which the digest totals above leave out (MDEV-38103).
    ("table_io.out.gz", 60,
     "SELECT object_schema, object_name, count_fetch, count_insert, count_update, count_delete "
     "FROM performance_schema.table_io_waits_summary_by_table "
     "WHERE object_schema NOT IN ('mysql', 'performance_schema', 'information_schema', 'sys') "
     "AND count_star > 0 ORDER BY count_star DESC LIMIT 200",
     "batch"),
)
# ALL: without it, a replica whose connections have names shows nothing.
REPLICATION_STREAM = ("replica_status.out.gz", 1, "SHOW ALL SLAVES STATUS", "plain")

OS_COMMANDS = (
    ("mpstat.out.gz", ["mpstat", "1"]),
    ("vmstat.out.gz", ["vmstat", "1"]),
    ("iostat.out.gz", ["iostat", "-mx", "1"]),
)
# The tools are stopped when the window ends. If the shell is killed nobody does that, so
# they also get a number of samples: the window and a margin, or two days until Ctrl-C.
OS_MARGIN = 60
OS_LONGEST = 2 * 24 * 3600

_UNITS = {"h": 3600, "m": 60, "s": 1, "ms": 0.001}


def parse_duration(value):
    """Seconds, or None for "ctrlc". Accepts "10m", "1h30m", "90s" or plain
    minutes ("10")."""
    value = str(value).strip().lower()
    if value == "ctrlc":
        return None
    if value.isdigit():
        return int(value) * 60
    parts = re.findall(r"(\d+(?:\.\d+)?)(ms|h|m|s)", value)
    if not parts or "".join(n + u for n, u in parts) != value:
        raise ValueError(f'invalid duration "{value}": use e.g. 10m, 1h30m, 90s or ctrlc')
    return sum(float(n) * _UNITS[u] for n, u in parts)


class _Stream:
    def __init__(self, ctx, name, every, sample):
        self.every = every
        self.sample = sample
        self.name = name
        self.raw = open_private(ctx.path(name), "wb")
        self.file = gzip.open(self.raw, "wt", encoding="utf-8")
        self.due = 0.0

    def write_sample(self, ctx):
        self.file.write(f"#TS {timestamp()}\n")
        try:
            data = self.sample(ctx)
        except KeyboardInterrupt:
            raise
        except Exception as error:
            data = f"ERROR: {error}\n"
        if data:
            data = redact.text(data)
            self.file.write(data if data.endswith("\n") else data + "\n")

    def close(self):
        try:
            self.file.close()
        finally:
            self.raw.close()


def _sql_sampler(sql, mode):
    return lambda ctx: ctx.query_text(sql, mode)


def _read_diskstats(ctx):
    with open("/proc/diskstats", encoding="utf-8") as f:
        return f.read()


def _start_os_commands(ctx, seconds):
    samples = OS_LONGEST if seconds is None else math.ceil(seconds) + OS_MARGIN
    procs = []
    for name, args in OS_COMMANDS:
        if shutil.which(args[0]) is None:
            ctx.record_error(name, f'executable file not found in $PATH: "{args[0]}"')
            continue
        raw = ctx.path(name[:-3])  # vmstat.out, compressed at the end
        out = open_private(raw, "wb")
        try:
            proc = subprocess.Popen(args + [str(samples)], stdout=out, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL)
        except OSError as error:
            out.close()
            ctx.record_error(name, error)
            continue
        procs.append((proc, out, raw))
    return procs


def _finish_files(ctx, procs, streams):
    """Stop the tools first, whatever happens to the files after: a full disk makes closing
    a stream fail, and they would go on writing."""
    _stop_os_commands(procs)
    failed = None
    for finish in [stream.close for stream in streams] + [
            lambda raw=raw: _compress(raw) for _, _, raw in procs]:
        try:
            finish()
        except OSError as error:
            failed = error
    if failed is not None:
        print(f"Some files are cut short: {failed}")
        try:
            ctx.record_error("the end of the files", failed)
        except OSError:
            pass


def _stop_os_commands(procs):
    for proc, _, _ in procs:
        proc.terminate()
    for proc, out, _ in procs:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        out.close()


def _compress(raw):
    with open(raw, "rb") as src, open_private(raw + ".gz", "wb") as packed, \
            gzip.open(packed, "wb") as dst:
        shutil.copyfileobj(src, dst)
    os.remove(raw)


def collect(ctx, seconds, replication, task=None):
    """Sample until `seconds` elapse (None: until Ctrl-C). Returns True if the
    window was cut short by Ctrl-C or by cancelling `task`, the MCP background
    task the collection runs as, if any."""
    stop_on = (KeyboardInterrupt,)
    if task is not None:
        # Only shells that run plugin functions as tasks have this module.
        from mysqlsh.task_manager import TaskCancelled
        stop_on = (KeyboardInterrupt, TaskCancelled)

    streams = [_Stream(ctx, name, every, _sql_sampler(sql, mode))
               for name, every, sql, mode in SQL_STREAMS]
    if replication:
        name, every, sql, mode = REPLICATION_STREAM
        streams.append(_Stream(ctx, name, every, _sql_sampler(sql, mode)))

    procs = []
    if ctx.host_info:
        procs = _start_os_commands(ctx, seconds)
        if os.path.exists("/proc/diskstats"):
            streams.append(_Stream(ctx, "diskstats.out.gz", 1, _read_diskstats))

    start = time.monotonic()
    end = None if seconds is None else start + seconds
    for stream in streams:
        stream.due = start
    next_progress = start + 60
    next_task_report = start
    interrupted = False

    try:
        while True:
            now = time.monotonic()
            if task is not None:
                task.check_cancelled()
                if now >= next_task_report:
                    task.progress(int(now - start), int(seconds))
                    next_task_report = now + 5
            if end is not None and now >= end:
                break
            for stream in streams:
                if now >= stream.due:
                    stream.write_sample(ctx)
                    stream.due += stream.every
                    if stream.due <= now:  # fell behind; do not burst to catch up
                        stream.due = now + stream.every
            if now >= next_progress:
                elapsed = int(now - start) // 60
                total = "" if end is None else f" of {int(seconds) // 60}"
                print(f"  {elapsed}{total} minutes collected", flush=True)
                next_progress += 60
                for stream in streams:  # what a killed collection leaves is then complete
                    stream.file.flush()
            wake = min(s.due for s in streams)
            if end is not None:
                wake = min(wake, end)
            time.sleep(max(0.0, wake - time.monotonic()))
    except stop_on:
        interrupted = True
    finally:
        _finish_files(ctx, procs, streams)
    return interrupted
