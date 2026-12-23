#!/usr/bin/env python3
"""
Generate a dark, Grafana-like HTML report from Vibe DBA collector output.

The input can be either a collected metrics directory or a .tar/.tgz package.
No third-party Python packages are required.

Time handling
-------------
Every sampled stream is anchored to real wall-clock time:

* Streams written by the collector's periodic sampler carry ``#TS`` marker lines
  and are plotted at their true timestamps, so an uneven or stalled sample
  interval shows up as a stretched gap instead of being silently smoothed away.
* Streams produced by external tools (vmstat, mpstat, iostat) have no embedded
  timestamps. They are spread evenly across the collection window recorded in
  ``collection_start`` / ``collection_stop`` and are labelled as approximate.
* Counter deltas are divided by the real elapsed seconds between samples, so
  rates stay correct even when sampling slips -- which is exactly what happens
  on a loaded server.
"""

from __future__ import annotations

import argparse
import bisect
import gzip
import html
import math
import re
import shutil
import statistics
import subprocess
import sys
import tarfile
import tempfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, NamedTuple


# Number of series colours defined per theme in CSS as --series-1 .. --series-N.
SERIES_COLORS = 8

# Timestamp formats written by the collector.
# The last is the error log's older format.
TS_FORMATS = ("%Y-%m-%d_%H-%M-%S", "%Y-%m-%d %H:%M:%S", "%y%m%d %H:%M:%S")

# MariaDB Foundation logo. Two variants: the standard one for the light theme and
# the inverted one (white wordmark) for dark, swapped by CSS. Loaded from the web
# so no binary asset is carried in this repository; the alt text keeps the header
# readable when the report is opened offline. Pinned to a commit: the files on the
# main branch have been renamed before, which broke the logo in every report.
# Upstream names them by the colour of the wordmark, not of the background.
LOGO_BASE = ("https://raw.githubusercontent.com/MariaDB/.github/"
             "bff560a3950dc655465405b9725c3de9dbd5b7cb/assets/logos/png")
LOGO_URL_LIGHT = f"{LOGO_BASE}/mariaDBFoundationLogotype_dark_transparent.png"
LOGO_URL_DARK = f"{LOGO_BASE}/mariaDBFoundationLogotype_light_transparent.png"
LOGO_ALT = "MariaDB Foundation"

REPORT_TITLE = "MariaDB Foundation AI DBA Server Inventory"
INSTALL_COMMANDS = ('claude plugin marketplace add robertsilen/mariadb-vibe-dba\n'
                    'claude plugin install vibe-dba@mariadb-vibe-dba')

# Section anchors an annotation may target. Anything else is a typo, and rendering
# would drop it without a word.
ANNOTATION_SECTIONS = frozenset({
    "summary", "identity", "innodb", "connections", "performance",
    "schema", "security", "features", "replication",
})

# How a chart's time axis was derived.
TIME_EXACT = "exact"  # from #TS markers in the stream
TIME_EVEN = "even"  # spread evenly across the collection window
TIME_NONE = "none"  # no time information available


@dataclass
class Samples:
    """A parsed stream: one timestamp and one key/value mapping per sample."""

    times: list[datetime | None] = field(default_factory=list)
    rows: list[dict[str, float]] = field(default_factory=list)
    time_source: str = TIME_NONE

    def __len__(self) -> int:
        return len(self.rows)

    def __bool__(self) -> bool:
        return bool(self.rows)


@dataclass
class Chart:
    title: str
    unit: str
    series: dict[str, list[float | None]]
    times: list[datetime | None] = field(default_factory=list)
    time_source: str = TIME_NONE
    kind: str = "line"
    description: str = ""
    # Per series, from every sample. Set before the chart is thinned for drawing.
    stats: dict[str, dict] = field(default_factory=dict)


@dataclass
class RedoPressure:
    """How full the redo log got during the window, from the 1-second status samples.

    Read from the raw samples: a thinned chart does not have the exact time of a peak."""

    peak_age: float
    max_age: float
    peak_time: datetime | None
    # Most redo written in any 60 seconds, from Innodb_lsn_current, and when.
    peak_minute_bytes: float = 0.0
    peak_minute_time: datetime | None = None

    @property
    def ratio(self) -> float:
        return self.peak_age / self.max_age if self.max_age else 0.0


@dataclass
class DeadlockTransaction:
    account: str = ""
    statement: str = ""
    waits_for: str = ""


@dataclass
class Deadlock:
    """The LATEST DETECTED DEADLOCK section of SHOW ENGINE INNODB STATUS."""
    key: str
    time: datetime | None
    transactions: list[DeadlockTransaction] = field(default_factory=list)
    rolled_back: int = 0


class Session(NamedTuple):
    """One row of a SHOW FULL PROCESSLIST sample. A tuple, since a long window over a
    server with thousands of sessions holds millions of them."""
    thread: str = ""
    user: str = ""
    host: str = ""
    command: str = ""
    seconds: float = 0.0
    state: str = ""
    statement: str = ""

    @property
    def running(self) -> bool:
        return bool(self.statement) and self.command not in ("Sleep", "Daemon")


class LockWait(NamedTuple):
    """A session InnoDB showed waiting for a lock in one status sample."""
    moment: datetime
    thread: str
    account: str
    statement: str
    lock: str       # "index status of `db`.`table`" or "table lock on `db`.`table`"
    seconds: float  # how long it had waited when the sample was taken


@dataclass
class OpenTransaction:
    """A transaction followed through the InnoDB status samples."""
    thread: str
    account: str
    started: datetime
    last_seen: datetime
    samples: int = 0
    row_locks: int = 0
    undo_entries: int = 0
    # What its session was doing in the process list samples: "idle" or a statement.
    doing: dict[str, int] = field(default_factory=dict)
    # Whether a process list sample was taken close enough in time to look for it.
    looked: bool = False

    @property
    def seconds(self) -> float:
        return (self.last_seen - self.started).total_seconds()


@dataclass
class StatementSighting:
    """A statement shape caught running in the process list samples."""
    accounts: set[str] = field(default_factory=set)
    samples: int = 0
    sessions: int = 0
    most_at_once: int = 0
    longest: float = 0.0
    first: datetime | None = None
    last: datetime | None = None


@dataclass
class TimelineRow:
    seconds: float = 0.0  # sampled time the counter increases cover
    counters: dict[str, float] = field(default_factory=dict)
    gauges: dict[str, list[float]] = field(default_factory=dict)
    running: dict[str, int] = field(default_factory=dict)
    waiting: dict[str, int] = field(default_factory=dict)
    # Each process list sample's sessions per statement, for the ones not named.
    running_samples: list[dict[str, int]] = field(default_factory=list)
    restarted: bool = False
    # No status sample fell in this row: its counts are a gap's, spread evenly.
    spread: bool = False


@dataclass
class Timeline:
    """What happened when: the window cut into equal steps of clock time."""
    step: int
    rows: dict[datetime, TimelineRow] = field(default_factory=dict)
    exact: bool = True
    cpu_exact: bool = True
    # The collector ran in a container, so CPU and memory are the whole host's.
    host_wide: bool = False
    statements: dict[str, StatementSighting] = field(default_factory=dict)
    process_samples: int = 0
    # Sessions other than the collector's own, in all samples together.
    sessions_seen: int = 0
    open_transactions: list[OpenTransaction] = field(default_factory=list)
    transaction_samples: int = 0
    lock_waits: list[LockWait] = field(default_factory=list)
    # What each statement did per step, when the collector sampled it.
    loads: list[StatementLoad] = field(default_factory=list)
    # "missing" when the collection has no statement samples, "empty" when it has the file
    # but no rows, so the report can say why there is no Statements over time.
    loads_state: str = ""
    tables: list["TableLoad"] = field(default_factory=list)
    # Per account, each process list sample's (time, sessions, idle sessions).
    accounts: dict[str, list[tuple[datetime, int, int]]] = field(default_factory=dict)


@dataclass
class Window:
    start: datetime | None = None
    stop: datetime | None = None
    # What the collector wrote for the window, on disk: how much this report rests on.
    collected_bytes: int = 0
    # Statements the collector itself sent while sampling, and how many SQL
    # streams it sampled. Both feed the server's own counters, so they must be
    # taken out before the window is judged busy or quiet.
    collector_statements: int = 0
    collector_streams: int = 0
    # Set by build_charts from the global status samples.
    redo: RedoPressure | None = None
    # Distinct deadlocks seen in the InnoDB status samples, and how many samples.
    deadlocks: list[Deadlock] = field(default_factory=list)
    innodb_status_samples: int = 0
    # Set by build_charts from the status, CPU, process list and InnoDB samples.
    timeline: Timeline | None = None
    # What the collector could not sample, one line per failure, as it logged them.
    collector_errors: list[str] = field(default_factory=list)

    @property
    def duration_s(self) -> float | None:
        if self.start and self.stop:
            return (self.stop - self.start).total_seconds()
        return None


# Where a Chrome-like browser that can print headless usually is.
BROWSERS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
)


def print_pdf(html_path: Path, pdf_path: Path) -> str:
    """Print the report with a headless browser, so the page's own print layout is used.
    Returns what went wrong, or "" when it worked."""
    browser = next((b for b in BROWSERS if Path(b).exists() or shutil.which(b)), None)
    if browser is None:
        return ("No Chrome, Chromium or Edge found to print with. Open the HTML in a browser and "
                "print it to PDF: the report has a print layout.")
    with tempfile.TemporaryDirectory(prefix="mariadb-report-pdf-") as profile:
        try:
            subprocess.run(
                [browser, "--headless=new", "--disable-gpu", f"--user-data-dir={profile}",
                 "--no-pdf-header-footer", f"--print-to-pdf={pdf_path.resolve()}",
                 html_path.resolve().as_uri()],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180, check=True)
        except (OSError, subprocess.SubprocessError) as error:
            return f"Printing to PDF with {browser} failed: {error}"
    return "" if pdf_path.exists() else f"Printing to PDF with {browser} wrote nothing."


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Create an HTML report, with charts, from Vibe DBA collector data.")
    parser.add_argument(
        "--pdf", action="store_true",
        help="also print it to a PDF next to the HTML, with a Chrome or Chromium installed here"
    )
    parser.add_argument(
        "paths", nargs="*",
        help="collection directories or .tar/.tgz packages (environment and/or metrics)")
    parser.add_argument("-o", "--out", help="output HTML file")
    parser.add_argument("--max-points", type=int, default=900, help="max points drawn per line; figures always use every sample")
    parser.add_argument(
        "--text", action="store_true",
        help="also write a plain-text version of the report next to the HTML")
    parser.add_argument(
        "--annotations",
        help="JSON file of AI or human annotations to merge into the report")
    args = parser.parse_args()

    raw_paths = args.paths or [input("Collection directory or package path: ").strip()]
    inputs = [Path(p) for p in raw_paths if p]
    for path in inputs:
        if not path.exists():
            raise SystemExit(f"input does not exist: {path}")

    workspaces: list[str] = []
    try:
        resolved: list[Path] = []
        for path in inputs:
            if path.is_file() and tarfile.is_tarfile(path):
                workspace = tempfile.mkdtemp(prefix="mariadb-report-")
                workspaces.append(workspace)
                resolved.append(extract_package(path, Path(workspace)))
            else:
                resolved.append(path)

        env_dir = next((d for d in (find_env_dir(p) for p in resolved) if d), None)
        metrics_dir = next((d for d in (find_metrics_dir(p) for p in resolved) if d), None)

        if env_dir is None and metrics_dir is None:
            raise SystemExit(
                "no collection data found — expected a directory containing "
                "mariadb_variables (environment) or global_status.out.gz (metrics)")

        env = load_env(env_dir)
        window = read_window(metrics_dir) if metrics_dir else Window()
        charts = build_charts(metrics_dir, window, args.max_points) if metrics_dir else []
        annotations = load_annotations(Path(args.annotations) if args.annotations else None)

        output = Path(args.out) if args.out else default_output_path(inputs[0], env_dir or metrics_dir)
        output.write_text(
            render_html(inputs[0], env_dir, metrics_dir, env, window, charts, annotations),
            encoding="utf-8")
        print(f"Wrote {output}")
        if args.text:
            text_path = output.with_suffix(".txt")
            text_path.write_text(
                html_to_text(output.read_text(encoding="utf-8"), charts),
                encoding="utf-8")
            print(f"Wrote {text_path}")
        if args.pdf:
            pdf_path = output.with_suffix(".pdf")
            problem = print_pdf(output, pdf_path)
            print(problem or f"Wrote {pdf_path}", file=sys.stderr if problem else sys.stdout)
        if env_dir is None:
            print("No environment data found; the static sections were skipped.", file=sys.stderr)
        if metrics_dir is None:
            print("No metrics data found; the sampled charts were skipped.", file=sys.stderr)
        return 0
    finally:
        for workspace in workspaces:
            shutil.rmtree(workspace, ignore_errors=True)


def extract_package(package: Path, dest: Path) -> Path:
    with tarfile.open(package) as tar:
        safe_extract(tar, dest)
    dirs = [p for p in dest.iterdir() if p.is_dir()]
    if len(dirs) == 1:
        return dirs[0]
    return dest


def safe_extract(tar: tarfile.TarFile, dest: Path) -> None:
    dest_real = dest.resolve()
    for member in tar.getmembers():
        target = (dest / member.name).resolve()
        if not str(target).startswith(str(dest_real)):
            raise SystemExit(f"unsafe tar member path: {member.name}")
    tar.extractall(dest)


def default_output_path(input_path: Path, metrics_dir: Path) -> Path:
    if input_path.is_dir():
        return input_path / "metrics-report.html"
    base = input_path.name
    for suffix in (".tar.gz", ".tgz", ".tar"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    return Path.cwd() / f"{base}-report.html"


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------


def parse_timestamp(text: str) -> datetime | None:
    text = text.strip()
    for fmt in TS_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def read_window(metrics_dir: Path) -> Window:
    """Read the collection window the collector recorded."""
    window = Window()
    start = find_metric(metrics_dir, "collection_start")
    stop = find_metric(metrics_dir, "collection_stop")
    if start and start.exists():
        window.start = parse_timestamp(start.read_text(errors="replace"))
    if stop and stop.exists():
        window.stop = parse_timestamp(stop.read_text(errors="replace"))
    window.collector_statements, window.collector_streams = count_collector_statements(metrics_dir)
    window.collected_bytes = sum(f.stat().st_size for f in metrics_dir.rglob("*") if f.is_file())
    errors = find_metric(metrics_dir, "collector-errors.log")
    if errors and errors.exists():
        window.collector_errors = [line.strip() for line in
                                   errors.read_text(errors="replace").splitlines() if line.strip()]
    window.collector_errors = failed_samples(metrics_dir) + window.collector_errors
    status = find_metric(metrics_dir, "innodb_status.out.gz", "innodb_status.out")
    samples = []
    current: list[str] = []
    for line in open_text(status):
        if line.startswith("#TS"):
            if current:
                samples.append("".join(current))
            current = []
            continue
        current.append(line)
    if current:
        samples.append("".join(current))
    samples = [text for text in samples if not re.match(r"ERROR[ :]", text)]
    window.innodb_status_samples = len(samples)
    window.deadlocks = merge_deadlocks(parse_deadlock(text) for text in samples)
    return window


# The collector's SQL streams (metrics.py SQL_STREAMS and REPLICATION_STREAM).
# Every sample is one statement, preceded by one #TS marker.
COLLECTOR_SQL_STREAMS = (
    "global_status.out",
    "innodb_metrics.out",
    "innodb_status.out",
    "processlist.out",
    "statements.out",
    "table_io.out",
    "replica_status.out",
)


def failed_samples(metrics_dir: Path) -> list[str]:
    """A line for each SQL stream whose statement failed. The server's answer is then in the
    stream itself, in place of the sample; collector-errors.log holds only the tools."""
    lines = []
    for name in COLLECTOR_SQL_STREAMS:
        path = find_metric(metrics_dir, name + ".gz", name)
        samples = failed = 0
        error, first = "", False
        for line in open_text(path):
            if line.startswith("#TS"):
                samples += 1
                first = True
            elif first:
                first = False
                if re.match(r"ERROR[ :]", line):
                    failed += 1
                    error = error or line.strip()
        if failed:
            lines.append(f"{name}: {error} ({failed:,} of {samples:,} samples)")
    return lines


def count_collector_statements(metrics_dir: Path) -> tuple[int, int]:
    """(statements, streams): what the collector itself sent while sampling."""
    statements = streams = 0
    for name in COLLECTOR_SQL_STREAMS:
        path = find_metric(metrics_dir, name + ".gz", name)
        count = sum(1 for line in open_text(path) if line.startswith("#TS"))
        if count:
            statements += count
            streams += 1
    return statements, streams


def spread_evenly(count: int, window: Window) -> tuple[list[datetime | None], str]:
    """Timestamps for streams that carry none of their own.

    External tools such as vmstat print no timestamps, so the best available
    anchor is the recorded collection window. This is an approximation and is
    labelled as one in the report.
    """
    if count <= 0:
        return [], TIME_NONE
    if not (window.start and window.stop) or window.stop <= window.start:
        return [None] * count, TIME_NONE
    if count == 1:
        return [window.start], TIME_EVEN
    span = (window.stop - window.start).total_seconds()
    step = span / (count - 1)
    return (
        [window.start + timedelta_seconds(step * i) for i in range(count)],
        TIME_EVEN,
    )


def timedelta_seconds(seconds: float):
    from datetime import timedelta

    return timedelta(seconds=seconds)


def elapsed_seconds(before: datetime | None, after: datetime | None) -> float | None:
    if before is None or after is None:
        return None
    delta = (after - before).total_seconds()
    return delta if delta > 0 else None


def format_window(window: Window) -> str:
    if not window.start:
        return "collection window unknown"
    start = window.start.strftime("%Y-%m-%d %H:%M:%S")
    if not window.stop:
        return f"from {start}"
    same_day = window.start.date() == window.stop.date()
    stop = window.stop.strftime("%H:%M:%S" if same_day else "%Y-%m-%d %H:%M:%S")
    return f"{start} to {stop} ({format_duration(window.duration_s)})"


def format_window_data(window: Window) -> str:
    """The window, and how much the collector wrote for it."""
    text = format_window(window)
    if window.collected_bytes:
        text += f"; {human_bytes(window.collected_bytes)} of samples on disk"
    return text


def format_duration(seconds: float | None) -> str:
    if not seconds or seconds <= 0:
        return "unknown duration"
    seconds = int(round(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


# ---------------------------------------------------------------------------
# Chart building
# ---------------------------------------------------------------------------


def build_charts(metrics_dir: Path, window: Window, max_points: int) -> list[Chart]:
    charts: list[Chart] = []

    vmstat = parse_vmstat(find_metric(metrics_dir, "vmstat.out.gz", "vmstat.out"), window)
    charts.extend(vmstat_charts(vmstat))

    mpstat = parse_mpstat(find_metric(metrics_dir, "mpstat.out.gz", "mpstat.out"), window)
    charts.extend(mpstat_charts(mpstat))

    status = parse_key_value_samples(
        find_metric(
            metrics_dir,
            "global_status.out.gz",
            "global_status.out",
        ),
        window,
    )
    charts.extend(mariadb_status_charts(status))
    window.redo = redo_pressure(status)
    checkpoint = checkpoint_chart(status)
    if checkpoint:
        after = next((i + 1 for i, c in enumerate(charts)
                      if c.title == "InnoDB Log Waits and Locks"), len(charts))
        charts.insert(after, checkpoint)

    innodb_metrics = parse_innodb_metrics(
        find_metric(metrics_dir, "innodb_metrics.out.gz", "innodb_metrics.out"), window
    )
    charts.extend(innodb_metric_charts(innodb_metrics))

    transactions = parse_innodb_status_transactions(
        find_metric(metrics_dir, "innodb_status.out.gz", "innodb_status.out"), window
    )
    if transactions:
        # Next to the history list, which the same transactions make grow.
        after = next((i + 1 for i, c in enumerate(charts)
                      if c.title == "InnoDB History List Length"), len(charts))
        charts.insert(after, chart_from_samples(
            "Oldest Open InnoDB Transaction", "seconds", transactions, ["oldest_active_s"]))

    window.timeline = build_timeline(
        status, mpstat or vmstat, transactions,
        parse_processlist(find_metric(metrics_dir, "processlist.out.gz", "processlist.out")),
        parse_open_transactions(
            find_metric(metrics_dir, "innodb_status.out.gz", "innodb_status.out")))
    if window.timeline:
        window.timeline.lock_waits = parse_lock_waits(
            find_metric(metrics_dir, "innodb_status.out.gz", "innodb_status.out"))
        sampled = find_metric(metrics_dir, "statements.out.gz", "statements.out")
        window.timeline.loads = statement_loads(
            parse_statement_samples(sampled), max(60, window.timeline.step))
        window.timeline.tables = table_loads(parse_table_samples(
            find_metric(metrics_dir, "table_io.out.gz", "table_io.out")), max(60, window.timeline.step))
        if not (sampled and sampled.exists()):
            window.timeline.loads_state = "missing"
        elif not window.timeline.loads:
            window.timeline.loads_state = "empty"

    diskstats = parse_diskstats(
        find_metric(metrics_dir, "diskstats.out.gz", "diskstats.out"), window
    )
    charts.extend(diskstats_charts(diskstats))

    charts = [chart for chart in charts if useful(chart)]
    for chart in charts:
        chart.stats = {name: stats for name, values in chart.series.items()
                       if (stats := series_stats(values, chart.times)) is not None}
    return [downsample_chart(chart, max_points) for chart in charts]


def find_metric(root: Path, *names: str) -> Path | None:
    for name in names:
        direct = root / name
        if direct.exists():
            return direct
    wanted = set(names)
    for path in root.rglob("*"):
        if path.name in wanted:
            return path
    return None


def open_text(path: Path | None) -> Iterable[str]:
    if path is None or not path.exists():
        return []
    if path.suffix == ".gz":
        return gzip_lines(path)
    return path.open("r", encoding="utf-8", errors="replace")


def gzip_lines(path: Path) -> Iterable[str]:
    """The lines of a compressed file. One cut short, as when the collector was killed,
    gives what it holds up to the cut."""
    try:
        with gzip.open(path, "rb") as f:
            for line in f:
                yield line.decode("utf-8", "replace")
    except (EOFError, OSError, zlib.error):
        print(f"warning: {path.name} ends early; using what it holds", file=sys.stderr)


def parse_vmstat(path: Path | None, window: Window) -> Samples:
    rows: list[dict[str, float]] = []
    headers: list[str] = []
    for line in open_text(path):
        parts = line.split()
        if not parts:
            continue
        if parts[:2] == ["r", "b"]:
            headers = parts
            continue
        if not headers or not is_number(parts[0]) or len(parts) < len(headers):
            continue
        row = {}
        for key, value in zip(headers, parts):
            if is_number(value):
                row[key] = float(value)
        if row:
            rows.append(row)
    times, source = spread_evenly(len(rows), window)
    return Samples(times=times, rows=rows, time_source=source)


def vmstat_charts(samples: Samples) -> list[Chart]:
    if not samples:
        return []
    return [
        chart_from_samples("System CPU", "%", samples, ["us", "sy", "id", "wa", "st"]),
        chart_from_samples("System Memory", "KB", samples, ["free", "buff", "cache"]),
        chart_from_samples("System Processes", "count", samples, ["r", "b"]),
        chart_from_samples("System Swap", "KB/s", samples, ["si", "so"]),
        chart_from_samples(
            "System Interrupts and Context Switches", "/s", samples, ["in", "cs"]
        ),
    ]


def parse_mpstat(path: Path | None, window: Window) -> Samples:
    rows: list[dict[str, float]] = []
    headers: list[str] = []
    for line in open_text(path):
        parts = line.split()
        if not parts:
            continue
        if "CPU" in parts and any(p.startswith("%") for p in parts):
            cpu_idx = parts.index("CPU")
            headers = parts[cpu_idx:]
            continue
        if not headers or "all" not in [p.lower() for p in parts]:
            continue
        cpu_idx = next((i for i, p in enumerate(parts) if p.lower() == "all"), -1)
        if cpu_idx < 0:
            continue
        values = parts[cpu_idx : cpu_idx + len(headers)]
        row = {}
        for key, value in zip(headers, values):
            if key == "CPU":
                continue
            key = key.lstrip("%")
            if is_number(value):
                row[key] = float(value)
        if row:
            rows.append(row)
    times, source = spread_evenly(len(rows), window)
    return Samples(times=times, rows=rows, time_source=source)


def mpstat_charts(samples: Samples) -> list[Chart]:
    if not samples:
        return []
    return [
        chart_from_samples(
            "CPU Average",
            "%",
            samples,
            ["usr", "user", "sys", "system", "iowait", "irq", "soft", "idle"],
        ),
        chart_from_samples("CPU Interrupts", "/s", samples, ["intr/s"]),
    ]


def parse_key_value_samples(path: Path | None, window: Window) -> Samples:
    times: list[datetime | None] = []
    rows: list[dict[str, float]] = []
    current: dict[str, float] = {}
    current_ts: datetime | None = None
    pending_ts: datetime | None = None
    saw_marker = False

    for line in open_text(path):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#TS"):
            saw_marker = True
            if current:
                times.append(current_ts)
                rows.append(current)
                current = {}
            current_ts = parse_timestamp(stripped[3:])
            pending_ts = current_ts
            continue
        if stripped.startswith("+") or "Variable_name" in stripped:
            continue

        key = ""
        value = ""
        if "\t" in stripped:
            parts = stripped.split("\t")
            if len(parts) >= 2:
                key, value = parts[0], parts[1]
        elif "|" in stripped:
            parts = [p.strip() for p in stripped.strip("|").split("|")]
            if len(parts) >= 2:
                key, value = parts[0], parts[1]
        else:
            parts = stripped.split()
            if len(parts) == 2:
                key, value = parts
        if key and is_number(value):
            current[key] = float(value)
            current_ts = pending_ts
    if current:
        times.append(current_ts)
        rows.append(current)

    if saw_marker and any(t is not None for t in times):
        return Samples(times=times, rows=rows, time_source=TIME_EXACT)
    times, source = spread_evenly(len(rows), window)
    return Samples(times=times, rows=rows, time_source=source)


def mariadb_status_charts(samples: Samples) -> list[Chart]:
    if not samples:
        return []
    delta = deltas(samples)
    charts = [
        chart_from_samples("MariaDB Query Traffic", "/s", delta, ["Queries", "Questions"]),
        chart_from_samples(
            "MariaDB Connections",
            "/s",
            delta,
            ["Connections", "Aborted_connects", "Aborted_clients"],
        ),
        chart_from_samples(
            "MariaDB Threads",
            "count",
            samples,
            ["Threads_connected", "Threads_running", "Threads_cached", "Threads_created"],
        ),
        chart_from_samples(
            "MariaDB Statements",
            "/s",
            delta,
            ["Com_select", "Com_insert", "Com_update", "Com_delete", "Com_replace"],
        ),
        chart_from_samples(
            "Temporary Tables",
            "/s",
            delta,
            ["Created_tmp_tables", "Created_tmp_disk_tables"],
        ),
        chart_from_samples(
            "InnoDB Buffer Pool Reads",
            "/s",
            delta,
            ["Innodb_buffer_pool_read_requests", "Innodb_buffer_pool_reads"],
        ),
        chart_from_samples(
            "Row Access (Handler statistics)",
            "/s",
            delta,
            [
                "Handler_read_rnd_next",
                "Handler_read_key",
                "Handler_read_next",
                "Handler_write",
                "Handler_update",
                "Handler_delete",
            ],
        ),
        chart_from_samples(
            "InnoDB IO",
            "/s",
            delta,
            [
                "Innodb_data_reads",
                "Innodb_data_writes",
                "Innodb_data_fsyncs",
                "Innodb_log_writes",
                "Innodb_log_write_requests",
            ],
        ),
        chart_from_samples(
            "InnoDB Log Waits and Locks",
            "/s",
            delta,
            ["Innodb_log_waits", "Innodb_row_lock_waits", "Innodb_deadlocks"],
        ),
        # Undo records not yet purged. It climbs while any transaction keeps an
        # old read view open, and falls when that transaction ends: the trace a
        # long-running or forgotten transaction leaves.
        chart_from_samples(
            "InnoDB History List Length",
            "count",
            samples,
            ["Innodb_history_list_length"],
        ),
        chart_from_samples(
            "Open Tables and Files",
            "count",
            samples,
            ["Open_tables", "Open_files", "Opened_tables"],
        ),
        chart_from_samples(
            "Table Cache",
            "/s",
            delta,
            [
                "Table_open_cache_hits",
                "Table_open_cache_misses",
                "Table_open_cache_overflows",
            ],
        ),
        chart_from_samples(
            "Galera Traffic",
            "/s",
            delta,
            [
                "wsrep_replicated",
                "wsrep_received",
                "wsrep_replicated_bytes",
                "wsrep_received_bytes",
            ],
        ),
        chart_from_samples(
            "Galera Flow Control",
            "/s",
            delta,
            [
                "wsrep_flow_control_sent",
                "wsrep_flow_control_recv",
                "wsrep_flow_control_paused_ns",
            ],
        ),
    ]
    return charts


MIB = 1024.0 * 1024.0


def checkpoint_chart(samples: Samples) -> Chart | None:
    """Redo written but not yet checkpointed, against the most InnoDB allows.

    The gap between the two lines is the headroom: when the age reaches the
    maximum, writes wait for a checkpoint."""
    rows = []
    for row in samples.rows:
        age, most = row.get("Innodb_checkpoint_age"), row.get("Innodb_checkpoint_max_age")
        rows.append({"Innodb_checkpoint_age": age / MIB if age is not None else None,
                     "Innodb_checkpoint_max_age": most / MIB if most is not None else None})
    if not any(r["Innodb_checkpoint_age"] for r in rows):
        return None
    return chart_from_samples(
        "InnoDB Checkpoint Age", "MB",
        Samples(times=samples.times, rows=rows, time_source=samples.time_source),
        ["Innodb_checkpoint_age", "Innodb_checkpoint_max_age"])


def redo_pressure(samples: Samples) -> RedoPressure | None:
    peak, peak_idx, most = -1.0, -1, 0.0
    for idx, row in enumerate(samples.rows):
        age = row.get("Innodb_checkpoint_age")
        if age is not None and age > peak:
            peak, peak_idx = age, idx
            most = row.get("Innodb_checkpoint_max_age") or most
    if peak_idx < 0 or not most:
        return None
    result = RedoPressure(peak_age=peak, max_age=most, peak_time=samples.times[peak_idx])

    # Redo written in the busiest minute: the LSN moves by the bytes of redo
    # generated. Needs real timestamps to know what a minute is.
    if samples.time_source == TIME_EXACT:
        points = [(t, row["Innodb_lsn_current"]) for t, row in zip(samples.times, samples.rows)
                  if t is not None and row.get("Innodb_lsn_current") is not None]
        start = 0
        for end, (t_end, lsn_end) in enumerate(points):
            while (t_end - points[start][0]).total_seconds() > 60:
                start += 1
            written = lsn_end - points[start][1]
            if written > result.peak_minute_bytes:
                result.peak_minute_bytes, result.peak_minute_time = written, t_end
    return result


def parse_innodb_metrics(path: Path | None, window: Window) -> Samples:
    times: list[datetime | None] = []
    rows: list[dict[str, float]] = []
    current: dict[str, float] = {}
    current_ts: datetime | None = None
    saw_marker = False

    for line in open_text(path):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#TS"):
            saw_marker = True
            if current:
                times.append(current_ts)
                rows.append(current)
                current = {}
            current_ts = parse_timestamp(stripped[3:])
            continue
        if stripped.lower().startswith("name\t") or stripped.lower().startswith("name "):
            continue
        parts = stripped.split("\t") if "\t" in stripped else stripped.split()
        if len(parts) >= 3 and is_number(parts[2]):
            current[parts[0]] = float(parts[2])
    if current:
        times.append(current_ts)
        rows.append(current)

    if saw_marker and any(t is not None for t in times):
        return Samples(times=times, rows=rows, time_source=TIME_EXACT)
    times, source = spread_evenly(len(rows), window)
    return Samples(times=times, rows=rows, time_source=source)


def innodb_metric_charts(samples: Samples) -> list[Chart]:
    if not samples:
        return []
    delta = deltas(samples)
    return [
        chart_from_samples(
            "InnoDB Metrics: Buffer",
            "/s",
            delta,
            [
                "buffer_pool_reads",
                "buffer_pool_read_requests",
                "buffer_pool_write_requests",
                "buffer_pool_wait_free",
            ],
        ),
        chart_from_samples(
            "InnoDB Metrics: Pages",
            "/s",
            delta,
            ["buffer_pages_read", "buffer_pages_written", "buffer_pages_created"],
        ),
        chart_from_samples(
            "InnoDB Metrics: Locks",
            "/s",
            delta,
            ["lock_deadlocks", "lock_timeouts", "lock_row_lock_waits",
             "lock_row_lock_current_waits"],
        ),
        chart_from_samples(
            "InnoDB Metrics: Log",
            "/s",
            delta,
            ["log_writes", "log_write_requests", "log_waits", "os_log_bytes_written"],
        ),
    ]


_DEADLOCK_SECTION_END = re.compile(
    r"^(TRANSACTIONS|FILE I/O|INSERT BUFFER AND ADAPTIVE HASH INDEX|LOG|BUFFER POOL AND MEMORY|"
    r"ROW OPERATIONS|END OF INNODB MONITOR OUTPUT)$")
# InnoDB said "MySQL thread id" until MariaDB 10.6.
_DEADLOCK_THREAD = re.compile(r"^(?:MariaDB|MySQL) thread id \d+, OS thread handle \d+, query id \d+ (.*)$")
_IP_ADDRESS = re.compile(r"^(?:\d{1,3}(?:\.\d{1,3}){3}|[0-9a-fA-F]*:[0-9a-fA-F:.]*)$")


def thread_account(words: list[str]) -> tuple[str, str]:
    """(host, user) from the words InnoDB prints after "query id N": the host name, its
    address when the name was looked up, the user, then the state, any of which may be
    missing. A guess where it is ambiguous: the process list says it better."""
    if words[:2] == ["system", "user"]:
        return "", "system user"
    if len(words) >= 3 and _IP_ADDRESS.match(words[1]):
        return words[0], words[2]
    return (words[0], words[1]) if len(words) >= 2 else ("", "")
_RECORD_LOCK = re.compile(
    r"^RECORD LOCKS .*? index (\S+) of table (\S+)(?: /\* Partition (\S+) \*/)? trx id \S+ (.*)$")
_TABLE_LOCK = re.compile(r"^TABLE LOCK table (\S+) trx id \S+ (.*)$")


def parse_deadlock(status: str) -> Deadlock | None:
    """The latest deadlock in one SHOW ENGINE INNODB STATUS output, if any."""
    at = status.find("LATEST DETECTED DEADLOCK")
    if at < 0:
        return None
    lines = status[at:].splitlines()[1:]
    lines = [line for line in lines if not re.fullmatch(r"-+", line.strip())]
    if not lines:
        return None
    key = lines[0].strip()
    deadlock = Deadlock(key=key, time=parse_timestamp(key[:19]))
    tx: DeadlockTransaction | None = None
    state = ""
    statement: list[str] = []
    for line in lines[1:]:
        if _DEADLOCK_SECTION_END.match(line.strip()):
            break
        if re.match(r"^\*\*\* \(\d+\) TRANSACTION:", line):
            tx = DeadlockTransaction()
            deadlock.transactions.append(tx)
            state, statement = "header", []
            continue
        if line.startswith("*** WE ROLL BACK TRANSACTION"):
            match = re.search(r"\((\d+)\)", line)
            deadlock.rolled_back = int(match.group(1)) if match else 0
            break
        # "*** (1) WAITING FOR THIS LOCK" until MariaDB 10.6, without the number since.
        if re.match(r"^\*\*\* (?:\(\d+\) )?WAITING FOR THIS LOCK", line):
            if tx is not None and statement and not tx.statement:
                tx.statement = literal_free(" ".join(statement))
            state = "waiting"
            continue
        if line.startswith("*** "):
            if tx is not None and statement and not tx.statement:
                tx.statement = literal_free(" ".join(statement))
            state = "other"
            continue
        if tx is None:
            continue
        if state == "header":
            match = _DEADLOCK_THREAD.match(line)
            if match:
                host, user = thread_account(match.group(1).split())
                tx.account = f"{user}@{host}"
                state = "statement"
            continue
        if state == "statement":
            statement.append(line.strip())
            continue
        if state == "waiting" and not tx.waits_for:
            match = _RECORD_LOCK.match(line)
            if match:
                index, table, partition, mode = match.groups()
                mode = re.sub(r"\s*waiting$", "", mode)
                tx.waits_for = (f"{mode} on {table}" + (f" partition {partition}" if partition else "")
                                + f", index {index}")
                continue
            match = _TABLE_LOCK.match(line)
            if match:
                table, mode = match.groups()
                mode = re.sub(r"\s*waiting$", "", mode)
                tx.waits_for = f"table {mode} on {table}"
    return deadlock if deadlock.transactions else None


def merge_deadlocks(found: Iterable[Deadlock | None]) -> list[Deadlock]:
    """Distinct deadlocks, oldest first. Every sample repeats the latest one."""
    seen: dict[str, Deadlock] = {}
    for deadlock in found:
        if deadlock is not None and deadlock.key not in seen:
            seen[deadlock.key] = deadlock
    return sorted(seen.values(), key=lambda d: d.time or datetime.min)


# Read left to right, so a quote inside a comment or a name does not start a string.
# Comments go, as in Performance Schema's digests: they often carry request ids or
# user data. Optimizer hints and version comments (/*+ and /*!) hold SQL and stay.
_SQL_TOKEN = re.compile(
    r"(?P<comment>/\*(?![!+]).*?(?:\*/|$)|--[ \t][^\n]*|#[^\n]*)"
    r"|(?P<name>`(?:[^`]|``)*`?)"
    r"|(?P<value>'(?:[^'\\]|\\.|'')*'?|\"(?:[^\"\\]|\\.)*\""
    r"?|(?<![\w$.])(?:0x[0-9a-fA-F]+|\d+(?:\.\d+)?(?:e[-+]?\d+)?)\b)", re.S | re.I)


def literal_free(sql: str) -> str:
    """A statement with its literal values replaced by ? and its comments left out, so
    repeats group together. InnoDB prints statements cut short, so a string may have no
    closing quote."""
    text = _SQL_TOKEN.sub(
        lambda m: " " if m.group("comment") else m.group("name") or "?", sql)
    text = re.sub(r"\(\s*\?(?:\s*,\s*\?)+\s*\)", "(?+)", text)
    # Any number of rows is one statement, as in Performance Schema.
    text = re.sub(r"\((\?\+?)\)(?:\s*,\s*\(\?\+?\))+", r"(\1) /* , ... */", text)
    return re.sub(r"\s+", " ", text).strip()


_PROCESS_ROW = re.compile(r"^\*+ \d+\. row \*+$")
_PROCESS_FIELD = re.compile(r"^ *(Id|User|Host|db|Command|Time|State|Info|Progress): ?(.*)$")


def parse_processlist(path: Path | None) -> list[tuple[datetime, list[Session]]]:
    shapes: dict[str, str] = {}

    def shape(statement: str) -> str:
        found = shapes.get(statement)
        if found is None:
            found = shapes[statement] = sys.intern(literal_free(statement))
        return found

    """The SHOW FULL PROCESSLIST samples, without the collector's own statement.

    A statement may span lines, so only the Progress line ends it."""
    samples: list[tuple[datetime, list[Session]]] = []
    fields: dict[str, str] = {}
    info: list[str] = []
    in_statement = False
    # A sample that holds no row failed, for example with "Too many connections": a good
    # one always holds the collector's own session.
    answered: set[int] = set()

    def finish() -> None:
        if info:
            fields["Info"] = "\n".join(info)
            info.clear()
        if fields and samples:
            answered.add(len(samples) - 1)
            statement = fields.get("Info", "").strip()
            if not is_collector_sample(statement):
                # The same few names and statements repeat in every sample: keep one copy.
                samples[-1][1].append(Session(
                    thread=fields.get("Id", ""), user=sys.intern(fields.get("User", "")),
                    host=sys.intern(fields.get("Host", "")),
                    command=sys.intern(fields.get("Command", "")),
                    seconds=number(fields.get("Time")),
                    state=sys.intern(fields.get("State", "").strip()),
                    statement="" if statement == "NULL" else shape(statement)))
        fields.clear()

    skip = True
    for line in open_text(path):
        if line.startswith("#TS"):
            finish()
            in_statement = False
            moment = parse_timestamp(line[3:])
            skip = moment is None
            if moment is not None:
                samples.append((moment, []))
            continue
        if skip:
            continue
        text = line.rstrip("\n")
        if _PROCESS_ROW.match(text):
            finish()
            in_statement = False
            continue
        match = _PROCESS_FIELD.match(text)
        if in_statement and not (match and match.group(1) == "Progress"):
            info.append(text)
        elif match:
            if match.group(1) == "Info":
                info.append(match.group(2))
            else:
                fields[match.group(1)] = match.group(2)
            in_statement = match.group(1) == "Info"
    finish()
    return [sample for i, sample in enumerate(samples) if i in answered]


_ACTIVE_TRANSACTION = re.compile(r"^---TRANSACTION .*?, ACTIVE (?:\(PREPARED\) )?(\d+) sec")

# A transaction open this long is worth naming. Most take milliseconds, and one
# caught in two samples in a row has been open for at least a minute.
OPEN_TRANSACTION_S = 30


def parse_open_transactions(
        path: Path | None) -> list[tuple[datetime, list[tuple[str, str, float, int, int]]]]:
    """Per SHOW ENGINE INNODB STATUS sample, each transaction open for a while:
    (thread id, account, seconds, row locks, undo log entries)."""
    samples: list[tuple[datetime, list[tuple[str, str, float, int, int]]]] = []
    age: float | None = None
    locks = undo = 0
    for line in open_text(path):
        if line.startswith("#TS"):
            age = None
            moment = parse_timestamp(line[3:])
            if moment is not None:
                samples.append((moment, []))
            continue
        if not samples:
            continue
        if line.startswith("---TRANSACTION"):
            match = _ACTIVE_TRANSACTION.match(line)
            age = float(match.group(1)) if match else None
            locks = undo = 0
            continue
        if age is None or age < OPEN_TRANSACTION_S:
            continue
        if "lock struct(s)" in line:
            found = re.search(r"(\d+) row lock\(s\)", line)
            locks = int(found.group(1)) if found else 0
            found = re.search(r"undo log entries (\d+)", line)
            undo = int(found.group(1)) if found else 0
        match = re.match(r"^(?:MariaDB|MySQL) thread id (\d+), .*?query id \d+ ?(.*)$", line)
        if match:
            samples[-1][1].append((match.group(1), thread_account(match.group(2).split())[1],
                                   age, locks, undo))
            age = None
    return samples


_LOCK_WAITED = re.compile(r"^------- TRX HAS BEEN WAITING (\d+) (us|SEC) FOR THIS LOCK")


def parse_lock_waits(path: Path | None) -> list[LockWait]:
    """Sessions waiting for a lock in the TRANSACTIONS section of each InnoDB status
    sample: a transaction marked LOCK WAIT, then its thread, its statement, how long it
    had waited (microseconds since MariaDB 10.6, seconds before) and the lock it wanted. The
    deadlock section prints its transactions without the leading dashes, so it is not read."""
    found: list[LockWait] = []
    moment: datetime | None = None
    # Only a transaction of the TRANSACTIONS section, which starts with "---TRANSACTION",
    # can begin a wait: the deadlock section before it has LOCK WAIT lines too.
    state = "outside"
    thread = account = ""
    statement: list[str] = []
    waited = 0.0
    for line in open_text(path):
        if line.startswith("#TS"):
            moment, state = parse_timestamp(line[3:]), "outside"
            continue
        if moment is None:
            continue
        if line.startswith("---TRANSACTION"):
            state = ""
            continue
        if line.startswith("LOCK WAIT ") and state == "":
            state, thread, account, statement = "header", "", "", []
            continue
        if state == "header":
            match = re.match(r"^(?:MariaDB|MySQL) thread id (\d+), .*?query id \d+ ?(.*)$", line)
            if match:
                thread, account = match.group(1), thread_account(match.group(2).split())[1]
                state = "statement"
            continue
        if state == "statement":
            match = _LOCK_WAITED.match(line)
            if match:
                waited = float(match.group(1)) / (1e6 if match.group(2) == "us" else 1)
                state = "lock"
            else:
                statement.append(line.strip())
            continue
        if state == "lock":
            match = _RECORD_LOCK.match(line)
            lock = ""
            if match:
                index, table, partition, _ = match.groups()
                lock = (f"index {index} of {table}"
                        + (f" partition {partition}" if partition else ""))
            else:
                match = _TABLE_LOCK.match(line)
                if match:
                    lock = f"table lock on {match.group(1)}"
            if lock:
                found.append(LockWait(moment, thread, account,
                                      literal_free(" ".join(statement)), lock, waited))
            state = "done"
    return found


# Counter columns of the timeline: key, the status counters added up, and whether
# the cell is a rate per second or a count for the whole step.
TIMELINE_COUNTERS = (
    ("statements", ("Questions",), "rate"),
    ("selects", ("Com_select",), "rate"),
    ("writes", ("Com_insert", "Com_insert_select", "Com_update", "Com_update_multi", "Com_delete",
                "Com_delete_multi", "Com_replace", "Com_replace_select", "Com_load"), "rate"),
    ("slow", ("Slow_queries",), "count"),
    ("index_rows", ("Handler_read_key", "Handler_read_next", "Handler_read_prev",
                    "Handler_read_first", "Handler_read_last"), "rate"),
    ("scan_rows", ("Handler_read_rnd_next",), "rate"),
    ("disk_reads", ("Innodb_buffer_pool_reads",), "rate"),
    ("lock_waits", ("Innodb_row_lock_waits",), "count"),
    ("deadlocks", ("Innodb_deadlocks",), "count"),
    ("refused", ("Connection_errors_max_connections",), "count"),
    ("aborted", ("Aborted_connects",), "count"),
    # Not columns: these feed only the list of stretches that stand out.
    ("connects", ("Connections",), "count"),
    ("redo", ("Innodb_os_log_written",), "rate"),
    ("lock_time", ("Innodb_row_lock_time",), "count"),
    ("tmp_disk", ("Created_tmp_disk_tables",), "count"),
)

TIMELINE_STEPS = (10, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 21600, 43200, 86400)


@dataclass
class StatementLoad:
    """One statement's calls and time per minute, for each timeline step in which it was
    sampled. A step missing is one where nobody knows."""
    statement: str
    calls: dict[datetime, float] = field(default_factory=dict)
    ms: dict[datetime, float] = field(default_factory=dict)
    minutes: dict[datetime, float] = field(default_factory=dict)
    # The step its first call fell in, when that was inside the window.
    born: datetime | None = None


@dataclass
class StatementTotals:
    """One row of a Performance Schema digest sample: totals since the server started."""
    statement: str
    calls: float
    ms: float
    # Seconds since its first call, by the server's clock, which may not be the collector's.
    age: float | None


def parse_statement_samples(
        path: Path | None) -> list[tuple[datetime, dict[str, StatementTotals]]]:
    """Per sample of Performance Schema's statement totals, the totals by digest."""
    samples: list[tuple[datetime, dict[str, StatementTotals]]] = []
    header: list[str] | None = None
    for line in open_text(path):
        if line.startswith("#TS"):
            moment = parse_timestamp(line[3:])
            header = None
            if moment is not None:
                samples.append((moment, {}))
            continue
        cells = line.rstrip("\n").split("\t")
        if header is None:
            header = cells if "digest" in cells else None
            continue
        if not samples or len(cells) != len(header):
            continue
        r = dict(zip(header, cells))
        age = r.get("age_s", "")
        samples[-1][1][f"{r.get('schema_name', '')} {r['digest']}"] = StatementTotals(
            r.get("statement", ""), number(r.get("count_star")), number(r.get("total_ms")),
            number(age) if re.fullmatch(r"\d+(?:\.\d+)?", age) else None)
    return samples


def statement_loads(samples: list[tuple[datetime, dict[str, StatementTotals]]],
                    step: int) -> list[StatementLoad]:
    """What each statement did between one sample and the next, filed under the step the
    middle of that time fell in. The ones that took the most time first."""
    loads: dict[str, StatementLoad] = {}
    covered: dict[datetime, float] = {}
    for (before, earlier), (moment, now) in zip(samples, samples[1:]):
        seconds = (moment - before).total_seconds()
        if seconds <= 0 or not earlier or not now:
            continue
        middle = before + timedelta_seconds(seconds / 2)
        midnight = middle.replace(hour=0, minute=0, second=0, microsecond=0)
        at = midnight + timedelta_seconds((middle - midnight).total_seconds() // step * step)
        covered[at] = covered.get(at, 0.0) + seconds / 60
        for key, total in now.items():
            base = earlier.get(key)
            new = base is None
            if new:
                # Only the heaviest statements are sampled. One that just entered the list
                # may have been running for days: its total is this interval's only if its
                # first call came after the last sample.
                if total.age is None or total.age > seconds + 1:
                    continue
                base = StatementTotals(total.statement, 0.0, 0.0, None)
            if total.calls < base.calls or total.ms < base.ms or is_collector_sample(total.statement):
                continue  # the totals were reset
            load = loads.setdefault(key, StatementLoad(total.statement))
            if new and load.born is None:
                load.born = at
            load.calls[at] = load.calls.get(at, 0.0) + total.calls - base.calls
            load.ms[at] = load.ms.get(at, 0.0) + total.ms - base.ms
            load.minutes[at] = load.minutes.get(at, 0.0) + seconds / 60
    for load in loads.values():
        if load.born is not None:
            # Before its first call it ran zero times: that is known, not missing.
            for at, length in covered.items():
                if at < load.born:
                    load.calls[at], load.ms[at], load.minutes[at] = 0.0, 0.0, length
        for at, length in load.minutes.items():
            load.calls[at] /= length
            load.ms[at] /= length
    return sorted(loads.values(), key=lambda q: -sum(q.ms.values()))


TABLE_OPS = (("count_fetch", "read"), ("count_insert", "inserted"),
             ("count_update", "updated"), ("count_delete", "deleted"))
TABLE_SAMPLE_ROWS = 200  # the collector's LIMIT


@dataclass
class TableLoad:
    """Rows read and written in one table per minute, for each timeline step in which it
    was sampled."""
    table: str
    rows: dict[str, dict[datetime, float]] = field(default_factory=dict)


def parse_table_samples(path: Path | None) -> list[tuple[datetime, dict[str, list[float]]]]:
    """Per sample of Performance Schema's table I/O totals, the four counts by table."""
    samples: list[tuple[datetime, dict[str, list[float]]]] = []
    header: list[str] | None = None
    for line in open_text(path):
        if line.startswith("#TS"):
            moment = parse_timestamp(line[3:])
            header = None
            if moment is not None:
                samples.append((moment, {}))
            continue
        cells = line.rstrip("\n").split("\t")
        if header is None:
            header = cells if "object_name" in cells else None
            continue
        if not samples or len(cells) != len(header):
            continue
        r = dict(zip(header, cells))
        samples[-1][1][f"{r.get('object_schema', '')}.{r.get('object_name', '')}"] = [
            number(r.get(column)) for column, _ in TABLE_OPS]
    return samples


def table_loads(samples: list[tuple[datetime, dict[str, list[float]]]],
                step: int) -> list[TableLoad]:
    """What each table did between one sample and the next, per minute, filed under the
    step the middle of that time fell in. The busiest tables first."""
    loads: dict[str, TableLoad] = {}
    minutes: dict[str, dict[datetime, float]] = {}
    for (before, earlier), (moment, now) in zip(samples, samples[1:]):
        seconds = (moment - before).total_seconds()
        if seconds <= 0 or not earlier or not now:
            continue
        middle = before + timedelta_seconds(seconds / 2)
        midnight = middle.replace(hour=0, minute=0, second=0, microsecond=0)
        at = midnight + timedelta_seconds((middle - midnight).total_seconds() // step * step)
        for table, counts in now.items():
            base = earlier.get(table)
            if base is None:
                # Not in a full list: unknown. Not in a shorter one: nothing had touched it.
                if len(earlier) >= TABLE_SAMPLE_ROWS:
                    continue
                base = [0.0] * len(TABLE_OPS)
            if any(c < b for c, b in zip(counts, base)):
                continue  # the totals were reset, or the table was rebuilt
            load = loads.setdefault(table, TableLoad(table))
            for (_, op), c, b in zip(TABLE_OPS, counts, base):
                series = load.rows.setdefault(op, {})
                series[at] = series.get(at, 0.0) + c - b
            spent = minutes.setdefault(table, {})
            spent[at] = spent.get(at, 0.0) + seconds / 60
    for table, load in loads.items():
        for series in load.rows.values():
            for at in series:
                series[at] /= minutes[table][at]
    return sorted(loads.values(), key=lambda t: -sum(
        sum(v.values()) for op, v in t.rows.items() if op != "read"))


def render_table_loads(timeline: Timeline, clock: str) -> str:
    """When a table had far more rows read or written than usual. Unlike the digest totals,
    this counts prepared statements too, though it cannot say which statement it was."""
    if not timeline.tables:
        return ""
    step = max(60, timeline.step)
    rows, plain = [], 0
    for load in timeline.tables:
        found = []
        for _, op in TABLE_OPS:
            series = load.rows.get(op, {})
            if len(series) < 5:
                continue
            level = statistics.median(series.values())
            more = find_stretches(dict(sorted(series.items())), level, 1.5,
                                  max(LOAD_CALLS_LEAST, 0.1 * level), step)
            if more:
                found.append([html.escape(load.table), op, format_number(level) if level else "0",
                              stretches_text(more, clock, format_number, 4)])
        if found:
            rows.extend(found)
        else:
            plain += 1
    if not rows:
        return ""
    return (
        "<h3>Tables over time</h3>"
        '<p class="lead">Rows read, inserted, updated and deleted in each table per minute, from '
        "Performance Schema's table I/O totals sampled once a minute. They count every statement, "
        "prepared ones included, but not which statement it was: compare the times with "
        "<em>Statements over time</em> and the timeline. Listed when a figure was at least 1.5 "
        "times its usual level (its median) and clearly more; in brackets, the highest minute and when it was. A rise "
        "in rows read with no rise in disk reads is the same rows read again."
        + (f" {plain} other table{'s' if plain > 1 else ''} showed no such rise." if plain else "")
        + "</p>"
        + table_html(["Table", "Rows", "Usual per minute", "Well above usual"], rows))


def timeline_step(seconds: float) -> int:
    """The shortest step that keeps the timeline to a length people read: a minute
    for an hour's window, half a minute for ten minutes."""
    for step in TIMELINE_STEPS:
        if seconds / step <= (30 if step < 60 else 75):
            return step
    return TIMELINE_STEPS[-1]


def build_timeline(status: Samples, cpu: Samples, transactions: Samples,
                   processes: list[tuple[datetime, list[Session]]],
                   opened: list[tuple[datetime, list[tuple[str, str, float, int, int]]]],
                   ) -> Timeline | None:
    """Line the sampled streams up on the clock. Reads every sample, not the charts."""
    known = [t for t in status.times if t is not None] + [t for t, _ in processes]
    if len(known) < 2 or max(known) <= min(known):
        return None
    timeline = Timeline(step=timeline_step((max(known) - min(known)).total_seconds()),
                        exact=status.time_source != TIME_EVEN)

    def row_start(moment: datetime) -> datetime:
        midnight = moment.replace(hour=0, minute=0, second=0, microsecond=0)
        steps = int((moment - midnight).total_seconds() // timeline.step)
        return midnight + timedelta_seconds(steps * timeline.step)

    def row_at(moment: datetime) -> TimelineRow:
        return timeline.rows.setdefault(row_start(moment), TimelineRow())

    def gauge(moment: datetime | None, key: str, value: float | None) -> None:
        if moment is not None and value is not None:
            row_at(moment).gauges.setdefault(key, []).append(value)

    for idx, sample in enumerate(status.rows):
        moment = status.times[idx]
        if moment is None:
            continue
        gauge(moment, "running", sample.get("Threads_running"))
        gauge(moment, "connected", sample.get("Threads_connected"))
        gauge(moment, "history", sample.get("Innodb_history_list_length"))
        age, most = sample.get("Innodb_checkpoint_age"), sample.get("Innodb_checkpoint_max_age")
        if age is not None and most:
            gauge(moment, "checkpoint", age / most * 100)
        earlier = status.times[idx - 1] if idx else None
        if earlier is None:
            continue
        row, before = row_at(moment), status.rows[idx - 1]
        # A sample cut short may lack Uptime: that is no restart.
        if "Uptime" in sample and "Uptime" in before and sample["Uptime"] < before["Uptime"]:
            # Every counter started again from zero: the difference means nothing.
            row.restarted = True
            continue
        # Two samples can carry the same second. What was counted between them still counts.
        gap = max(0.0, (moment - earlier).total_seconds())
        pieces = [(row, gap)]
        if gap > timeline.step:
            # Samples are missing. Spread what was counted over the rows the gap covers,
            # rather than pile it into the last.
            pieces, at = [], earlier
            while at < moment:
                start = row_start(at)
                end = min(moment, start + timedelta_seconds(timeline.step))
                piece = row_at(at)
                piece.spread = piece.spread or start > earlier
                pieces.append((piece, (end - at).total_seconds()))
                at = end
        for piece, seconds in pieces:
            share = seconds / gap if gap else 1.0
            piece.seconds += seconds
            for key, names, _ in TIMELINE_COUNTERS:
                for name in names:
                    if name in sample and name in before:
                        piece.counters[key] = (piece.counters.get(key, 0.0)
                                               + max(0.0, sample[name] - before[name]) * share)

    timeline.cpu_exact = cpu.time_source != TIME_EVEN or not cpu.rows
    for moment, sample in zip(cpu.times, cpu.rows):
        idle = sample.get("idle", sample.get("id"))
        waiting = sample.get("iowait", sample.get("wa", 0.0))
        gauge(moment, "cpu", None if idle is None else max(0.0, 100.0 - idle - waiting))
    for moment, sample in zip(transactions.times, transactions.rows):
        gauge(moment, "oldest_trx", sample.get("oldest_active_s"))

    timeline.process_samples = len(processes)
    timeline.sessions_seen = sum(len(sessions) for _, sessions in processes)
    for moment, sessions in processes:
        row = row_at(moment)
        now: dict[str, int] = {}
        stuck: dict[str, int] = {}
        held: dict[str, list[int]] = {}
        for session in sessions:
            if (session.command not in ("Daemon", "Slave_IO", "Slave_SQL", "Slave_worker",
                                        "Binlog Dump") and session.user != "system user"):
                # The port differs per connection; the rest says who it is.
                account = f"{session.user}@{session.host.rpartition(':')[0] or session.host}"
                counts = held.setdefault(account, [0, 0])
                counts[0] += 1
                counts[1] += not session.running
            if not session.running:
                continue
            now[session.statement] = now.get(session.statement, 0) + 1
            if session.state.startswith("Waiting"):
                stuck[session.state] = stuck.get(session.state, 0) + 1
            seen = timeline.statements.setdefault(session.statement, StatementSighting())
            seen.accounts.add(session.user)
            if session.user != "system user":
                # A replica thread's Time can be its lag behind the primary.
                seen.longest = max(seen.longest, session.seconds)
        for account, (total, idle) in held.items():
            timeline.accounts.setdefault(account, []).append((moment, total, idle))
        for shape, sessions_now in now.items():
            seen = timeline.statements[shape]
            seen.samples += 1
            seen.sessions += sessions_now
            seen.most_at_once = max(seen.most_at_once, sessions_now)
            seen.first = seen.first or moment
            seen.last = moment
            row.running[shape] = max(row.running.get(shape, 0), sessions_now)
        for state, sessions_now in stuck.items():
            row.waiting[state] = max(row.waiting.get(state, 0), sessions_now)
        row.running_samples.append(now)

    timeline.transaction_samples = len(opened)
    timeline.open_transactions = follow_transactions(opened, processes)
    return timeline


def follow_transactions(opened: list[tuple[datetime, list[tuple[str, str, float, int, int]]]],
                        processes: list[tuple[datetime, list[Session]]]) -> list[OpenTransaction]:
    """One entry per transaction, however many samples saw it, longest first.

    The same thread with the same start time is the same transaction. Its number is
    no guide: InnoDB gives it one only when it first writes or locks."""
    found: list[OpenTransaction] = []
    by_thread: dict[str, list[OpenTransaction]] = {}
    times = [moment for moment, _ in processes]
    for moment, transactions in opened:
        # The two streams are sampled one after the other, so normally within a second.
        at = bisect.bisect_left(times, moment)
        near = [i for i in (at - 1, at) if 0 <= i < len(times)
                and abs((times[i] - moment).total_seconds()) <= 5]
        nearest = min(near, key=lambda i: abs((times[i] - moment).total_seconds()), default=None)
        sessions = ({session.thread: session for session in processes[nearest][1]}
                    if nearest is not None else {})
        for thread, account, age, locks, undo in transactions:
            started = moment - timedelta_seconds(age)
            same = by_thread.setdefault(thread, [])
            match = next((t for t in same if abs((t.started - started).total_seconds()) <= 3), None)
            if match is None:
                match = OpenTransaction(thread=thread, account=account, started=started,
                                        last_seen=moment)
                found.append(match)
                same.append(match)
            match.last_seen = moment
            match.samples += 1
            match.row_locks = max(match.row_locks, locks)
            match.undo_entries = max(match.undo_entries, undo)
            match.looked = match.looked or nearest is not None
            session = sessions.get(thread)
            if session:
                # InnoDB's line can be read more than one way; the process list's cannot.
                match.account = session.user or match.account
                doing = session.statement if session.running else "idle"
                match.doing[doing] = match.doing.get(doing, 0) + 1
    return sorted(found, key=lambda t: -t.seconds)


def parse_innodb_status_transactions(path: Path | None, window: Window) -> Samples:
    """Age of the oldest active transaction in each SHOW ENGINE INNODB STATUS sample.

    Read from the "---TRANSACTION ..., ACTIVE n sec" lines of the TRANSACTIONS
    section; the deadlock section's lines lack the leading dashes. Sampled once a
    minute, so it shows a transaction held open for minutes, not a brief one."""
    times: list[datetime | None] = []
    rows: list[dict[str, float]] = []
    current: dict[str, float] | None = None
    for line in open_text(path):
        if line.startswith("#TS"):
            current = {"oldest_active_s": 0.0}
            times.append(parse_timestamp(line[3:]))
            rows.append(current)
            continue
        if current is None:
            continue
        match = _ACTIVE_TRANSACTION.match(line.strip())
        if match:
            current["oldest_active_s"] = max(current["oldest_active_s"], float(match.group(1)))
    if any(t is not None for t in times):
        return Samples(times=times, rows=rows, time_source=TIME_EXACT)
    times, source = spread_evenly(len(rows), window)
    return Samples(times=times, rows=rows, time_source=source)


def parse_diskstats(
    path: Path | None, window: Window
) -> dict[str, Samples]:
    times: list[datetime | None] = []
    samples: list[dict[str, list[float]]] = []
    current: dict[str, list[float]] = {}
    current_ts: datetime | None = None
    saw_marker = False

    for line in open_text(path):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#TS") or stripped.startswith("TS "):
            saw_marker = True
            if current:
                times.append(current_ts)
                samples.append(current)
                current = {}
            current_ts = parse_timestamp(stripped[3:])
            continue
        parts = stripped.split()
        if len(parts) < 14 or not parts[0].isdigit():
            continue
        disk = parts[2]
        if ignore_disk(disk):
            continue
        values = [float(v) for v in parts[3:] if is_number(v)]
        if len(values) >= 11:
            current[disk] = values
    if current:
        times.append(current_ts)
        samples.append(current)

    if not (saw_marker and any(t is not None for t in times)):
        times, _ = spread_evenly(len(samples), window)
        source = TIME_EVEN if any(t is not None for t in times) else TIME_NONE
    else:
        source = TIME_EXACT

    by_disk: dict[str, Samples] = {}
    for idx in range(1, len(samples)):
        prev, cur = samples[idx - 1], samples[idx]
        seconds = elapsed_seconds(times[idx - 1], times[idx]) if times else None
        if seconds is None:
            seconds = 1.0
        for disk, now in cur.items():
            before = prev.get(disk)
            if not before:
                continue
            rd_ios = per_second(now[0], before[0], seconds)
            rd_merges = per_second(now[1], before[1], seconds)
            rd_sectors = per_second(now[2], before[2], seconds)
            rd_ms = per_second(now[3], before[3], seconds)
            wr_ios = per_second(now[4], before[4], seconds)
            wr_merges = per_second(now[5], before[5], seconds)
            wr_sectors = per_second(now[6], before[6], seconds)
            wr_ms = per_second(now[7], before[7], seconds)
            io_ms = per_second(now[9], before[9], seconds)
            weighted_ms = per_second(now[10], before[10], seconds)
            row = {
                "read_iops": rd_ios,
                "write_iops": wr_ios,
                "read_mib_s": rd_sectors * 512 / 1024 / 1024,
                "write_mib_s": wr_sectors * 512 / 1024 / 1024,
                "read_merges": rd_merges,
                "write_merges": wr_merges,
                "read_latency_ms": rd_ms / rd_ios if rd_ios > 0 else 0,
                "write_latency_ms": wr_ms / wr_ios if wr_ios > 0 else 0,
                "util_pct": min(io_ms / 10, 100),
                "queue_depth": weighted_ms / 1000,
            }
            entry = by_disk.setdefault(disk, Samples(time_source=source))
            entry.times.append(times[idx] if times else None)
            entry.rows.append(row)
    return by_disk


def diskstats_charts(disks: dict[str, Samples]) -> list[Chart]:
    charts: list[Chart] = []
    for disk in sorted(disks)[:8]:
        samples = disks[disk]
        charts.extend(
            [
                chart_from_samples(
                    f"Disk {disk} IOPS", "ops/s", samples, ["read_iops", "write_iops"]
                ),
                chart_from_samples(
                    f"Disk {disk} Throughput",
                    "MiB/s",
                    samples,
                    ["read_mib_s", "write_mib_s"],
                ),
                chart_from_samples(
                    f"Disk {disk} Latency",
                    "ms",
                    samples,
                    ["read_latency_ms", "write_latency_ms"],
                ),
                chart_from_samples(
                    f"Disk {disk} Utilization",
                    "% / depth",
                    samples,
                    ["util_pct", "queue_depth"],
                ),
            ]
        )
    return charts


def ignore_disk(name: str) -> bool:
    return bool(re.match(r"^(loop|ram|fd|sr|dm-\d+$)", name))


def per_second(now: float, before: float, seconds: float) -> float:
    """Counter difference converted to a per-second rate."""
    diff = now - before
    if diff < 0 or seconds <= 0:
        return 0
    return diff / seconds


def deltas(samples: Samples) -> Samples:
    """Convert cumulative counters into per-second rates using real elapsed time.

    Sample i covers the interval (t[i-1], t[i]] and is labelled with t[i]. A
    counter that goes backwards means the server restarted or the counter
    wrapped, so the point becomes a gap rather than a fake zero.
    """
    times: list[datetime | None] = []
    rows: list[dict[str, float | None]] = []
    for idx in range(1, len(samples.rows)):
        prev, cur = samples.rows[idx - 1], samples.rows[idx]
        seconds = elapsed_seconds(samples.times[idx - 1], samples.times[idx])
        if seconds is None:
            seconds = 1.0
        row: dict[str, float | None] = {}
        for key, value in cur.items():
            if key not in prev:
                continue
            diff = value - prev[key]
            row[key] = None if diff < 0 else diff / seconds
        times.append(samples.times[idx])
        rows.append(row)
    return Samples(times=times, rows=rows, time_source=samples.time_source)


def chart_from_samples(
    title: str, unit: str, samples: Samples, keys: list[str]
) -> Chart:
    series: dict[str, list[float | None]] = {}
    for wanted in keys:
        for key in match_keys(samples.rows, wanted):
            values = [row.get(key) for row in samples.rows]
            if any(v not in (None, 0) for v in values):
                series[key] = values
    return Chart(
        title=title,
        unit=unit,
        series=series,
        times=list(samples.times),
        time_source=samples.time_source,
    )


def match_keys(rows: list[dict[str, float]], pattern: str) -> list[str]:
    keys = sorted({key for row in rows for key in row})
    if pattern.endswith("*"):
        prefix = pattern[:-1]
        return [key for key in keys if key.startswith(prefix)]
    if pattern in keys:
        return [pattern]
    return []


def useful(chart: Chart) -> bool:
    return bool(chart.series) and any(
        any(value not in (None, 0) for value in values) for values in chart.series.values()
    )


def downsample_chart(chart: Chart, max_points: int) -> Chart:
    """Thin a chart to about `max_points` points without losing its peaks.

    Each run of samples becomes two points, its lowest and highest value in the order
    they came. Keeping every n-th sample instead drops any spike shorter than n."""
    if max_points <= 0:
        return chart
    length = max((len(v) for v in chart.series.values()), default=0)
    if length <= max_points:
        return chart
    step = math.ceil(length / max(1, max_points // 2))
    times: list[datetime | None] = []
    series: dict[str, list[float | None]] = {name: [] for name in chart.series}
    for start in range(0, length, step):
        end = min(start + step, length)
        ends = (start, end - 1) if end - start > 1 else (start,)
        if chart.times:
            times.extend(chart.times[i] if i < len(chart.times) else None for i in ends)
        for name, values in chart.series.items():
            known = [(v, i) for i, v in enumerate(values[start:end]) if v is not None]
            if not known:
                series[name].extend([None] * len(ends))
                continue
            low, high = min(known), max(known, key=lambda k: (k[0], -k[1]))
            pair = [low[0], high[0]] if low[1] <= high[1] else [high[0], low[0]]
            if len(known) < end - start and len(ends) == 2:
                # A gap, such as a restart, inside the run: keep the peak and the break, so
                # the line is not drawn across it.
                pair = [high[0], None]
            series[name].extend(pair[:len(ends)])
    return Chart(
        title=chart.title,
        unit=chart.unit,
        kind=chart.kind,
        description=chart.description,
        series=series,
        times=times,
        time_source=chart.time_source,
        stats=chart.stats,
    )


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def render_html(
    input_path: Path,
    env_dir: Path | None,
    metrics_dir: Path | None,
    env: Env,
    window: Window,
    charts: list[Chart],
    annotations: list[dict[str, str]],
) -> str:
    cards = "\n".join(render_chart(chart, idx) for idx, chart in enumerate(charts))
    approx = any(chart.time_source == TIME_EVEN for chart in charts)
    chart_note = (
        '<p class="caveat">Charts marked <em>approximate time</em> come from tools that do not '
        "timestamp their output (vmstat, mpstat, iostat); their points are spread evenly across "
        "the collection window.</p>"
        if approx
        else ""
    )
    charts_html = (f'<section class="grid">{cards}</section>{chart_note}') if cards else ""

    def ann(anchor: str) -> str:
        return render_annotations(annotations, anchor)

    if env and window and window.timeline and in_container(env):
        window.timeline.host_wide = True
    if env:
        sections = [
            section("1", "Executive Summary",
                    "What this server is, and what stands out. The overview is measured; any "
                    "interpretation is marked.",
                    ann("summary")
                    + "<h3>Overview</h3>" + render_overview(env, window)
                    + "<h3>Workload profile</h3>" + render_workload_profile(env, window)),
            section("2", "Server Identity and Environment",
                    "Version, host, uptime and what the server logged. Every other number in "
                    "this report is read in the light of these.",
                    render_identity(env) + render_cron(env) + render_error_log(env, window)
                    + ann("identity")),
            section("3", "InnoDB Configuration and Health",
                    "InnoDB is MariaDB's default storage engine. It decides how data is cached, "
                    "written and protected against crashes.",
                    render_innodb(env, window) + ann("innodb")),
            section("4", "Connections and Threading",
                    "Every client connection costs memory and a thread.",
                    render_connections(env, window) + ann("connections")),
            section("5", "Query Performance Indicators",
                    "How the server is being asked to work, and whether it is coping.",
                    render_query_indicators(env, charts_html, window, charts)
                    + ann("performance")),
            section("6", "Schema Analysis",
                    "The physical shape of the data: what exists, how big it is, and where "
                    "indexes are missing.",
                    render_schema(env) + ann("schema")),
            section("7", "Security",
                    "Who can connect, from where, and with what privileges.",
                    render_security(env) + ann("security")),
            section("8", "MariaDB Features",
                    "MariaDB includes capabilities that applications often reimplement in code "
                    "or miss entirely. This is an inventory of which are in use.",
                    render_features(env) + ann("features")),
            section("9", "Replication",
                    "Whether copies of this database exist, for availability or recovery.",
                    render_replication(env) + ann("replication")),
            section("", "Appendix A: Raw Configuration",
                    "Reference values, for verifying an observation or spotting something the "
                    "automated checks do not cover.",
                    render_raw_config(env)),
            section("", "Appendix B: Methodology",
                    "", render_methodology(env, window)),
            section("", "Appendix C: Statements in Full", "", render_full_statements(env, window)),
            section("", "Appendix D: Table Definitions", "", render_definitions(env, window)),
        ]
        body = "".join(sections)
        title_line = f"{env.var('version', 'MariaDB')} · {env.var('hostname', '')}"
    else:
        body = section("", "Sampled Metrics",
                       "No environment collection was supplied, so only sampled metrics are shown.",
                       window_quality_note(window, env) + collector_errors_note(window)
                       + window_activity_note(window, env, charts) + render_timeline(window, env)
                       + charts_html)
        title_line = ""

    summary = render_summary(window, charts, env)
    appendix = render_credits(datetime.now())
    note = ""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MariaDB Metrics Report</title>
<style>
/* Light is the default: reports get printed, exported to PDF and forwarded.
   Dark is available through the toggle and through the OS preference. */
:root {{
  color-scheme: light;
  --bg: #f6f7f9;
  --panel: #ffffff;
  --panel2: #fbfcfd;
  --text: #1a2028;
  --muted: #5a6875;
  --grid: #d9dee5;
  --accent: #b45309;
  --border: #e0e5ea;
  --header-bg: rgba(255, 255, 255, .95);
  --code-bg: rgba(0, 0, 0, .05);
  --row-hover: rgba(0, 0, 0, .025);
  --warn-tint: rgba(180, 83, 9, .06);
  --ai-tint: rgba(2, 132, 199, .07);
  --ai-line: #0284c7;
  --ai-chip-bg: #0284c7;
  --ai-chip-fg: #ffffff;
  --human-tint: rgba(21, 128, 61, .07);
  --human-line: #15803d;
  --human-chip-bg: #15803d;
  --human-chip-fg: #ffffff;
  --sev-critical-bg: #fee2e2; --sev-critical-fg: #991b1b;
  --sev-high-bg: #ffedd5;     --sev-high-fg: #9a3412;
  --sev-medium-bg: #fef3c7;   --sev-medium-fg: #92400e;
  --sev-low-bg: #dbeafe;      --sev-low-fg: #1e40af;
  --series-1: #0369a1; --series-2: #15803d; --series-3: #b45309; --series-4: #be185d;
  --series-5: #6d28d9; --series-6: #be123c; --series-7: #047857; --series-8: #c2410c;
  --logo-light: inline-block;
  --logo-dark: none;
}}

@media (prefers-color-scheme: dark) {{
  :root:not([data-theme="light"]) {{
    color-scheme: dark;
    --bg: #0b0f14;
    --panel: #111827;
    --panel2: #0f172a;
    --text: #d8dee9;
    --muted: #8b98a8;
    --grid: #263241;
    --accent: #f59e0b;
    --border: #223044;
    --header-bg: rgba(11, 15, 20, .94);
    --code-bg: rgba(255, 255, 255, .05);
    --row-hover: rgba(255, 255, 255, .02);
    --warn-tint: rgba(245, 158, 11, .06);
    --ai-tint: rgba(125, 211, 252, .07);
    --ai-line: #7dd3fc;
    --ai-chip-bg: #7dd3fc;
    --ai-chip-fg: #06243a;
    --human-tint: rgba(134, 239, 172, .07);
    --human-line: #86efac;
    --human-chip-bg: #86efac;
    --human-chip-fg: #06301a;
    --sev-critical-bg: #7f1d1d; --sev-critical-fg: #fecaca;
    --sev-high-bg: #7c2d12;     --sev-high-fg: #fed7aa;
    --sev-medium-bg: #78350f;   --sev-medium-fg: #fde68a;
    --sev-low-bg: #1e3a5f;      --sev-low-fg: #bfdbfe;
    --series-1: #7dd3fc; --series-2: #86efac; --series-3: #fbbf24; --series-4: #f472b6;
    --series-5: #c4b5fd; --series-6: #fb7185; --series-7: #34d399; --series-8: #f97316;
    --logo-light: none;
    --logo-dark: inline-block;
  }}
}}

:root[data-theme="dark"] {{
  color-scheme: dark;
  --bg: #0b0f14;
  --panel: #111827;
  --panel2: #0f172a;
  --text: #d8dee9;
  --muted: #8b98a8;
  --grid: #263241;
  --accent: #f59e0b;
  --border: #223044;
  --header-bg: rgba(11, 15, 20, .94);
  --code-bg: rgba(255, 255, 255, .05);
  --row-hover: rgba(255, 255, 255, .02);
  --warn-tint: rgba(245, 158, 11, .06);
  --ai-tint: rgba(125, 211, 252, .07);
  --ai-line: #7dd3fc;
  --ai-chip-bg: #7dd3fc;
  --ai-chip-fg: #06243a;
  --human-tint: rgba(134, 239, 172, .07);
  --human-line: #86efac;
  --human-chip-bg: #86efac;
  --human-chip-fg: #06301a;
  --sev-critical-bg: #7f1d1d; --sev-critical-fg: #fecaca;
  --sev-high-bg: #7c2d12;     --sev-high-fg: #fed7aa;
  --sev-medium-bg: #78350f;   --sev-medium-fg: #fde68a;
  --sev-low-bg: #1e3a5f;      --sev-low-fg: #bfdbfe;
  --series-1: #7dd3fc; --series-2: #86efac; --series-3: #fbbf24; --series-4: #f472b6;
  --series-5: #c4b5fd; --series-6: #fb7185; --series-7: #34d399; --series-8: #f97316;
  --logo-light: none;
  --logo-dark: inline-block;
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font: 13px/1.45 Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
}}
header {{
  position: sticky;
  top: 0;
  z-index: 5;
  background: var(--header-bg);
  border-bottom: 1px solid var(--border);
  padding: 18px 24px;
}}
h1 {{ margin: 0; font-size: 22px; font-weight: 650; letter-spacing: 0; }}
.sub {{ margin-top: 4px; color: var(--muted); font-size: 12px; }}
.window {{ margin-top: 6px; color: var(--accent); font-size: 13px; }}
.logo {{
  height: 40px;
  width: auto;
  max-width: 220px;
  display: block;
  margin-bottom: 12px;
  color: var(--text);
  font-size: 15px;
  font-weight: 600;
}}
main {{ padding: 20px 24px 36px; }}
.note {{ color: var(--muted); font-size: 12px; margin-bottom: 14px; }}
.appendix {{
  margin-top: 28px;
  padding-top: 18px;
  border-top: 1px solid var(--border);
  color: var(--muted);
  font-size: 12px;
}}
.appendix h2 {{
  margin: 0 0 10px;
  font-size: 14px;
  font-weight: 600;
  color: var(--text);
}}
.appendix p {{ margin: 3px 0; }}
.appendix pre {{
  background: var(--panel2);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 10px 12px;
  overflow-x: auto;
  color: var(--text);
  font-size: 12px;
  margin: 8px 0 0;
}}
.summary {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 12px;
  margin-bottom: 18px;
}}
.stat, .card {{
  background: linear-gradient(180deg, var(--panel), var(--panel2));
  border: 1px solid var(--border);
  border-radius: 8px;
}}
.stat {{ padding: 14px 16px; }}
.stat .label {{ color: var(--muted); font-size: 12px; }}
.stat .value {{ font-size: 24px; margin-top: 6px; color: var(--text); }}
.grid {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(520px, 1fr));
  gap: 16px;
}}
.card {{ padding: 14px; min-width: 0; }}
.card h2 {{ margin: 0 0 10px; font-size: 15px; font-weight: 600; }}
.approx {{ color: var(--muted); font-size: 11px; font-weight: 400; }}
.legend {{
  display: flex;
  flex-wrap: wrap;
  gap: 8px 14px;
  color: var(--muted);
  font-size: 12px;
  margin-top: 8px;
}}
.swatch {{ display: inline-block; width: 9px; height: 9px; border-radius: 2px; margin-right: 5px; }}
.key {{ margin-top: 8px; color: var(--muted); font-size: 12px; }}
.report-section {{
  background: linear-gradient(180deg, var(--panel), var(--panel2));
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 18px 20px;
  margin-bottom: 16px;
}}
.report-section h2 {{ margin: 0 0 6px; font-size: 17px; font-weight: 650; }}
.report-section h3 {{ margin: 20px 0 8px; font-size: 14px; font-weight: 600; color: var(--text); }}
.report-section h3:first-of-type {{ margin-top: 14px; }}
.lead {{ color: var(--muted); font-size: 12.5px; margin: 0 0 10px; max-width: 78ch; }}
.caveat {{
  color: var(--muted);
  font-size: 12px;
  border-left: 2px solid var(--accent);
  padding: 6px 0 6px 10px;
  margin: 10px 0;
  max-width: 82ch;
}}
.unavailable {{
  color: var(--muted);
  font-size: 12.5px;
  background: var(--warn-tint);
  border: 1px dashed var(--border);
  border-radius: 6px;
  padding: 10px 12px;
  max-width: 82ch;
}}
.none {{ color: var(--muted); font-size: 12.5px; font-style: italic; }}
.tablewrap {{ overflow-x: auto; margin: 8px 0 4px; }}
table {{ border-collapse: collapse; width: 100%; font-size: 12.5px; }}
th, td {{
  text-align: left;
  padding: 7px 10px;
  border-bottom: 1px solid var(--border);
  vertical-align: top;
}}
th {{ color: var(--muted); font-weight: 600; white-space: nowrap; }}
td:first-child, .ts {{ white-space: nowrap; }}
.dense th, .dense td {{ padding: 4px 6px; font-size: 12px; }}
.dense th {{ white-space: normal; vertical-align: bottom; }}
.dense td {{ white-space: nowrap; }}
.dense th:last-child, .dense td:last-child {{ white-space: normal; min-width: 22ch; }}
tbody tr:hover {{ background: var(--row-hover); }}
code {{
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11.5px;
  background: var(--code-bg);
  padding: 1px 5px;
  border-radius: 3px;
}}
pre {{
  background: var(--panel2);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 10px 12px;
  overflow-x: auto;
  font-size: 11.5px;
}}
pre.wrap {{ white-space: pre-wrap; }}
.sev {{
  display: inline-block;
  padding: 1px 7px;
  border-radius: 3px;
  font-size: 11px;
  font-weight: 700;
  letter-spacing: .02em;
}}
.sev-critical {{ background: var(--sev-critical-bg); color: var(--sev-critical-fg); }}
.sev-high {{ background: var(--sev-high-bg); color: var(--sev-high-fg); }}
.sev-medium {{ background: var(--sev-medium-bg); color: var(--sev-medium-fg); }}
.sev-low {{ background: var(--sev-low-bg); color: var(--sev-low-fg); }}

/* Provenance. Mechanical output is the unmarked default; additions are marked. */
.prov {{
  border-radius: 6px;
  padding: 12px 14px;
  margin: 14px 0;
  max-width: 88ch;
  font-size: 12.5px;
}}
.prov p {{ margin: 6px 0; }}
.prov p.item {{ margin: 3px 0 3px 1.6em; text-indent: -1.2em; }}
.prov h4 {{ margin: 2px 0 8px; font-size: 13px; font-weight: 650; color: var(--text); }}
.prov-ai {{
  background: var(--ai-tint);
  border-left: 4px solid var(--ai-line);
}}
.prov-human {{
  background: var(--human-tint);
  border-left: 4px solid var(--human-line);
}}
.prov-meta {{ margin-bottom: 6px; }}
.prov-attr {{ color: var(--muted); font-size: 11px; margin-left: 8px; }}
.prov-chip {{
  display: inline-block;
  padding: 1px 7px;
  border-radius: 3px;
  font-size: 10px;
  font-weight: 700;
  letter-spacing: .05em;
}}
span.prov-ai {{ background: var(--ai-chip-bg); color: var(--ai-chip-fg); border: 0; }}
span.prov-human {{ background: var(--human-chip-bg); color: var(--human-chip-fg); border: 0; }}
svg {{ width: 100%; height: 260px; display: block; }}
.axis {{ stroke: var(--grid); stroke-width: 1; }}
.vgrid {{ stroke: var(--grid); stroke-width: 1; stroke-dasharray: 2 4; }}
.tick {{ fill: var(--muted); font-size: 10px; }}
.xtick {{ fill: var(--muted); font-size: 10px; text-anchor: middle; }}
.line {{ fill: none; stroke-width: 1.8; vector-effect: non-scaling-stroke; }}
.empty {{ padding: 28px; color: var(--muted); }}
@media (max-width: 720px) {{
  main, header {{ padding-left: 12px; padding-right: 12px; }}
  .grid {{ grid-template-columns: 1fr; }}
  svg {{ height: 220px; }}
}}

/* Theme toggle */
.theme-toggle {{
  position: absolute;
  top: 18px;
  right: 24px;
  background: var(--panel);
  color: var(--muted);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 6px 11px;
  font: inherit;
  font-size: 12px;
  cursor: pointer;
}}
.theme-toggle:hover {{ color: var(--text); }}
.logo-light {{ display: var(--logo-light); }}
.logo-dark {{ display: var(--logo-dark); }}

/* Print: always light, no sticky header, keep blocks whole. */
@media print {{
  :root, :root[data-theme="dark"] {{
    color-scheme: light;
    --bg: #ffffff;
    --panel: #ffffff;
    --panel2: #ffffff;
    --text: #000000;
    --muted: #444444;
    --grid: #cccccc;
    --border: #bbbbbb;
    --code-bg: #f2f2f2;
    --row-hover: transparent;
    --logo-light: inline-block;
    --logo-dark: none;
    --series-1: #0369a1; --series-2: #15803d; --series-3: #b45309; --series-4: #be185d;
    --series-5: #6d28d9; --series-6: #be123c; --series-7: #047857; --series-8: #c2410c;
  }}
  body {{ background: #fff; }}
  header {{ position: static; border-bottom: 1px solid #bbb; }}
  .theme-toggle {{ display: none; }}
  .stat, .card, .report-section {{ background: none; border: 1px solid #ddd; }}
  /* Long blocks flow across pages; only small ones are kept whole. Keeping a whole section
     or note together pushed it to the next page and left the last one half empty. */
  .stat, .chart, figure, svg, tr, .prov p, .prov h4, pre {{
    break-inside: avoid; page-break-inside: avoid; }}
  h2, h3, h4, .prov-meta {{ break-after: avoid; page-break-after: avoid; }}
  .report-section {{ padding: 14px 16px; }}
  thead {{ display: table-header-group; }}
  /* Wide tables are not cut at the page edge: they shrink and wrap instead. */
  .tablewrap {{ overflow: visible; }}
  table {{ font-size: 10.5px; }}
  .dense th, .dense td {{ font-size: 9.5px; padding: 3px 4px; white-space: normal; }}
  .dense td:first-child {{ white-space: nowrap; }}
  pre {{ white-space: pre-wrap; font-size: 10px; }}
  /* On paper the page is the measure: the screen's reading width leaves a third of it empty. */
  .prov, .lead, .caveat, .unavailable, p {{ max-width: none; }}
  a {{ color: inherit; text-decoration: none; }}
}}
@page {{ size: A4; margin: 12mm 11mm; }}
</style>
</head>
<body>
<header>
  <button class="theme-toggle" type="button" onclick="toggleTheme()" id="theme-toggle">Dark mode</button>
  <img class="logo logo-light" src="{LOGO_URL_LIGHT}" alt="{LOGO_ALT}">
  <img class="logo logo-dark" src="{LOGO_URL_DARK}" alt="{LOGO_ALT}">
  <h1>{html.escape(REPORT_TITLE)}</h1>
  <div class="window">{html.escape(title_line)}</div>
  <div class="sub">Metrics window: {html.escape(format_window_data(window))}</div>
  <div class="key">
    Everything here is mechanically generated from collected data unless labelled
    <span class="prov-chip prov-ai">AI ANALYSIS</span> or
    <span class="prov-chip prov-human">DBA NOTE</span>.
  </div>
</header>
<main>
{summary}
{note}
{body}
{appendix}
</main>
<script>
// Theme choice is remembered; the OS preference decides when nothing is stored.
function applyTheme(t) {{
  if (t) {{ document.documentElement.setAttribute('data-theme', t); }}
  else {{ document.documentElement.removeAttribute('data-theme'); }}
  var dark = t === 'dark' || (!t && matchMedia('(prefers-color-scheme: dark)').matches);
  var b = document.getElementById('theme-toggle');
  if (b) {{ b.textContent = dark ? 'Light mode' : 'Dark mode'; }}
}}
function toggleTheme() {{
  var cur = document.documentElement.getAttribute('data-theme');
  if (!cur) {{ cur = matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'; }}
  var next = cur === 'dark' ? 'light' : 'dark';
  try {{ localStorage.setItem('vibe-dba-theme', next); }} catch (e) {{}}
  applyTheme(next);
}}
try {{ applyTheme(localStorage.getItem('vibe-dba-theme')); }} catch (e) {{ applyTheme(null); }}
</script>
</body>
</html>
"""


def render_summary(window: Window, charts: list[Chart], env: Env) -> str:
    counts = {r.get("object"): r.get("count", "?") for r in env.table("object_counts")}
    dataset = env.table("dataset")
    size = dataset[0].get("TOTAL_SIZE", "?") if dataset else "?"
    usage = disk_usage(env) if env else None
    if usage:
        size = human_bytes(usage.total_bytes)
    findings = security_findings(env) if env else []
    worst = findings[0][0] if findings else "none"
    stats = [
        ("MariaDB", env.var("version", "unknown").split("-")[0] or "unknown"),
        ("Databases", counts.get("schemas", "?")),
        ("Tables", counts.get("base_tables", "?")),
        ("Data size", size),
        ("Metrics window", format_duration(window.duration_s) if window.duration_s else "none"),
        ("Security findings", f"{len(findings)} ({worst})" if findings
         else "unknown" if env and unchecked_security(env) else "none"),
    ]
    cards = "".join(
        f'<div class="stat"><div class="label">{html.escape(label)}</div>'
        f'<div class="value">{html.escape(str(value))}</div></div>'
        for label, value in stats
    )
    return f'<section class="summary">{cards}</section>'


# ---------------------------------------------------------------------------
# Environment (static) data
# ---------------------------------------------------------------------------


@dataclass
class Env:
    """Parsed output of vibeDba.collectEnvironment."""

    root: Path | None = None
    variables: dict[str, str] = field(default_factory=dict)
    status: dict[str, str] = field(default_factory=dict)
    hardware: dict[str, str] = field(default_factory=dict)
    tables: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    files: dict[str, str] = field(default_factory=dict)
    # Analysis queries that returned an error instead of a result, by file name.
    errors: dict[str, str] = field(default_factory=dict)
    # The statement or description each query-result file starts with.
    queries: dict[str, str] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.variables or self.tables)

    def var(self, name: str, default: str = "") -> str:
        return self.variables.get(name, default)

    def num(self, name: str, source: str = "status") -> float:
        raw = (self.status if source == "status" else self.variables).get(name, "")
        try:
            return float(raw)
        except (TypeError, ValueError):
            return 0.0

    def table(self, name: str) -> list[dict[str, str]]:
        return self.tables.get(name, [])

    def checked(self, name: str) -> bool:
        """Whether a query ran and returned a result, even an empty one. False
        for a collection made before the query existed, or when it failed."""
        return name in self.tables and name not in self.errors

    def text(self, name: str) -> str:
        return self.files.get(name, "").strip()


def cell_number(row: dict[str, str], key: str) -> float:
    """A number from a query result, where the server may have said NULL."""
    try:
        return float(row.get(key) or 0)
    except ValueError:
        return 0.0


# Files that hold a bare key/value listing rather than a query result.
ENV_KV_FILES = {
    "mariadb_variables": "variables",
    "mariadb_global_status": "status",
    "hardware": "hardware",
}

# Files whose content is a query's result under a title of their own.
NATIVE_QUERY_FILES = ("native-duplicate-indexes", "native-show-grants")

# The answers of SHOW statements, which need privileges of their own.
SHOW_FILES = ("mariadb_replica_status", "mariadb_master_status", "mariadb_innodb_status")

# What the report cannot say when a query failed, by the file it writes. A failed
# query and an empty result look alike further down, and "nothing found" would be
# a false all-clear.
QUERY_SUBJECTS = {
    "top10_large_tables": "The largest tables",
    "data_usage_by_schema": "Size by database",
    "data_usage_by_storage_engine": "Storage engines",
    "tables_without_primarykey": "Tables without a primary key",
    "tables_without_secondary_index": "Tables with no secondary index",
    "mariadb_autoincrement_fill": "Auto-increment headroom",
    "native-duplicate-indexes": "Redundant indexes",
    "innodb_tablespaces": "Data size on disk",
    "dataset": "Total size by information_schema",
    "object_counts": "Number of databases, tables and rows",
    "schemas_all": "Databases and their character sets",
    "mariadb_features_in_use": "MariaDB features in use",
    "mariadb_events": "Scheduled events",
    "mariadb_trigger_files": "Triggers",
    "pfs_statements_by_time": "Statements by total time",
    "pfs_statements_by_rows_examined": "Statements examining the most rows",
    "pfs_tmp_to_disk": "Statements creating temporary tables on disk",
    "pfs_index_reads": "Rows read per index",
    "mariadb_innodb_status": "The InnoDB status, with the latest deadlock",
    "mariadb_replica_status": "Whether this server is a replica",
    "mariadb_master_status": "The binary log position",
    "slow_log_summary": "The slow query log",
    "error_log_summary": "The error log",
    "error_log_minutes": "The error log, minute by minute",
    "non_local_root_accounts": "Security: root from other hosts",
    "anonymous_accounts": "Security: anonymous accounts",
    "security_accounts": "Security: the list of accounts",
    "security_admin_grants": "Security: administrative privileges",
    "security_shared_passwords": "Security: shared passwords",
    "security_empty_passwords": "Security: accounts with no password",
    "native-show-grants": "Security: what each account may do",
}

# Files worth keeping as raw text.
ENV_TEXT_FILES = (
    "mariadb_vector_indexes",
    "mariadb_version",
    "datadir",
    "uname",
    "lscpu",
    "free",
    "hostnamectl",
    "mariadb_replica_status",
    "mariadb_master_status",
    "native-system-summary",
    "native-mariadb-summary",
    "native-duplicate-indexes",
    "crontabs",
    "collection_start",
    "mariadb_collect_start",
    "error_log_tail",
    "error_log_meta",
    "mariadb_schema",
    "mariadb_innodb_status",
)


def load_env(root: Path | None) -> Env:
    """Read an environment collection directory.

    Analysis-query files start with a `-----<SQL>=====` marker line, then a
    tab-separated result set. Everything else is kept as raw text.
    """
    env = Env(root=root)
    if root is None or not root.is_dir():
        return env

    for path in sorted(root.iterdir()):
        if not path.is_file():
            continue
        name = path.name
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        if name in ENV_KV_FILES:
            target = {"variables": env.variables, "status": env.status,
                      "hardware": env.hardware}[ENV_KV_FILES[name]]
            for line in raw.splitlines():
                parts = line.split("\t")
                if len(parts) >= 2:
                    target[parts[0]] = parts[1]
            continue

        if raw.startswith("-----"):
            rows = parse_result_table(raw)
            if rows is not None:
                env.tables[name] = rows
                env.queries[name] = raw[5:raw.find("=====")]
                body = raw[raw.find("=====") + 5:].lstrip("\n")
                if body.startswith("ERROR"):
                    env.errors[name] = body.splitlines()[0]
                continue

        if name in ENV_TEXT_FILES or len(raw) < 20000:
            env.files[name] = raw
        if name in NATIVE_QUERY_FILES or name in SHOW_FILES:
            found = [line for line in raw.splitlines() if line.strip() and not line.startswith("-----")]
            if found and found[0].startswith("ERROR"):
                env.errors[name] = found[0]

    return env


def parse_result_table(raw: str) -> list[dict[str, str]] | None:
    """Parse the `-----SQL=====` + tab-separated result written by the collector."""
    marker = raw.find("=====")
    if marker < 0:
        return None
    body = raw[marker + 5 :].lstrip("\n")
    lines = [line for line in body.splitlines() if line.strip()]
    if not lines:
        return []
    if lines[0].startswith("ERROR"):
        return []
    header = lines[0].split("\t")
    rows = []
    for line in lines[1:]:
        if line.startswith("ERROR"):
            continue
        values = line.split("\t")
        if len(values) < len(header):
            values += [""] * (len(header) - len(values))
        rows.append(dict(zip(header, values)))
    return rows


def find_env_dir(path: Path) -> Path | None:
    """Locate an environment collection directory at or below `path`."""
    if (path / "mariadb_variables").exists():
        return path
    for candidate in sorted(path.rglob("mariadb_variables")):
        return candidate.parent
    return None


def find_metrics_dir(path: Path) -> Path | None:
    for name in ("global_status.out.gz", "global_status.out"):
        if (path / name).exists():
            return path
        for candidate in sorted(path.rglob(name)):
            return candidate.parent
    return None


# ---------------------------------------------------------------------------
# Formatting helpers for the static sections
# ---------------------------------------------------------------------------


def human_bytes(value: float) -> str:
    step = 1024.0
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < step or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= step
    return f"{value:.1f} TB"


def human_count(value: float) -> str:
    return f"{int(value):,}"


def human_uptime(seconds: float) -> str:
    seconds = int(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts = []
    if days:
        parts.append(f"{days} day{'s' if days != 1 else ''}")
    if hours:
        parts.append(f"{hours} hour{'s' if hours != 1 else ''}")
    parts.append(f"{minutes} minute{'s' if minutes != 1 else ''}")
    return ", ".join(parts)


def pct(part: float, whole: float, digits: int = 1) -> str:
    if not whole:
        return "n/a"
    value = part / whole * 100
    if 0 < value < 0.01:
        return "~0%"
    return f"{value:.{digits}f}%"


_DATE_TIME = re.compile(r"(?:\d{4}-)?\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?")


def keep_times_whole(cell: str) -> str:
    """Keep each date and time on one line: a narrow column, in print above all, would
    otherwise break "12-18" after its hyphen. Only text between tags is touched."""
    return re.sub(r"(^|>)([^<]+)", lambda m: m.group(1) + _DATE_TIME.sub(
        lambda t: f'<span class="ts">{t.group(0)}</span>', m.group(2)), cell)


def table_html(headers: list[str], rows: list[list[str]], empty: str = "") -> str:
    if not rows:
        return f'<p class="none">{html.escape(empty or "Nothing found.")}</p>'
    head = "".join(f"<th>{html.escape(h)}</th>" for h in headers)
    body = []
    for row in rows:
        cells = "".join(f"<td>{keep_times_whole(c)}</td>" for c in row)
        body.append(f"<tr>{cells}</tr>")
    return (
        '<div class="tablewrap"><table><thead><tr>'
        + head
        + "</tr></thead><tbody>"
        + "".join(body)
        + "</tbody></table></div>"
    )


def code(text: str) -> str:
    return f"<code>{html.escape(text)}</code>"


def section(number: str, title: str, lead: str, body: str) -> str:
    heading = f"{number}. {title}" if number else title
    lead_html = f'<p class="lead">{html.escape(lead)}</p>' if lead else ""
    return f"""
<section class="report-section" id="section-{html.escape(number or title).lower().replace(' ', '-')}">
  <h2>{html.escape(heading)}</h2>
  {lead_html}
  {body}
</section>
"""


# MariaDB capabilities the feature section reports on. The collector returns
# only what is in use; anything here that is absent is reported as available,
# if the server is new enough: the first version in the tag decides.
# Version tags follow the repository convention.
ADOPTABLE_FEATURES: list[tuple[str, str, str]] = [
    ("System-versioned tables", "10.3+", "row history without triggers or audit tables"),
    ("Sequences", "10.3+", "number generators several tables can share; like AUTO_INCREMENT, they can leave gaps"),
    ("VECTOR columns", "11.7+", "native vector storage for embeddings and semantic search"),
    ("Vector indexes", "11.7+", "approximate nearest-neighbour search"),
    ("INET4/INET6/UUID columns", "10.5+ (INET6), 10.7+ (UUID), 10.10+ (INET4)",
     "native types instead of VARCHAR"),
    ("JSON columns", "10.2+", "validated JSON with a json_valid() constraint"),
    ("CHECK constraints", "10.2+", "value rules enforced by the server"),
    ("Generated columns", "5.2+", "computed values stored or derived on read"),
    ("Invisible columns", "10.3+", "columns hidden from SELECT *"),
    ("Full-text indexes", "5.1+", "text search without an external engine"),
    ("Spatial indexes", "5.3+", "geometry search"),
    ("Partitioned tables", "5.1+", "large tables split for pruning and retention"),
    ("Page compression", "10.1+", "on-disk compression for InnoDB"),
    ("Compressed columns", "10.3+", "per-column compression for large text and blob values"),
    ("Triggers", "5.0+", "automatic action on insert, update or delete"),
    ("Views", "5.0+", "stored queries presented as tables"),
    ("Stored routines", "5.0+", "procedures and functions in the server"),
    ("Events", "5.1+", "scheduled jobs in the server"),
]

# Configuration values reported verbatim in Appendix A.
RAW_CONFIG_KEYS = [
    "version", "innodb_buffer_pool_size", "innodb_buffer_pool_size_max",
    "innodb_buffer_pool_instances", "innodb_log_file_size", "innodb_log_buffer_size", "innodb_flush_log_at_trx_commit",
    "innodb_flush_method", "innodb_doublewrite", "innodb_file_per_table",
    "innodb_io_capacity", "innodb_io_capacity_max", "innodb_flush_neighbors",
    "innodb_adaptive_hash_index", "sync_binlog", "binlog_format", "log_bin",
    "max_connections", "thread_cache_size", "table_open_cache", "open_files_limit",
    "max_statement_time", "innodb_lock_wait_timeout", "lock_wait_timeout", "wait_timeout",
    "interactive_timeout", "idle_transaction_timeout", "idle_write_transaction_timeout",
    "innodb_print_all_deadlocks", "tmp_table_size", "max_heap_table_size", "sort_buffer_size", "join_buffer_size",
    "read_buffer_size", "read_rnd_buffer_size", "skip_name_resolve", "local_infile",
    "bind_address", "skip_networking",
    "require_secure_transport", "performance_schema", "slow_query_log",
    "long_query_time", "log_queries_not_using_indexes", "character_set_server",
    "collation_server", "sql_mode",
    # Vector search (11.7+). Defaults matter: an index that does not name a
    # distance inherits mhnsw_default_distance, which is rarely what is wanted.
    "mhnsw_default_distance", "mhnsw_max_cache_size", "mhnsw_default_m",
    "mhnsw_ef_search",
]

BYTE_VARS = {
    "mhnsw_max_cache_size",
    "innodb_buffer_pool_size", "innodb_buffer_pool_size_max", "innodb_log_file_size", "innodb_log_buffer_size",
    "tmp_table_size", "max_heap_table_size", "sort_buffer_size", "join_buffer_size",
    "read_buffer_size", "read_rnd_buffer_size",
}


def total_ram_bytes(env: Env) -> float:
    """Physical memory, from the collector's normalised hardware facts."""
    raw = env.hardware.get("memory_bytes", "")
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    for key in ("native-system-summary", "free", "lscpu"):
        text = env.text(key)
        if not text:
            continue
        match = re.search(r"(?im)^\s*(?:MemTotal|Total memory|RAM)\s*[:|]?\s*([\d.]+)\s*(\w+)", text)
        if match:
            value, unit = float(match.group(1)), match.group(2).lower()
            factor = {"b": 1, "kb": 1024, "k": 1024, "mb": 1024**2, "m": 1024**2,
                      "gb": 1024**3, "g": 1024**3, "tb": 1024**4}.get(unit, 1)
            return value * factor
    return 0.0


SYSTEM_SCHEMAS = ("mysql", "information_schema", "performance_schema", "sys")


def decode_filename(name: str) -> str:
    """Undo the server's file-name encoding of identifiers (@0020 for a space)."""
    return re.sub(r"@([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), name)


@dataclass
class DiskUsage:
    """InnoDB tablespace files, attributed to the tables they belong to."""

    # (schema, table) -> {"bytes", "fts", "vector", "partitions"}
    tables: dict[tuple[str, str], dict[str, float]] = field(default_factory=dict)
    schemas: dict[str, float] = field(default_factory=dict)
    user_bytes: float = 0.0
    other_engines_bytes: float = 0.0

    @property
    def total_bytes(self) -> float:
        return self.user_bytes + self.other_engines_bytes


def disk_usage(env: Env) -> DiskUsage | None:
    """Data size from the tablespace files, or None if the collection has no sizes.

    information_schema.tables leaves out full-text indexes' auxiliary tables and
    vector indexes' hidden tables, and shows next to nothing for a table whose
    large columns live off-page. The tablespaces are what is on disk and what
    competes for the buffer pool."""
    if not env.checked("innodb_tablespaces"):
        return None
    usage = DiskUsage()
    for r in env.table("innodb_tablespaces"):
        name = r.get("tablespace", "")
        try:
            size = float(r.get("allocated_size") or r.get("file_size") or 0)
        except ValueError:
            continue
        owner = r.get("fts_owner", "")
        is_fts = bool(owner) and owner != "NULL"
        source = owner if is_fts else name
        if "/" not in source:
            continue  # system, undo and temporary tablespaces
        schema, _, rest = source.partition("/")
        schema = decode_filename(schema)
        if schema in SYSTEM_SCHEMAS:
            continue
        table = decode_filename(re.split(r"#(?:P|p|SP|sp|i)#", rest)[0])
        entry = usage.tables.setdefault(
            (schema, table), {"bytes": 0.0, "fts": 0.0, "vector": 0.0, "partitions": 0.0})
        entry["bytes"] += size
        if is_fts:
            entry["fts"] += size
        elif "#i#" in rest:
            entry["vector"] += size
        elif re.search(r"#[Pp]#", rest):
            entry["partitions"] += 1
        usage.schemas[schema] = usage.schemas.get(schema, 0.0) + size
        usage.user_bytes += size
    for r in env.table("data_usage_by_storage_engine"):
        if r.get("engine") not in ("InnoDB", "", "NULL"):
            try:
                usage.other_engines_bytes += cell_number(r, "total_gb") * 1024 ** 3
            except ValueError:
                pass
    return usage


def pool_versus_data(pool: float, data: float) -> str:
    if pool >= data:
        return f"larger than the {human_bytes(data)} of InnoDB data"
    return f"room for {pct(pool, data, 0)} of the {human_bytes(data)} of InnoDB data"


def datadir_size(env: Env) -> str:
    """`du -sh` of the data directory, when the collector ran on the server."""
    raw = env.text("data_usage_raw")
    if not raw or "ERROR" in raw:
        return ""
    return raw.split()[0]


def server_start(env: Env) -> datetime | None:
    """When the server last started: the collection time less its uptime."""
    uptime = env.num("Uptime")
    at = (parse_timestamp(env.text("mariadb_collect_start"))
          or parse_timestamp(env.text("collection_start")))
    if not uptime or at is None:
        return None
    return at - timedelta_seconds(uptime)


def start_near_window(env: Env, window: Window) -> float | None:
    """Seconds from the server's start to the start of the metrics window, when
    the server started shortly before it, or during it (negative). None otherwise.

    Then the counters "since the last restart" cover little more than the window,
    and say nothing about the server's usual state."""
    start = server_start(env)
    if start is None or window.start is None:
        return None
    lead = (window.start - start).total_seconds()
    if lead < max(3600.0, window.duration_s or 0.0):
        return lead
    return None


def start_text(env: Env, window: Window) -> str:
    """'15:19:58, 21s before the metrics window began', or ''."""
    lead = start_near_window(env, window)
    start = server_start(env)
    if lead is None or start is None:
        return ""
    when = (f"{format_duration(lead)} before the metrics window began" if lead > 0
            else f"{format_duration(-lead)} into the metrics window" if lead < 0
            else "as the metrics window began")
    return f"{start:%Y-%m-%d %H:%M:%S}, {when}"


def recent_start_caveat(env: Env, window: Window) -> str:
    text = start_text(env, window)
    if not text:
        return ""
    return (f" The server started at {html.escape(text)}, so these counters cover only "
            f"{html.escape(human_uptime(env.num('Uptime')))} and say little about its usual load.")


def none_found(env: Env, name: str, text: str) -> str:
    """The text for an empty table: `text`, unless the query behind it failed."""
    if name in env.errors:
        return f"Not known: the query failed on this server ({env.errors[name].rstrip('.')})."
    return text


def render_failed_queries(env: Env) -> str:
    """The queries the server refused, so that silence below is not read as good news."""
    rows = [[html.escape(QUERY_SUBJECTS[name]), html.escape(error)]
            for name, error in sorted(env.errors.items()) if name in QUERY_SUBJECTS]
    if not rows:
        return ""
    return (
        "<h3>Not collected</h3>"
        '<p class="caveat"><strong>The report has gaps:</strong> these queries failed on this '
        "server. Where a section below shows nothing for one of them, it was not looked at; it "
        "does not mean there is nothing to find.</p>"
        + table_html(["Subject", "Error"], rows))


def render_overview(env: Env, window: Window) -> str:
    uptime = env.num("Uptime")
    schemas = {r.get("object"): r.get("count", "0") for r in env.table("object_counts")}
    dataset = env.table("dataset")
    total_size = dataset[0].get("TOTAL_SIZE", "?") if dataset else "?"
    usage = disk_usage(env)
    if usage:
        size_text = (f"{human_bytes(usage.total_bytes)} on disk "
                     f"(information_schema reports {html.escape(total_size)})")
    elif datadir_size(env):
        size_text = (f"{html.escape(total_size)} by information_schema, which leaves out full-text "
                     f"and vector indexes; the data directory holds "
                     f"{html.escape(datadir_size(env))}, logs included")
    else:
        size_text = f"{html.escape(total_size)} total"
    bp = env.num("innodb_buffer_pool_size", "variables")
    ram = total_ram_bytes(env)
    reads = env.num("Innodb_buffer_pool_read_requests")
    disk = env.num("Innodb_buffer_pool_reads")
    hit = pct(reads - disk, reads) if reads else "n/a"
    findings = security_findings(env)
    counts: dict[str, int] = {}
    for sev, _ in findings:
        counts[sev] = counts.get(sev, 0) + 1
    sev_text = ", ".join(f"{n} {s}" for s, n in counts.items()) or "none"

    rows = [
        ["Version", html.escape(env.var("version", "unknown"))],
        ["Uptime", (html.escape(human_uptime(uptime)) if uptime else "unknown")
         + (f"; started at {html.escape(start_text(env, window))}"
            if start_text(env, window) else "")],
        ["Databases", f"{schemas.get('schemas','?')} user "
                      f"database{'' if str(schemas.get('schemas')) == '1' else 's'}, {size_text}"],
        ["Tables", f"{schemas.get('base_tables','?')} tables, ~{html.escape(human_count(float(schemas.get('estimated_rows', 0) or 0)))} rows"
         if schemas else "unknown"],
        ["Connections", f"peak {human_count(env.num('Max_used_connections'))} of {html.escape(env.var('max_connections','?'))} configured"],
        ["InnoDB buffer pool",
         f"{human_bytes(bp)}" + (f" ({pct(bp, ram)} of RAM)" if ram else "")
         + (f", {pool_versus_data(bp, usage.user_bytes)}" if usage and usage.user_bytes else "")
         + f"; {hit} read hit ratio"],
        ["Security findings", html.escape(sev_text) + unchecked_security(env)],
        ["Metrics window", html.escape(format_window_data(window))],
    ]
    return table_html(["Area", "Observation"], rows) + render_failed_queries(env)


def render_workload_profile(env: Env, window: Window) -> str:
    reads = env.num("Com_select")
    writes = env.num("Com_insert") + env.num("Com_update") + env.num("Com_delete") + env.num("Com_replace")
    total = reads + writes
    if not total:
        return '<p class="none">No statement counters available.</p>'
    rows = [
        ["Reads", f"{human_count(reads)} SELECT", pct(reads, total)],
        ["Writes",
         f"{human_count(env.num('Com_insert'))} INSERT + {human_count(env.num('Com_update'))} UPDATE + "
         f"{human_count(env.num('Com_delete'))} DELETE", pct(writes, total)],
    ]
    note = (
        '<p class="caveat">These are cumulative counters since the last restart, not a '
        "measurement of current behaviour. Use the sampled charts in section 5 for that."
        + (" There are more of them than statements received (" + human_count(env.num("Questions"))
           + "), because those that triggers, stored routines and events run are counted too."
           if 0 < env.num("Questions") * 1.05 < total else "")
        + recent_start_caveat(env, window) + "</p>"
    )
    return table_html(["Mix", "Statements", "Share"], rows) + note


_CONTAINER_ROOT = {"overlay", "aufs", "fuse-overlayfs"}


def in_container(env: Env) -> str:
    """Why the collector seems to have run in a container, or "" if it does not. A
    container's root file system is an overlay of image layers; a machine's is not."""
    for line in env.text("mounts").splitlines():
        fields = line.split()
        if len(fields) >= 3 and fields[1] == "/" and fields[2] in _CONTAINER_ROOT:
            return f"its root file system is {fields[2]}"
    return ""


def render_identity(env: Env) -> str:
    summary = env.text("native-mariadb-summary")
    def from_summary(key: str) -> str:
        match = re.search(rf"(?m)^{re.escape(key)}\t(.*)$", summary)
        return match.group(1).strip() if match else ""

    ram = total_ram_bytes(env)
    rows = [
        ["Version", html.escape(env.var("version", "unknown"))],
        ["Version comment", html.escape(env.var("version_comment", ""))],
        ["Hostname", html.escape(env.var("hostname", from_summary("hostname")))],
        ["Port / socket", html.escape(f"{env.var('port','?')} / {env.var('socket','?')}")],
        ["Data directory", code(env.var("datadir", env.text("datadir")))],
        ["Uptime", html.escape(human_uptime(env.num("Uptime")))],
        ["Server character set", html.escape(f"{env.var('character_set_server','?')} / {env.var('collation_server','?')}")],
    ]
    hw = env.hardware
    os_label = " ".join(x for x in (hw.get("os_name", ""), hw.get("os_version", "")) if x)
    if not os_label:
        uname = env.text("uname")
        if uname and "ERROR" not in uname:
            os_label = uname.splitlines()[0][:180]
    if os_label:
        rows.append(["Operating system", html.escape(os_label)])
    if hw.get("kernel"):
        rows.append(["Kernel", html.escape(hw["kernel"])])
    if hw.get("cpu_model") or hw.get("cpu_cores"):
        parts = []
        if hw.get("cpu_model"):
            parts.append(hw["cpu_model"])
        if hw.get("cpu_cores"):
            parts.append(f"{hw['cpu_cores']} cores")
        rows.append(["CPU", html.escape(" · ".join(parts))])
    if ram:
        rows.append(["RAM", html.escape(human_bytes(ram))])
    if hw.get("disk_root_bytes"):
        try:
            disk = human_bytes(float(hw["disk_root_bytes"]))
        except ValueError:
            disk = hw["disk_root_bytes"]
        if hw.get("disk_root_ssd") == "yes":
            disk += " (solid state)"
        rows.append(["Root filesystem", html.escape(disk)])
    space = datadir_space(env)
    if space:
        rows.append(["Space for the data", html.escape(space)])
    container = in_container(env)
    note = ""
    if container:
        rows.append(["Runs in", "a container"])
        note = ('<p class="caveat"><strong>The collector ran in a container</strong> ('
                + html.escape(container) + "). What it read from the operating system, CPU, "
                "memory, disks and network, is the whole host's: other containers on it, an "
                "application or a load generator among them, show in those figures too. CPU and "
                "RAM above are the host's, not a limit set for the container. MariaDB's own "
                "counters are the server's alone.</p>")
    return table_html(["Item", "Value"], rows) + note


def datadir_space(env: Env) -> str:
    """Free space on the filesystem that holds the data directory, from `df -hT`. A rebuild,
    a bigger redo log or a growing table needs it, and it is the first thing a DBA checks."""
    datadir = (env.var("datadir") or env.text("datadir")).strip() or "/var/lib/mysql/"
    best = None
    for line in env.text("df").splitlines()[1:]:
        fields = line.split()
        if len(fields) < 7 or not fields[-1].startswith("/"):
            continue
        mount = fields[-1]
        inside = datadir == mount or datadir.startswith(mount.rstrip("/") + "/")
        if inside and (best is None or len(mount) > len(best[-1])):
            best = fields
    if best is None:
        return ""
    source, kind, size, used, free, share, mount = best[:7]
    where = "the root filesystem" if mount == "/" else mount
    return (f"{free} free of {size} ({share} used) on {where} ({kind}), which holds "
            f"{datadir.rstrip('/') or '/'}")


@dataclass
class CronJob:
    source: str
    schedule: str
    user: str
    command: str
    # Allowed values of minute, hour, day of month, month and day of week, or
    # None for an @reboot job, which has no times.
    fields: list[set[int]] | None
    dom_any: bool = True
    dow_any: bool = True

    def runs_at(self, when: datetime) -> bool:
        if self.fields is None:
            return False
        minute, hour, dom, month, dow = self.fields
        if when.minute not in minute or when.hour not in hour or when.month not in month:
            return False
        day_ok, weekday_ok = when.day in dom, (when.isoweekday() % 7) in dow
        # cron: when both day fields are restricted, either may match.
        if not self.dom_any and not self.dow_any:
            return day_ok or weekday_ok
        return day_ok and weekday_ok


CRON_NAMES = {name: i for i, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
CRON_NAMES.update({name: i for i, name in enumerate(
    ("sun", "mon", "tue", "wed", "thu", "fri", "sat"))})
CRON_MACROS = {"@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *", "@monthly": "0 0 1 * *",
               "@weekly": "0 0 * * 0", "@daily": "0 0 * * *", "@midnight": "0 0 * * *",
               "@hourly": "0 * * * *"}
CRON_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))

# Jobs that distributions install for their own housekeeping. Listing them
# would bury the ones somebody added.
SYSTEM_CRON = re.compile(
    r"run-parts|e2scrub|debian-sa1|/sa[12]\b|sysstat|anacron|popularity-contest|sessionclean|"
    r"certbot|logrotate|mdadm|raid-check|apt-compat|dpkg|man-db|0anacron")


def cron_field(text: str, low: int, high: int) -> set[int]:
    values: set[int] = set()
    for part in text.lower().split(","):
        span, _, step = part.partition("/")
        if span == "*":
            first, last = low, high
        else:
            first_text, _, last_text = span.partition("-")
            first = CRON_NAMES.get(first_text, None)
            first = int(first_text) if first is None else first
            last = (CRON_NAMES.get(last_text) if last_text in CRON_NAMES
                    else int(last_text)) if last_text else (high if step else first)
        values.update(range(first, last + 1, int(step) if step else 1))
    return values


def parse_crontabs(text: str) -> list[CronJob]:
    """Jobs in the collected crontabs: files under /etc/cron.d and /etc/crontab name
    a user before the command, per-user crontabs do not."""
    jobs = []
    source = ""
    for raw in text.splitlines():
        header = re.match(r"^##### (.+) #####$", raw)
        if header:
            source = header.group(1)
            continue
        line = raw.strip()
        if not line or line.startswith("#") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*=", line):
            continue
        system_file = source == "/etc/crontab" or source.startswith("/etc/cron.d/")
        parts = line.split()
        if parts[0].startswith("@"):
            spec = CRON_MACROS.get(parts[0].lower(), "")
            rest = parts[1:]
            schedule = parts[0]
        else:
            spec, rest, schedule = " ".join(parts[:5]), parts[5:], " ".join(parts[:5])
        user = rest.pop(0) if system_file and rest else (source.rsplit("/", 1)[-1] if source else "")
        fields = None
        dom_any = dow_any = True
        if spec:
            try:
                bits = spec.split()
                fields = [cron_field(bit, low, high) for bit, (low, high) in zip(bits, CRON_RANGES)]
                if 7 in fields[4]:
                    fields[4].add(0)
                dom_any, dow_any = bits[2] == "*", bits[4] == "*"
            except (ValueError, IndexError):
                fields = None
        jobs.append(CronJob(source=source, schedule=schedule, user=user, command=" ".join(rest),
                            fields=fields, dom_any=dom_any, dow_any=dow_any))
    return jobs


def scheduled_before(job: CronJob, when: datetime, tolerance_s: float) -> bool:
    """Whether the job had a scheduled start in the `tolerance_s` seconds up to `when`."""
    minute = when.replace(second=0, microsecond=0)
    for back in range(int(tolerance_s // 60) + 1):
        start = minute - timedelta_seconds(60 * back)
        if 0 <= (when - start).total_seconds() <= tolerance_s and job.runs_at(start):
            return True
    return False


def statements_on_schedule(job: CronJob, rows: list[dict[str, str]], count_key: str,
                           seconds: Callable[[dict[str, str]], float]) -> list[dict[str, str]]:
    """Statements whose first and last execution both fall just after a run of the job.

    A statement that runs all the time can end on a scheduled minute by chance,
    so it must also have run no more than a few times per scheduled run. And one run by
    hand twice, hours apart, can start just after a run both times, so it must have run
    on at least a third of them: a job's own statement runs on most."""
    matched = []
    for r in rows:
        first, last = parse_timestamp(r.get("first_seen", "")), parse_timestamp(r.get("last_seen", ""))
        count = number(r.get(count_key))
        if not first or not last or count < 2 or (last - first).total_seconds() < 60:
            continue
        tolerance = 60 + seconds(r)
        if not (scheduled_before(job, first, tolerance) and scheduled_before(job, last, tolerance)):
            continue
        runs, probe = 0, first.replace(second=0, microsecond=0)
        while probe <= last and runs < 100000:
            runs += job.runs_at(probe)
            probe += timedelta_seconds(60)
        if runs and runs <= 3 * count <= 30 * runs:
            matched.append(r)
    return matched


def user_cron_jobs(env: Env) -> tuple[list[CronJob], int]:
    """Cron jobs somebody added, and how many system housekeeping jobs were left out."""
    jobs = parse_crontabs(env.text("crontabs"))
    mine = [j for j in jobs if not SYSTEM_CRON.search(j.command)]
    return mine, len(jobs) - len(mine)


def digest_rows(env: Env) -> list[dict[str, str]]:
    """Both digest rankings, each statement once."""
    rows: dict[str, dict[str, str]] = {}
    for r in env.table("pfs_statements_by_time") + env.table("pfs_statements_by_rows_examined"):
        rows.setdefault(r.get("statement", ""), r)
    return list(rows.values())


# Performance Schema's timers are unsigned picoseconds. A call whose end reads earlier than
# its start (a clock step, or a virtual machine's timer) wraps to nearly 2**64 ps, which shows
# as a maximum of 18,446,744 s. No real call takes 2**63 ps (106 days), so beyond that it is a
# wrap, not a duration. The sum wraps back by the same amount, so totals and means stay right.
PFS_WRAP_MS = 2 ** 63 / 1e9


def pfs_max_ms(r: dict[str, str]) -> float | None:
    """A digest's longest call in ms, or None when its timer wrapped."""
    value = number(r.get("max_ms"))
    return None if value >= PFS_WRAP_MS else value


def digest_seconds(r: dict[str, str]) -> float:
    return (pfs_max_ms(r) or 0.0) / 1000


def cron_digests(env: Env) -> dict[str, CronJob]:
    """Digest statements that run on a cron job's schedule, by statement text."""
    found: dict[str, CronJob] = {}
    for job in user_cron_jobs(env)[0]:
        for r in statements_on_schedule(job, digest_rows(env), "count_star", digest_seconds):
            found.setdefault(r.get("statement", ""), job)
    return found


def render_cron(env: Env) -> str:
    if "crontabs" not in env.files:
        return ""
    mine, system = user_cron_jobs(env)
    if not mine and not system:
        return ("<h3>Scheduled jobs (cron)</h3>"
                '<p class="none">No crontab entries were found in /etc/crontab or /etc/cron.d. '
                "Per-user crontabs under /var/spool/cron are read only when the collector may.</p>")
    rows = []

    def missed(job: CronJob, r: dict[str, str], count_key: str) -> str:
        """Runs that were due between a statement's first and last call but did not make
        it. Only the digests count every call; the slow log keeps only the slow ones."""
        first = parse_timestamp(r.get("first_seen", "").partition(".")[0])
        last = parse_timestamp(r.get("last_seen", "").partition(".")[0])
        if count_key != "count_star" or not first or not last or job.fields is None:
            return ""
        # Performance Schema stamps a call when it ends, so the first call came from the
        # last scheduled run at or before its time, which may be a minute or more earlier.
        moment = first.replace(second=0)
        for _ in range(24 * 60):
            if job.runs_at(moment):
                break
            moment -= timedelta_seconds(60)
        due = 0
        while moment <= last and due < 10_000:
            due += job.runs_at(moment)
            moment += timedelta_seconds(60)
        calls = int(number(r.get(count_key)))
        if calls >= due:
            return ""
        gap = due - calls
        return (f"; {due} runs were due from the first to the last, so {gap} "
                f"{'run' if gap == 1 else 'runs'} did not get this far: the job failed, was "
                "refused a connection or was skipped then")

    def listed(label: str, matched: list[dict[str, str]], count_key: str, job: CronJob) -> str:
        shown = "; ".join(
            f"{short_statement(r.get('statement', ''), 90)} ({human_count(number(r.get(count_key)))} "
            f"times, last {r.get('last_seen', '')[11:16]}{missed(job, r, count_key)})"
            for r in matched[:3])
        more = f"; and {len(matched) - 3} more" if len(matched) > 3 else ""
        return f"{label}: {shown}{more}."

    for job in mine:
        # The slow log's shapes read better; the digests also hold the fast statements.
        slow = statements_on_schedule(job, env.table("slow_log_summary"), "count",
                                      lambda r: number(r.get("max_s")))
        digests = statements_on_schedule(job, digest_rows(env), "count_star", digest_seconds)
        found = ([listed("Slow log", slow, "count", job)] if slow else []) + (
            [listed("Statement digests", digests, "count_star", job)] if digests else [])
        if found:
            statements = " ".join(found)
        elif job.fields is None:
            statements = "runs at boot only" if job.schedule.lower() == "@reboot" else "schedule not understood"
        else:
            statements = "none found"
        rows.append([code(job.source), code(job.schedule), html.escape(job.user),
                     code(short_statement(job.command, 160)), html.escape(statements)])
    lead = (
        '<p class="lead">Jobs the operating system runs on a schedule, from the crontabs the '
        "collector could read. A statement listed against a job ran only just after that job's "
        "scheduled times, from its first to its last execution: the likely cause of a spike that "
        "recurs on the same schedule. Times are the server's local time.</p>")
    left_out = (f'<p class="caveat">{system} standard system jobs (sysstat, filesystem '
                "checks, cron.hourly/daily/weekly/monthly) are left out.</p>" if system else "")
    return ("<h3>Scheduled jobs (cron)</h3>" + lead
            + table_html(["Crontab", "Schedule", "User", "Command", "Statements at those times"], rows,
                         "No cron jobs besides the system's own.")
            + left_out)


# The error log as the collector's errorlog.py summarises it. Older collections
# kept only the tail, which the report summarises the same way.
_ERROR_LOG_LINE = re.compile(
    r"^(?P<time>\d{4}-\d{2}-\d{2}\s+\d{1,2}:\d{2}:\d{2}|\d{6}\s+\d{1,2}:\d{2}:\d{2})"
    r"(?:\s+\S+)?\s+\[(?P<severity>[A-Za-z]+)\]\s?(?P<message>.*)$")
_ERROR_LOG_SEVERITY = {"error": "ERROR", "warning": "Warning", "note": "Note", "system": "Note"}


def error_log_kind(message: str) -> str:
    text = re.sub(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|`[^`]*`", "?", message)
    text = re.sub(r"\b0x[0-9a-fA-F]+\b", "?", text)
    text = re.sub(r"\b\d+(?:\.\d+)*\b", "?", text)
    return re.sub(r"\s+", " ", text).strip()[:200]


def summarize_error_tail(text: str) -> tuple[list[dict[str, str]], dict[str, str]]:
    """The collected tail of the error log, grouped like the collector's summary."""
    groups: dict[tuple[str, str], dict[str, str]] = {}
    stats = {"messages": 0, "first": "", "last": "", "lines": 0, "starts": 0,
             "last_start": "", "crash_recoveries": 0, "last_crash_recovery": ""}
    recovering = False
    for line in text.splitlines():
        stats["lines"] += 1
        match = _ERROR_LOG_LINE.match(line)
        if not match:
            continue
        when = " ".join(match.group("time").split())
        severity = _ERROR_LOG_SEVERITY.get(match.group("severity").lower(), match.group("severity"))
        message = match.group("message").strip()
        stats["messages"] += 1
        stats["first"] = stats["first"] or when
        stats["last"] = when
        if "ready for connections" in message:
            stats["starts"] += 1
            stats["last_start"] = when
            recovering = False
        elif re.search(r"Starting crash recovery|Recovering after a crash", message) and not recovering:
            recovering = True
            stats["crash_recoveries"] += 1
            stats["last_crash_recovery"] = when
        g = groups.setdefault((severity, error_log_kind(message)),
                              {"count": 0, "first_seen": when, "last_seen": when})
        g["count"] += 1
        g["last_seen"] = when
        g["example"] = re.sub(r"\s+", " ", message)[:300]
    order = {"ERROR": 0, "Warning": 1, "Note": 2}
    rows = [{"severity": sev, "message": kind_, "count": str(g["count"]),
             "first_seen": g["first_seen"], "last_seen": g["last_seen"], "example": g["example"]}
            for (sev, kind_), g in sorted(groups.items(),
                                          key=lambda item: (order.get(item[0][0], 3), -item[1]["count"]))]
    for severity in ("ERROR", "Warning", "Note"):
        stats[severity.lower() + "s"] = sum(g["count"] for (sev, _), g in groups.items() if sev == severity)
    return rows, {k: str(v) for k, v in stats.items()}


def error_minute(text: str) -> datetime | None:
    """A minute as the error log writes it: "2026-12-18 9:48", or "201218 9:48" before 10.1."""
    for form in ("%Y-%m-%d %H:%M", "%y%m%d %H:%M"):
        try:
            return datetime.strptime(" ".join(text.split()), form)
        except ValueError:
            pass
    return None


# Kinds of message shown as columns of the per-minute table, and minutes listed.
ERROR_MINUTE_KINDS = 4
ERROR_MINUTES_SHOWN = 40


def render_error_minutes(env: Env, window: Window | None) -> str:
    """Errors and warnings per minute of the metrics window, a column per kind, so that
    the order of a flood shows: which message came first, and when it stopped."""
    if not env.checked("error_log_minutes"):
        return ""
    counts: dict[datetime, dict[str, int]] = {}
    for row in env.table("error_log_minutes"):
        minute = error_minute(row.get("minute", ""))
        if minute is None:
            continue
        if window and window.start and window.stop and not (
                window.start.replace(second=0, microsecond=0) <= minute <= window.stop):
            continue
        kind, kinds = row.get("message", ""), counts.setdefault(minute, {})
        kinds[kind] = kinds.get(kind, 0) + int(number(row.get("count")))
    if not counts:
        return ('<p class="none">No errors or warnings were logged during the metrics window.</p>'
                if window and window.start else "")
    totals: dict[str, int] = {}
    for kinds in counts.values():
        for kind, count in kinds.items():
            totals[kind] = totals.get(kind, 0) + count
    columns = sorted(totals, key=lambda k: -totals[k])[:ERROR_MINUTE_KINDS]
    others = len(totals) - len(columns)
    minutes = sorted(counts)
    if len(minutes) > ERROR_MINUTES_SHOWN:
        busiest = sorted(minutes, key=lambda m: -sum(counts[m].values()))[:ERROR_MINUTES_SHOWN]
        minutes = sorted(busiest)
    one_day = minutes[0].date() == minutes[-1].date()
    rows = []
    for minute in minutes:
        kinds = counts[minute]
        rows.append([minute.strftime("%H:%M" if one_day else "%Y-%m-%d %H:%M")]
                    + [human_count(kinds.get(kind, 0)) if kinds.get(kind) else "" for kind in columns]
                    + ([human_count(sum(c for k, c in kinds.items() if k not in columns)) or ""]
                       if others else []))
    left = len(counts) - len(minutes)
    lead = (
        '<p class="lead">Errors and warnings per minute of the metrics window, by kind, as the '
        "collector counted them in the log: the order of what the counts above add up. A minute "
        "with none is left out."
        + (f" Only the {ERROR_MINUTES_SHOWN} minutes with the most are listed; {left} more "
           "had fewer." if left else "") + "</p>")
    headers = ["Minute"] + [kind if len(kind) <= 90 else kind[:89].rstrip() + "…"
                            for kind in columns] + (
        [f"{others} other kind{'s' if others > 1 else ''}"] if others else [])
    return ('<h3>Error log, minute by minute</h3>' + lead + '<div class="dense">'
            + table_html(headers, rows) + "</div>")


def render_error_log(env: Env, window: Window | None = None) -> str:
    meta = key_values(env.text("error_log_meta"))
    tail = env.text("error_log_tail")
    path = env.var("log_error", "")
    partial = ""
    if env.checked("error_log_summary"):
        rows, stats = env.table("error_log_summary"), meta
        source = meta.get("source", path)
        if meta.get("bytes_read") and meta.get("file_size") and meta["bytes_read"] != meta["file_size"]:
            partial = (f" Only the last {human_bytes(number(meta['bytes_read']))} of the "
                       f"{human_bytes(number(meta['file_size']))} file were read.")
    elif meta.get("error") or tail.startswith("ERROR:"):
        why = meta.get("error") or tail.splitlines()[0][6:].strip()
        return ('<h3>Error log</h3><p class="unavailable"><strong>Not read.</strong> '
                + html.escape(why[:300]) + "</p>")
    elif tail:
        rows, stats = summarize_error_tail(tail)
        source = path
        # The collector kept the last 1,000 lines; fewer means it had the whole log.
        if number(stats["lines"]) >= 1000:
            partial = (f" This collection kept only the last {human_count(number(stats['lines']))} "
                       "lines, so anything older is missing, and one flood of a single message "
                       "can fill all of them. Newer collectors count every message in the log.")
    elif "hostInfo=false" in env.text("collector"):
        return ('<h3>Error log</h3><p class="unavailable"><strong>Not read.</strong> The error log '
                "is a file on the database server, and the collector did not run there.</p>")
    else:
        return ""

    def count(key: str) -> int:
        return int(number(stats.get(key)))

    lead = (
        f'<p class="lead">{human_count(count("messages"))} messages in {code(source or "the error log")}'
        + (f" ({human_bytes(number(meta['file_size']))})" if number(meta.get("file_size")) else "")
        + (f", {html.escape(stats.get('first', ''))} to {html.escape(stats.get('last', ''))}"
           if stats.get("first") else "")
        + f": {human_count(count('errors'))} errors, {human_count(count('warnings'))} warnings and "
        f"{human_count(count('notes'))} notes, grouped by message with names and numbers replaced "
        f"by {code('?')}. Refused and aborted connections keep their account, so they group by "
        f"account; in other groups the example is one of many, and the others may name another "
        f"table, account or host.{partial}</p>")
    life = ""
    if count("starts"):
        life = ("The server started once in this log, at " if count("starts") == 1
                else f"The server started {count('starts')} times in this log, last at ")
        life += html.escape(stats.get("last_start", "")) + "."
        recovered = stats.get("last_crash_recovery", "")
        last_start = parse_timestamp(stats.get("last_start", ""))
        last_recovery = parse_timestamp(recovered)
        if last_start and last_recovery and timedelta_seconds(0) <= last_start - last_recovery <= timedelta_seconds(3600):
            life = ('<p class="caveat"><strong>The last start followed a crash.</strong> ' + life
                    + " Before it, InnoDB recovered from its redo log, so the server had not shut "
                    "down cleanly: it crashed, was killed, or its machine or container stopped "
                    "under it. The log does not say which.</p>")
        else:
            life = f'<p class="lead">{life}</p>'
    shown = [r for r in rows if r.get("severity") in ("ERROR", "Warning")]
    table_rows = [[f'<span class="sev sev-{"high" if r.get("severity") == "ERROR" else "medium"}">'
                   f'{html.escape(r.get("severity", ""))}</span>',
                   human_count(number(r.get("count"))),
                   html.escape(r.get("first_seen", "")), html.escape(r.get("last_seen", "")),
                   code(r.get("message", "")), html.escape(r.get("example", ""))]
                  for r in shown[:20]]
    more = len(shown) - len(table_rows)
    return ("<h3>Error log</h3>" + lead + life
            + table_html(["Severity", "Count", "First", "Last", "Message", "Latest example"],
                         table_rows, "No errors or warnings.")
            + (f'<p class="none">{more} more kinds of error or warning are not shown.</p>' if more > 0 else "")
            + render_error_minutes(env, window))


def render_innodb(env: Env, window: Window) -> str:
    bp = env.num("innodb_buffer_pool_size", "variables")
    ram = total_ram_bytes(env)
    reads = env.num("Innodb_buffer_pool_read_requests")
    disk = env.num("Innodb_buffer_pool_reads")
    pool = [
        ["Size", html.escape(human_bytes(bp) + (f" ({pct(bp, ram)} of total RAM)" if ram else "")),
         "Memory allocated to cache data and index pages"],
        ["Read hit ratio", pct(reads - disk, reads) if reads else "n/a",
         "Share of read requests served from memory rather than disk"],
        data_row(env, bp),
        ["Pages: total / free / dirty",
         f"{human_count(env.num('Innodb_buffer_pool_pages_total'))} / "
         f"{human_count(env.num('Innodb_buffer_pool_pages_free'))} / "
         f"{human_count(env.num('Innodb_buffer_pool_pages_dirty'))}",
         "16 KB pages; dirty pages are modified and not yet written to disk"],
        ["Dump at shutdown / load at startup",
         html.escape(f"{env.var('innodb_buffer_pool_dump_at_shutdown','?')} / {env.var('innodb_buffer_pool_load_at_startup','?')}"),
         "Whether the pool is saved and restored across restarts to avoid a cold cache"],
    ]
    # One file since MariaDB 10.6; 10.4 has two by default, 10.5 one.
    log_files = int(env.num("innodb_log_files_in_group", "variables")) or 1
    log_size = env.num("innodb_log_file_size", "variables") * log_files
    durability = [
        [code("innodb_flush_log_at_trx_commit"), html.escape(env.var("innodb_flush_log_at_trx_commit", "?")),
         "1 flushes on every commit (full ACID); 2 can lose up to a second on OS crash"],
        [code("sync_binlog"), html.escape(env.var("sync_binlog", "?")),
         "How often the binary log is synced to disk; 1 is safest"],
        [code("innodb_flush_method"), html.escape(env.var("innodb_flush_method", "?")),
         "How InnoDB writes data and log files"],
        [code("innodb_doublewrite"), html.escape(env.var("innodb_doublewrite", "?")),
         "Guards against partially written pages during a crash"],
        [code("innodb_log_file_size"), html.escape(human_bytes(env.num("innodb_log_file_size", "variables")))
         + (f" in each of {log_files} files" if log_files > 1 else ""),
         "Redo log size; too small forces frequent checkpoint flushing"],
        [code("innodb_file_per_table"), html.escape(env.var("innodb_file_per_table", "?")),
         "Whether each table gets its own tablespace file"],
    ]
    redo = window.redo
    redo_note = ""
    if redo:
        at = f" at {redo.peak_time:%H:%M:%S}" if redo.peak_time else ""
        durability.append([
            "Checkpoint age, window peak",
            html.escape(f"{human_bytes(redo.peak_age)} of {human_bytes(redo.max_age)} "
                        f"({pct(redo.peak_age, redo.max_age, 0)}){at}"),
            "Redo written since the last checkpoint. Past 7/8 of the maximum, InnoDB flushes "
            "dirty pages as fast as it can; at the maximum, writes wait for a checkpoint"])
        if redo.peak_minute_bytes:
            durability.append([
                "Redo written, busiest minute",
                html.escape(human_bytes(redo.peak_minute_bytes)
                            + (f" at {redo.peak_minute_time:%H:%M}" if redo.peak_minute_time else "")
                            + (f"; the log holds {log_size / redo.peak_minute_bytes:.1f} "
                               "minutes at that rate" if log_size else "")),
                "From the log sequence number in the 1-second samples"])
        if redo.ratio >= 0.75:
            past = (" That is past 7/8, where InnoDB flushes dirty pages as fast as it can, and "
                    "writes stall if it cannot keep up." if redo.ratio >= 0.875 else "")
            redo_note = (
                '<p class="caveat"><strong>Redo log pressure:</strong> during the metrics window '
                f"the checkpoint age reached {pct(redo.peak_age, redo.max_age, 0)} of its maximum"
                f"{html.escape(at)}.{past} A larger " + code("innodb_log_file_size")
                + " gives the page cleaner more room, so checkpoints come less often and flushing "
                "stays smooth. The <em>InnoDB Checkpoint Age</em> chart in section 5 shows when.</p>")
    return (
        "<h3>Buffer pool</h3>"
        + table_html(["Setting / metric", "Value", "What it means"], pool)
        + "<h3>Durability and logging</h3>"
        + table_html(["Setting", "Value", "What it means"], durability)
        + redo_note
        + render_deadlocks(env, window)
    )


def deadlock_minutes(times: list[datetime], most: int = 16) -> str:
    """Each minute a kind of deadlock was seen, with how many when more than one, so that
    kinds can be matched to the minutes the timeline counts. The date is given when it
    changes."""
    minutes: dict[datetime, int] = {}
    for moment in times:
        minute = moment.replace(second=0, microsecond=0)
        minutes[minute] = minutes.get(minute, 0) + 1
    cells, day = [], None
    for minute, count in list(minutes.items())[:most]:
        cells.append(minute.strftime("%H:%M" if minute.date() == day else "%Y-%m-%d %H:%M")
                     + (f" ({count})" if count > 1 else ""))
        day = minute.date()
    more = len(minutes) - most
    return ", ".join(cells) + (f" and {more} more minutes" if more > 0 else "")


def render_deadlocks(env: Env, window: Window) -> str:
    """Deadlocks: the counter, and the ones caught in the InnoDB status, grouped by
    the statements involved."""
    found = merge_deadlocks(list(window.deadlocks)
                            + [parse_deadlock(env.text("mariadb_innodb_status"))])
    total = env.num("Innodb_deadlocks")
    counted = "Innodb_deadlocks" in env.status
    if not found and not total:
        return ('<h3>Deadlocks</h3><p class="none">None since the last restart.</p>'
                if counted else "")
    groups: dict[tuple, list[Deadlock]] = {}
    for deadlock in found:
        signature = tuple(sorted((t.account, t.statement[:200]) for t in deadlock.transactions))
        groups.setdefault(signature, []).append(deadlock)
    rows = []
    for items in sorted(groups.values(), key=lambda d: (-len(d), d[0].time or datetime.min)):
        last = items[-1]
        times = [d.time for d in items if d.time]
        when = deadlock_minutes(times)
        if window.start and times and times[-1] < window.start:
            when += ", before the metrics window"
        cells = []
        for number_, tx in enumerate(last.transactions, 1):
            cell = (f"({number_}) " + code(tx.account or "?") + " "
                    + code(short_statement(tx.statement or "statement not shown")))
            if tx.waits_for:
                cell += "<br>waits for " + html.escape(tx.waits_for)
            if number_ == last.rolled_back:
                cell += " <strong>(rolled back)</strong>"
            cells.append(cell)
        rows.append([str(len(items)), html.escape(when), "<br>".join(cells)])
    samples = window.innodb_status_samples
    # MariaDB 10.5 leaves the counter at 0 however many there are; 10.6 counts them.
    unreliable = counted and total < len(found)
    lead = (
        '<p class="lead">'
        + (f"{code('Innodb_deadlocks')} reads {human_count(total)}, but InnoDB printed at least "
           f"{len(found)}: this server does not keep the counter, so how many there were is not "
           "known. " if unreliable else
           f"{code('Innodb_deadlocks')} counts {human_count(total)} since the last restart. "
           if counted else "")
        + "Each deadlock rolled back one transaction, which the application had to retry or "
        "report as an error. InnoDB keeps only the latest one, "
        + (f"and the collector read it {samples} time{'s' if samples != 1 else ''} during the "
           f"metrics window. The {len(found)} distinct one{'s' if len(found) != 1 else ''} it "
           f"found {'are' if len(found) != 1 else 'is'} a sample, grouped by the statements "
           "involved, with the minutes each kind was seen"
           + ("." if unreliable else
              "; the timeline's Deadlocks column counts all of them minute by minute.")
           if samples else "so this is the one in the status read at collection time.")
        + "</p>")
    return ("<h3>Deadlocks</h3>" + lead
            + table_html(["Seen", "When", "Transactions, as InnoDB printed them"], rows))


def data_row(env: Env, pool: float) -> list[str]:
    """How the buffer pool compares with the InnoDB data it caches."""
    usage = disk_usage(env)
    meaning = ("Tablespace files, including the full-text and vector indexes that "
               "information_schema.tables leaves out. Reads of whatever does not fit come from disk")
    if usage and usage.user_bytes:
        data = usage.user_bytes
        fit = ("the buffer pool is larger" if pool >= data
               else f"the buffer pool can hold {pct(pool, data, 0)} of it")
        return ["InnoDB data on disk", html.escape(f"{human_bytes(data)}; {fit}"), meaning]
    dataset = env.table("dataset")
    reported = dataset[0].get("TOTAL_SIZE", "?") if dataset else "?"
    value = f"unknown; information_schema reports {reported}, which can understate it"
    if datadir_size(env):
        value += f", and the data directory holds {datadir_size(env)}, logs included"
    return ["InnoDB data on disk", html.escape(value),
            meaning + ". This collection has no tablespace sizes; newer collectors read them"]


def lifetime_count(env: Env, name: str) -> str:
    """A counter since the last restart, as a daily rate only when there is a day to
    average over: a few minutes' count scaled up to a day is a guess, not a rate."""
    count = env.num(name)
    uptime = env.num("Uptime")
    if uptime >= 86400:
        return f"{human_count(count)} ({count / (uptime / 86400):.1f}/day)"
    if uptime:
        return f"{human_count(count)} in {human_uptime(uptime)}"
    return human_count(count)


# Connection_errors_* other than max_connections, and what each means.
CONNECTION_ERRORS = {
    "Connection_errors_accept": "accept() failed on the listening port",
    "Connection_errors_internal": "the server could not start a thread or ran out of memory",
    "Connection_errors_peer_address": "the client's address could not be read",
    "Connection_errors_select": "select() or poll() failed on the listening port",
    "Connection_errors_tcpwrap": "refused by the TCP wrappers library",
}


def plural(count: int, word: str) -> str:
    return f"{human_count(count)} {word}{'' if count == 1 else 's'}"


def window_connections(window: Window | None, limit: float
                       ) -> tuple[float, datetime, float, list[datetime]] | None:
    """(most connected, the step it was first reached, refused at the limit, the steps
    at the limit) in the metrics window, from the status samples. The server's own peak
    is since its start."""
    timeline = window.timeline if window else None
    if not timeline:
        return None
    most, at, refused, full = -1.0, None, 0.0, []
    for moment, row in sorted(timeline.rows.items()):
        connected = row.gauges.get("connected")
        if connected and max(connected) > most:
            most, at = max(connected), moment
        if connected and limit and max(connected) >= limit:
            full.append(moment)
        refused += row.counters.get("refused", 0.0)
    return (most, at, refused, full) if at is not None else None


def render_connections(env: Env, window: Window | None = None) -> str:
    max_conn = env.num("max_connections", "variables")
    peak = env.num("Max_used_connections")
    peak_time = env.status.get("Max_used_connections_time", "")
    refused = env.num("Connection_errors_max_connections")
    aborted = env.num("Aborted_connects")
    # Connection_errors_max_connections counts only the attempts turned away before
    # login. With one place left over the limit, the next login gets it, is refused
    # with the same error 1040, and is counted in Aborted_connects alone: clients that
    # try one at a time are all refused without the counter moving.
    past_limit = bool(max_conn) and peak > max_conn
    undercount = past_limit and aborted > refused
    rows = [
        ["Current connections", human_count(env.num("Threads_connected")),
         "Connections open when the collection ran"],
        ["Peak connections", f"{human_count(peak)}" + (f" ({pct(peak, max_conn)} of the limit)" if max_conn else "")
         + (f", at {html.escape(peak_time)}" if peak_time else ""),
         "Highest simultaneous connections since the last restart"
         + (". One more than the limit: MariaDB lets one extra login in, so that an account with "
            "the CONNECTION ADMIN privilege (part of SUPER and ALL PRIVILEGES) can still get in, "
            "and refuses any other account once it has logged in. Either can have been the one "
            "extra here. If an application account holds that privilege, it can take the place "
            "meant for the administrator who would fix things" if past_limit else "")],
        [code("max_connections"), html.escape(env.var("max_connections", "?")),
         "Configured connection limit"],
    ]
    in_window = window_connections(window, max_conn)
    if in_window:
        most, at, _, full = in_window
        rows.insert(2, [
            "Peak in the metrics window",
            f"{human_count(most)}, first at {at:%Y-%m-%d %H:%M}"
            + (f"; at the limit in {span_text(len(full) * window.timeline.step)} "
               f"of the timeline, from {full[0]:%H:%M}" if full else ""),
            f"Highest {code('Threads_connected')} in any status sample of the window, and the "
            f"{step_text(window.timeline.step)} it was first reached. It also counts the server's "
            "own threads, such as the event scheduler, so it can read one or two more than the "
            "client connections the peak above counts, which may be from before the window"])
    if "Connection_errors_max_connections" in env.status:
        rows.append(["Refused at the limit", lifetime_count(env, "Connection_errors_max_connections")
                     + (f"; {human_count(in_window[2])} of them in the metrics window"
                        if in_window and "refused" in TIMELINE_MODES else ""),
                     "Connection attempts turned away with \"Too many connections\" because "
                     + code("max_connections") + " was reached. Each one was an error for whoever "
                     "tried to connect"
                     + (". Can be too low: MariaDB does not count here a login that took the one "
                        "extra place and was then refused, only under Aborted connects"
                        if undercount else "")])
    rows += [
        [code("thread_cache_size"), html.escape(env.var("thread_cache_size", "?")),
         "Threads kept for reuse instead of being created per connection"],
        ["Aborted connects", lifetime_count(env, "Aborted_connects"),
         "Failed connection attempts: refused at the limit, failed authentication, timeouts or "
         "network problems"
         + (f". {human_count(refused)} of them were refused at the limit" if refused and aborted else "")],
        ["Aborted clients", lifetime_count(env, "Aborted_clients"),
         "Connections closed without a clean disconnect"],
        [code("skip_name_resolve"), html.escape(env.var("skip_name_resolve", "?")),
         "OFF makes the server do a reverse DNS lookup on every new connection"],
    ]
    for name, meaning in CONNECTION_ERRORS.items():
        if env.num(name):
            rows.append([code(name), lifetime_count(env, name), html.escape(meaning)])
    note = ""
    if refused:
        note = (
            '<p class="caveat"><strong>Clients were refused:</strong> '
            f"{human_count(refused)} connection attempts got \"Too many connections\" since the last "
            f"restart. Connections peaked at {human_count(peak)} of {human_count(max_conn)}"
            + (f" at {html.escape(peak_time)}" if peak_time else "")
            + ". A higher " + code("max_connections") + " helps only if the server can run that "
            "many sessions at once. Often the cause is connections held open by slow statements "
            "or locks, a client that opens connections and leaves them idle, or an application "
            "with no connection pool. <em>Sessions by account</em> in section 5 shows whether the "
            "sessions were running or idle; the error log in section 2 and the timeline show "
            "when it happened.</p>")
    elif undercount:
        note = (
            '<p class="caveat"><strong>The limit was reached:</strong> connections peaked at '
            f"{human_count(peak)} of {human_count(max_conn)}"
            + (f" at {html.escape(peak_time)}" if peak_time else "")
            + f". How many clients were refused is not known: {human_count(aborted)} connection "
            "attempts failed, and MariaDB does not tell those refused at the limit after logging "
            "in from the ones with a wrong password."
            + (" The error log in section 2 lists the wrong passwords."
               if env.checked("error_log_summary") else "") + "</p>")
    return table_html(["Setting / metric", "Value", "What it means"], rows) + note


def span_text(seconds: int) -> str:
    """'2 minutes', or '30 seconds' for less than one."""
    return f"{seconds} seconds" if seconds < 60 else plural(seconds // 60, "minute")


def step_text(seconds: int) -> str:
    for size, name in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds % size == 0:
            count = seconds // size
            return name if count == 1 else f"{count} {name}s"
    return f"{seconds} seconds"


def step_count(value: float) -> str:
    return human_count(round(value))


# Statement shapes given a number of their own; the rest are counted as "other".
TIMELINE_STATEMENTS = 20


TIMELINE_MODES = {key: mode for key, _, mode in TIMELINE_COUNTERS}

# A history list shorter than this is everyday purge lag.
HISTORY_WORTH_SHOWING = 10_000


def step_value(row: TimelineRow, key: str) -> float | None:
    """A counter's figure for one step: per second, or the count for the whole step."""
    if not row.seconds or key not in row.counters:
        return None
    value = row.counters[key]
    if key == "aborted":
        # The server counts a refusal at max_connections here as well.
        value = max(0.0, value - row.counters.get("refused", 0.0))
    return value / row.seconds if TIMELINE_MODES[key] == "rate" else value


def statements_by_sessions(timeline: Timeline) -> list[str]:
    return sorted(timeline.statements, key=lambda q: (-timeline.statements[q].sessions, q))


def statement_names(timeline: Timeline | None) -> dict[str, str]:
    """S1, S2, … for the statements the process list caught, the most frequent first."""
    if timeline is None:
        return {}
    return {shape: f"S{i}" for i, shape in
            enumerate(statements_by_sessions(timeline)[:TIMELINE_STATEMENTS], 1)}


# What the list of stretches looks at: key, label, what counts as standing out,
# and the least an increase must amount to. A number is times the usual level; a
# text such as ">=90" is a level of its own, where "usual" is no guide because
# the limit is what matters.
STANDOUTS = (
    ("statements", "Statements/s", 1.5, 1.0),
    ("selects", "Selects/s", 1.5, 1.0),
    ("writes", "Writes/s", 1.5, 1.0),
    ("connects", "New connections", 2.0, 20.0),
    ("connected", "Connected sessions", 1.5, 10.0),
    ("refused", "Connections refused", 2.0, 1.0),
    ("aborted", "Other failed connects", 2.0, 5.0),
    ("running", "Running sessions (average)", 1.5, 3.0),
    ("cpu", "CPU", ">=90", 0.0),
    ("slow", "Slow queries", 1.5, 10.0),
    ("index_rows", "Index rows/s", 1.5, 10_000.0),
    ("scan_rows", "Scan rows/s", 1.5, 10_000.0),
    ("disk_reads", "Disk reads/s", 1.5, 100.0),
    ("tmp_disk", "Temporary tables on disk", 2.0, 60.0),
    ("redo", "Redo written/s", 2.0, 100_000.0),
    ("checkpoint", "Checkpoint age", ">=75", 0.0),
    ("lock_waits", "Row lock waits", 2.0, 20.0),
    ("lock_time", "Time spent in row lock waits (ms)", 2.0, 1000.0),
    ("deadlocks", "Deadlocks", 2.0, 1.0),
    ("oldest_trx", "Oldest transaction (s)", ">=30", 0.0),
    ("history", "History list", 2.0, HISTORY_WORTH_SHOWING),
)


def figure_format(key: str) -> Callable[[float], str]:
    if key in ("cpu", "checkpoint"):
        return lambda v: f"{v:.0f}%"
    if TIMELINE_MODES.get(key) == "rate" or key == "running":
        return format_number
    return lambda v: human_count(round(v))


def find_standouts(
        timeline: Timeline,
        ) -> list[tuple[str, str, Callable[[float], str], list[tuple[datetime, datetime, float, float]]]]:
    """(label, usual level, format, [Stretch]) per figure.

    Usual is the median over the steps that had traffic, so an hour that was
    mostly overloaded has a high usual level, and the quiet edges do not lower it."""
    times = sorted(timeline.rows)
    half = timeline.step / 2
    traffic = {t: step_value(timeline.rows[t], "statements") for t in times
               if timeline.rows[t].seconds >= half}
    traffic = {t: v for t, v in traffic.items() if v is not None}
    if len(traffic) < 5:
        return []
    busy = [t for t in times if traffic.get(t, 0) >= statistics.median(traffic.values()) * 0.1]

    def value(row: TimelineRow, key: str) -> float | None:
        if key in TIMELINE_MODES:
            return step_value(row, key)
        values = row.gauges.get(key)
        if not values:
            return None
        return sum(values) / len(values) if key in ("running", "cpu") else max(values)

    found = []
    for key, label, limit, least in STANDOUTS:
        # Rates only where there was traffic, so the quiet edges do not count as a fall. A
        # gauge everywhere: sessions piling up while traffic stops is a stall.
        steps = busy if key in TIMELINE_MODES else times
        values = {t: v for t in steps if (v := value(timeline.rows[t], key)) is not None}
        if not values:
            continue
        usual = statistics.median(values.values())
        stretches = find_stretches(values, usual, limit, least, timeline.step)
        if stretches:
            show = figure_format(key)
            if key == "cpu":
                notes = (["whole host"] if timeline.host_wide else []) + (
                    ["approximate time"] if not timeline.cpu_exact else [])
                label += f" ({', '.join(notes)})" if notes else ""
            found.append((label, show(usual), show, stretches))
    return found


class Stretch(NamedTuple):
    first: datetime
    last: datetime
    most: float         # the highest single step
    times_usual: float  # that step against the usual level; 0 for a fixed limit
    peak: datetime      # when the highest step was


def find_stretches(values: dict[datetime, float], usual: float, limit: float | str, least: float,
                   step: int) -> list[Stretch]:
    """Each run of steps well above usual. `limit` is times the usual level, or a level of
    its own such as ">=90"."""
    fixed = float(limit[2:]) if isinstance(limit, str) else None
    stretches: list[list] = []
    for moment, v in values.items():
        if v < fixed if fixed is not None else (v < usual * limit or v - usual < least):
            continue
        # One ordinary step does not end a stretch.
        if stretches and (moment - stretches[-1][1]).total_seconds() <= 2 * step:
            stretches[-1][1] = moment
            if v > stretches[-1][2]:
                stretches[-1][2:4] = [v, moment]
        else:
            stretches.append([moment, moment, v, moment])
    return [Stretch(a, b, most, most / usual if usual and fixed is None else 0.0, peak)
            for a, b, most, peak in stretches]


def stretches_text(stretches: list[Stretch], clock: str,
                   show: Callable[[float], str], most_listed: int = 8) -> str:
    """A stretch of several steps gives its highest step and when it was, so that the
    figure is not read as the level all the way through."""
    kept = sorted(sorted(stretches, key=lambda x: -x.most)[:most_listed])
    cells = []
    for first, last, most, times_usual, peak in kept:
        # Across midnight the clock carries the date; once is enough for a stretch in one day.
        end_clock = clock.split(" ")[-1] if " " in clock and first.date() == last.date() else clock
        when = first.strftime(clock) + ("" if first == last else f"–{last.strftime(end_clock)}")
        ratio = f", {times_usual:.1f}×" if 0 < times_usual < 100 else (
            ", over 100×" if times_usual else "")
        top = show(most) if first == last else f"peak {show(most)} at {peak.strftime(end_clock)}"
        cells.append(f"<strong>{when}</strong> ({top}{ratio})")
    more = len(stretches) - len(kept)
    return "; ".join(cells) + (f"; {more} lower" if more else "")


def render_standouts(timeline: Timeline, clock: str) -> str:
    found = find_standouts(timeline)
    if not found:
        return ""
    rows = []
    for label, usual, show, stretches in found:
        rows.append([html.escape(label), html.escape(usual), stretches_text(stretches, clock, show)])
    lead = (
        f"Where a figure was well above its usual level, which is its median over each "
        f"{step_text(timeline.step)} of the window that had traffic. Times name the first and last "
        f"{step_text(timeline.step)}. In brackets, the highest value, when "
        "it was if the stretch is longer, and how many times the usual that is: the rest of "
        "the stretch was lower. Listed from 1.5 or 2 times the usual, and only where the "
        "rise is more than a handful; CPU from 90%, checkpoint age from 75% and an open "
        "transaction from 30 seconds. A stretch is not a fault: more "
        "traffic, a scheduled job and an incident all show here. Where most of the window was "
        "busy, the usual level is high too, and the timeline shows better when it began.")
    return ('<h3>Stretches that stand out</h3><p class="lead">' + html.escape(lead) + "</p>"
            + table_html(["Figure", "Usual", "Well above it"], rows))


# Statements shown over time, and the least a rise must amount to.
LOADS_MAX = 20
LOAD_CALLS_LEAST = 10.0


def performance_schema_off(env: Env) -> bool:
    """Its tables are there and empty then: no row means not measured, not zero."""
    return env.var("performance_schema").upper() in ("OFF", "0")


def prepared_note(env: Env | None) -> str:
    """Performance Schema does not count a prepared statement executed over the binary
    protocol (MDEV-38103), so its statement tables can miss most of a workload. Tried on
    MariaDB 11.8: a prepared UPDATE added nothing to the digest table, the same UPDATE as
    text did."""
    if env is None or performance_schema_off(env):
        return ""
    executed, questions = env.num("Com_stmt_execute"), env.num("Questions")
    if not questions or executed < 0.05 * questions:
        return ""
    return (
        '<p class="caveat">' + f"{executed / questions:.0%} of the statements since the server "
        f"started ({human_count(executed)} of {human_count(questions)}) ran as prepared "
        "statements (" + code("Com_stmt_execute") + "). Performance Schema does not count a "
        "prepared statement executed over the binary protocol (MDEV-38103), so those are "
        "missing from its statement tables here, however often they ran; the slow log and the "
        "process list do see them. Many drivers prepare queries that have parameters; MariaDB "
        "Connector/Python does so for INSERT, UPDATE and DELETE.</p>")


def render_statement_loads(timeline: Timeline, names: dict[str, str], clock: str,
                           env: Env | None = None) -> str:
    """When each statement ran more often, or took longer, than it usually did."""
    section = statement_loads_html(timeline, names, clock)
    note = prepared_note(env)
    if not section or not note:
        return section
    head, _, rest = section.partition("</p>")
    return head + "</p>" + note + rest


def statement_loads_html(timeline: Timeline, names: dict[str, str], clock: str) -> str:
    if not timeline.loads:
        why = {
            "missing": "This collection has no per-minute statement totals: the collector that "
                       "made it is older than the sampling (added after Vibe DBA 1.1). So the "
                       "report cannot say which statements rose in a stretch; the timeline's last "
                       "column, from the process list, is the only clue, and it misses short "
                       "statements. Collect again with a current collector to see it.",
            "empty": "Performance Schema's statement totals came back empty, so the report cannot "
                     "say which statements rose in a stretch. Performance Schema is probably off "
                     "(it needs performance_schema=ON and a restart), or its digest table is "
                     "disabled. If the collector was refused them, the note under Sampled metrics says so.",
        }.get(timeline.loads_state)
        return f'<h3>Statements over time</h3><p class="lead">{why}</p>' if why else ""
    step = max(60, timeline.step)
    known = len({t for load in timeline.loads for t in load.calls})
    if known < 5:
        return (
            "<h3>Statements over time</h3>"
            '<p class="lead">Performance Schema\'s statement totals are sampled once a minute. '
            f"This window gave {known} interval{'s' if known != 1 else ''} to compare, and judging "
            "when a statement ran more often or slower than usual needs at least 5. Collect for "
            "longer to see it.</p>")
    keys = {statement_key(q): name for q, name in names.items()}
    rows, plain, unjudged = [], 0, 0
    busiest = timeline.loads[:LOADS_MAX]
    # A cheap statement that suddenly runs far more often matters too.
    others = [q for q in timeline.loads[LOADS_MAX:]
              if q.calls and sum(q.calls.values()) / len(q.calls) >= LOAD_CALLS_LEAST]
    for load in busiest + sorted(others, key=lambda q: -sum(q.calls.values()))[:10]:
        if len(load.calls) < 5:
            unjudged += 1
            continue
        steps = sorted(load.calls)
        usual_calls = statistics.median(load.calls.values())
        more = find_stretches({t: load.calls[t] for t in steps}, usual_calls, 1.5,
                              LOAD_CALLS_LEAST, step)
        means = {t: load.ms[t] / load.calls[t] for t in steps if load.calls[t] >= 1}
        usual_mean = statistics.median(means.values()) if means else 0.0
        slower = find_stretches(means, usual_mean, 3.0, 10.0, step)
        if not more and not slower:
            plain += 1
            continue
        rows.append([statement_cell(load.statement, keys), format_number(usual_calls),
                     stretches_text(more, clock, format_number, 5) if more else "–",
                     format_ms(usual_mean),
                     stretches_text(slower, clock, format_ms, 5) if slower else "–"])
    if not rows:
        return (
            "<h3>Statements over time</h3>"
            '<p class="lead">From Performance Schema\'s totals for the statements that took the '
            "most time, sampled once a minute. None of them ran at least 1.5 times as often as "
            "usual, or 3 times slower, at any point in the window"
            + (f"; {unjudged} were in the list too seldom to judge" if unjudged else "")
            + ".</p>")
    return (
        "<h3>Statements over time</h3>"
        '<p class="lead">From Performance Schema\'s totals for the statements that took the most '
        "time, sampled once a minute. Unlike the process list they count every call, however "
        "short. Figures are per minute"
        + (f", averaged over each {step_text(step)}" if step > 60 else "")
        + ". More calls is when a statement ran at least 1.5 times as often as usual (its median) "
        "and at least 10 more a minute: the application asked for more. Slower is when its mean "
        "was at least 3 times its usual: the same work took longer. In brackets, the highest minute and when it was. A "
        "statement that was outside the sampled list at times is judged only where it was in it."
        + (f" {plain} other statement{'s' if plain > 1 else ''} showed neither." if plain else "")
        + (f" {unjudged} were in the list too seldom to judge." if unjudged else "")
        + "</p>"
        + table_html(["Statement", "Usual calls/min", "More calls", "Usual mean", "Slower"], rows))


def render_account_sessions(timeline: Timeline, clock: str) -> str:
    """Who held the connections, idle ones included: what a full max_connections needs."""
    if not timeline.accounts or not timeline.process_samples:
        return ""
    rows = []
    for account, samples in sorted(timeline.accounts.items(),
                                   key=lambda a: -max(n for _, n, _ in a[1])):
        counts = [n for _, n, _ in samples] + [0] * (timeline.process_samples - len(samples))
        when, most, idle = max(samples, key=lambda x: x[1])
        rows.append([html.escape(account), format_number(statistics.median(counts)) if
                     statistics.median(counts) % 1 else human_count(statistics.median(counts)),
                     human_count(most), human_count(idle), when.strftime(clock),
                     f"{len(samples)} of {timeline.process_samples}"])
    more = len(rows) - 15
    return (
        "<h3>Sessions by account</h3>"
        '<p class="lead">From the same process list samples, idle sessions included: which account '
        "and host held the connections, and how many of them were doing nothing.</p>"
        + table_html(["Account", "Usual sessions", "Most at once", "Idle of those", "When",
                      "Seen in samples"], rows[:15])
        + (f'<p class="lead">{more} more accounts, with fewer sessions, are not listed.</p>'
           if more > 0 else ""))


def render_timeline(window: Window, env: Env | None = None) -> str:
    """The window step by step, so a spike has a time and company, in the HTML and in
    the text report alike: the charts' shapes do not survive as text."""
    timeline = window.timeline
    if timeline is None:
        return ""
    times = sorted(timeline.rows)
    days = times[0].date() != times[-1].date()
    clock = ("%m-%d " if days else "") + ("%H:%M" if timeline.step >= 60 else "%H:%M:%S")
    moment_clock = ("%m-%d " if days else "") + "%H:%M:%S"
    names = statement_names(timeline)
    shapes = statements_by_sessions(timeline)
    counter = step_value

    def mean_max(values: list[float]) -> str:
        return f"{format_number(sum(values) / len(values))} ({human_count(max(values))})"

    def caught(row: TimelineRow) -> str:
        parts = [f"{names[q]} ×{row.running[q]}" for q in shapes if q in names and q in row.running]
        # The most at once in one sample: adding up each statement's peak would count
        # sessions from different samples together.
        other = max((sum(n for q, n in sample.items() if q not in names)
                     for sample in row.running_samples), default=0)
        if other:
            parts.append(f"other ×{other}")
        text = ", ".join(parts)
        if row.waiting:
            text += ("; " if text else "") + ", ".join(
                f"{state} ×{n}" for state, n in sorted(row.waiting.items(), key=lambda w: -w[1]))
        if row.restarted:
            text = "server restarted" + ("; " if text else "") + text
        if row.spread:
            text = "status samples missing: counts spread evenly" + ("; " if text else "") + text
        return html.escape(text)

    def gauge_cell(key: str, show):
        return lambda row: show(row.gauges[key]) if row.gauges.get(key) else None

    def counter_cell(key: str):
        show = format_number if TIMELINE_MODES[key] == "rate" else step_count
        return lambda row: None if counter(row, key) is None else show(counter(row, key))

    def counter_used(key: str) -> bool:
        return any(counter(row, key) for row in timeline.rows.values())

    def gauge_used(key: str) -> bool:
        return any(v for row in timeline.rows.values() for v in row.gauges.get(key, []))

    peak_percent = lambda values: f"{max(values):.0f}%"
    noted = any(row.running or row.waiting or row.restarted for row in timeline.rows.values())
    # Header, name in the "stayed at zero" sentence, whether it has anything, cell.
    columns = [
        ("Statements/s", "statements", counter_used("statements"), counter_cell("statements")),
        ("Selects/s", "SELECT statements", counter_used("selects"), counter_cell("selects")),
        ("Writes/s", "write statements", counter_used("writes"), counter_cell("writes")),
        ("Running", "running sessions", gauge_used("running"), gauge_cell("running", mean_max)),
        ("Connected", "connected sessions", gauge_used("connected"),
         gauge_cell("connected", lambda values: human_count(max(values)))),
        ("Slow", "slow queries", counter_used("slow"), counter_cell("slow")),
        ("Index rows/s", "rows read through an index", counter_used("index_rows"),
         counter_cell("index_rows")),
        ("Scan rows/s", "rows read by scans", counter_used("scan_rows"), counter_cell("scan_rows")),
        ("Disk reads/s", "buffer pool reads from disk", counter_used("disk_reads"),
         counter_cell("disk_reads")),
        ("Lock waits", "row lock waits", counter_used("lock_waits"), counter_cell("lock_waits")),
        ("Deadlocks", "deadlocks", counter_used("deadlocks"), counter_cell("deadlocks")),
        ("Refused", "connections refused at max_connections", counter_used("refused"),
         counter_cell("refused")),
        ("Other failed connects", "other failed connection attempts", counter_used("aborted"),
         counter_cell("aborted")),
        ("Checkpoint age", "checkpoint age", gauge_used("checkpoint"),
         gauge_cell("checkpoint", peak_percent)),
        ("CPU", "CPU use", gauge_used("cpu"),
         gauge_cell("cpu", lambda values: f"{sum(values) / len(values):.0f}%")),
        ("Oldest transaction", "age of the oldest transaction", gauge_used("oldest_trx"),
         gauge_cell("oldest_trx", lambda values: f"{human_count(max(values))} s")),
        ("History list", "history list length",
         any(v >= HISTORY_WORTH_SHOWING for row in timeline.rows.values()
             for v in row.gauges.get("history", [])),
         gauge_cell("history", lambda values: format_number(max(values)))),
    ]
    used = [c for c in columns if c[2]]
    noted = noted or any(row.spread for row in timeline.rows.values())
    sampled = {"statements": "statements", "writes": "write statements", "slow": "slow queries",
               "lock_waits": "row lock waits", "deadlocks": "deadlocks",
               "refused": "connections refused at max_connections",
               "aborted": "other failed connection attempts"}
    if any(d.time and window.start and d.time >= window.start for d in window.deadlocks):
        del sampled["deadlocks"]    # a counter that stayed at zero all the same (MariaDB 10.5)
    zero = [text for key, text in sampled.items() if not counter_used(key)
            and any(key in row.counters for row in timeline.rows.values())]

    rows = []
    for moment in times:
        row = timeline.rows[moment]
        cells = [cell(row) for _, _, _, cell in used]
        rows.append([moment.strftime(clock)] + [c if c is not None else "–" for c in cells]
                    + ([caught(row)] if noted else []))

    duration = window.duration_s
    own = window.collector_statements / duration if duration and duration > 0 else 0.0
    lead = (
        f"One row per {step_text(timeline.step)}, named by when it starts and built from every "
        "sample. Figures per second are averages over the row; slow queries, lock waits, deadlocks "
        "and failed connections are counts. Running is the average with the highest in brackets. "
        "Connected, checkpoint age (as a share of the most InnoDB allows), oldest transaction and "
        "history list are the highest seen."
        + (f" The collector's own sampling is included: about {format_number(own)} statements/s "
           "and one running session." if own else "")
        + (" Other failed connects can include clients refused at max_connections: MariaDB does "
           "not count all of those as refused." if counter_used("aborted") else "")
        + (" Stayed at zero, so not shown: " + ", ".join(zero) + "." if zero else "")
        + ("" if timeline.exact else " These samples carry no time of their own, so the times are "
           "approximate.")
        + ("" if timeline.cpu_exact else " CPU comes from a tool that prints no time, so its "
           "samples are spread evenly over the window and its times are approximate."))
    samples = ("once" if timeline.process_samples == 1 else f"{timeline.process_samples} times")
    if timeline.process_samples and not timeline.sessions_seen:
        lead += (f" The process list, sampled {samples}, showed no session but the collector's "
                 "own. Without the PROCESS privilege an account sees only its own sessions.")
    elif timeline.process_samples and not timeline.statements:
        lead += f" The process list, sampled {samples}, caught no statement running."
    elif timeline.process_samples:
        lead += (
            f" The last column is what the process list showed, sampled {samples}: statement and "
            "number of sessions, numbered in the table below. It sees what is "
            "running at that instant, so it misses short statements, and a statement missing from "
            "a row may still have run.")
    result = (
        render_standouts(timeline, clock)
        + f'<h3>Timeline</h3><p class="lead">{html.escape(lead)}</p><div class="dense">'
        + table_html(["Time"] + [c[0] for c in used]
                     + (["Caught running"] if noted else []), rows) + "</div>")

    if timeline.statements:
        seen_rows = []
        for shape in shapes[:TIMELINE_STATEMENTS]:
            seen = timeline.statements[shape]
            first, last = seen.first.strftime(moment_clock), seen.last.strftime(moment_clock)
            seen_rows.append([
                names[shape], code(short_statement(shape)), html.escape(", ".join(sorted(seen.accounts))),
                f"{seen.samples} of {timeline.process_samples}", human_count(seen.most_at_once),
                f"{human_count(seen.longest)} s", first if first == last else f"{first} – {last}"])
        more = len(shapes) - len(seen_rows)
        result += (
            "<h3>Statements caught running</h3>"
            '<p class="lead">From the process list samples, literal values replaced by ?. The '
            "collector's own statements and idle sessions are left out."
            + (f" {more} more kinds of statement are counted as other." if more else "") + "</p>"
            + table_html(["", "Statement", "Account", "Samples", "Most sessions at once",
                          "Longest running", "First and last seen"], seen_rows))
    result += render_statement_loads(timeline, names, clock, env)
    result += render_table_loads(timeline, clock)
    result += render_account_sessions(timeline, moment_clock)

    if timeline.open_transactions:
        rows = []
        for t in timeline.open_transactions[:15]:
            doing = []
            for what, count in sorted(t.doing.items(), key=lambda d: -d[1]):
                label = what if what == "idle" else (
                    names.get(what) or code(short_statement(what)))
                doing.append(f"{label} in {count}")
            rows.append([
                t.started.strftime(moment_clock), html.escape(t.account or "?"), html.escape(t.thread),
                f"{human_count(t.seconds)} s", human_count(t.samples), human_count(t.row_locks),
                human_count(t.undo_entries), ", ".join(doing) or (
                    "not in the process list" if t.looked else "no process list sample near it")])
        result += (
            "<h3>Transactions held open</h3>"
            f'<p class="lead">Open for {OPEN_TRANSACTION_S} seconds or more in any of '
            f"{timeline.transaction_samples} InnoDB status samples. The duration is the longest "
            "seen: the transaction may have stayed open until just before the next sample. The last "
            "column is what its session was doing in the process list samples; idle means the "
            "application had the transaction open and sent nothing.</p>"
            + table_html(["Started", "Account", "Thread", "Open at least", "Samples", "Row locks",
                          "Rows changed (undo entries)", "Session was"], rows)
            + (f'<p class="lead">{len(timeline.open_transactions) - 15} more, shorter ones are '
               "not listed.</p>" if len(timeline.open_transactions) > 15 else ""))
    result += render_lock_waits(timeline, names, moment_clock, env)
    return result


def render_lock_waits(timeline: Timeline, names: dict[str, str], clock: str,
                      env: Env | None) -> str:
    """What the sessions InnoDB caught waiting were waiting for, grouped by lock and
    statement, with the transactions that held row locks at the time."""
    if not timeline.lock_waits:
        return ""
    groups: dict[tuple[str, str], list[LockWait]] = {}
    for wait in timeline.lock_waits:
        groups.setdefault((wait.lock, wait.statement), []).append(wait)
    rows = []
    for (lock, statement), waits in sorted(groups.items(), key=lambda g: -len(g[1]))[:15]:
        first, last = waits[0].moment, waits[-1].moment
        per_sample: dict[datetime, int] = {}
        for wait in waits:
            per_sample[wait.moment] = per_sample.get(wait.moment, 0) + 1
        waiting = {wait.thread for wait in waits}
        holders = [f"thread {t.thread} ({t.account or '?'}, {human_count(t.row_locks)} row "
                   f"lock{'s' if t.row_locks != 1 else ''})"
                   for t in timeline.open_transactions
                   if t.row_locks and t.thread not in waiting
                   and t.started <= last and t.last_seen >= first][:3]
        when = first.strftime(clock) + ("" if first == last else f" – {last.strftime(clock)}")
        rows.append([html.escape(lock), names.get(statement) or code(short_statement(statement)),
                     human_count(len(waits)), human_count(len(per_sample)),
                     human_count(max(per_sample.values())),
                     f"{max(w.seconds for w in waits):.1f} s", when,
                     html.escape("; ".join(holders)) or "none seen"])
    timeout = env.var("innodb_lock_wait_timeout", "") if env else ""
    shown = env.var("innodb_status_output_locks", "") if env else ""
    lead = (
        "Sessions InnoDB showed waiting for a lock in its status samples, taken once a minute, "
        "and the table and index they waited on. A sample catches only the waits going on at "
        "that moment"
        + (f", each of which lasts at most {code('innodb_lock_wait_timeout')} ({html.escape(timeout)} s "
           "here, unless the session set less)" if timeout else "")
        + "; <em>Row lock waits</em> in the timeline counts them all. InnoDB does not say who "
        f"holds the lock unless {code('innodb_status_output_locks')} is ON"
        + (f" (it is {html.escape(shown)} here)" if shown else "")
        + ". The last column lists transactions that were open at the same time and held row "
        "locks, from <em>Transactions held open</em>: likely holders, not proven ones.")
    return ("<h3>Lock waits caught</h3>"
            f'<p class="lead">{lead}</p>'
            + table_html(["Waiting for", "Statement", "Sessions caught", "Samples",
                          "Most at once", "Longest wait so far", "First and last seen",
                          "Open with row locks then"], rows))


def render_query_indicators(env: Env, charts_html: str, window: Window,
                            charts: list[Chart]) -> str:
    uptime = max(env.num("Uptime"), 1)
    tmp = env.num("Created_tmp_tables")
    tmp_disk = env.num("Created_tmp_disk_tables")
    # The collector's own sampling writes temporary tables too: SHOW GLOBAL STATUS
    # one on disk per call. Performance Schema says how many; take them out.
    own = [r for r in env.table("pfs_tmp_to_disk") if is_collector_sample(r.get("statement", ""))]
    own_disk = min(tmp_disk, sum(number(r.get("sum_created_tmp_disk_tables")) for r in own))
    own_all = min(tmp, sum(number(r.get("sum_created_tmp_tables")) for r in own))
    tmp_disk_text = f"{human_count(tmp_disk)} ({pct(tmp_disk, tmp)} of all temp tables)"
    if own_disk:
        tmp_disk_text += (
            f"; {human_count(own_disk)} of them are the collector's own sampling. Without it, "
            f"{human_count(tmp_disk - own_disk)} ({pct(tmp_disk - own_disk, tmp - own_all)})")
    limits = (f" Here {code('tmp_table_size')} is "
              f"{html.escape(human_bytes(env.num('tmp_table_size', 'variables')))} and "
              f"{code('max_heap_table_size')} "
              f"{html.escape(human_bytes(env.num('max_heap_table_size', 'variables')))}; "
              "the smaller applies."
              if env.var("tmp_table_size") and env.var("max_heap_table_size") else "")
    counters = [
        ["Questions", human_count(env.num("Questions")), f"{env.num('Questions')/uptime:.4f}/s",
         "Statements received since the last restart"],
        ["Slow queries", human_count(env.num("Slow_queries")), f"{env.num('Slow_queries')/uptime:.4f}/s",
         "Statements exceeding long_query_time"],
        [code("Select_scan"), human_count(env.num("Select_scan")), f"{env.num('Select_scan')/uptime:.4f}/s",
         "Joins that did a full scan of the first table"],
        [code("Select_full_join"), human_count(env.num("Select_full_join")), f"{env.num('Select_full_join')/uptime:.4f}/s",
         "Joins with no usable index — usually a missing index"],
        [code("Sort_merge_passes"), human_count(env.num("Sort_merge_passes")), f"{env.num('Sort_merge_passes')/uptime:.4f}/s",
         "Sorts that spilled to disk; raising sort_buffer_size may help"],
        [code("Created_tmp_tables"), human_count(tmp), f"{tmp/uptime:.4f}/s",
         "Temporary tables built in memory"],
        [code("Created_tmp_disk_tables"), tmp_disk_text, f"{(tmp_disk - own_disk)/uptime:.4f}/s",
         "Temporary tables written to disk. A larger " + code("tmp_table_size") + " and "
         + code("max_heap_table_size") + " keeps in memory those that outgrew the limit; "
         "ones with TEXT or BLOB columns go to disk at any size." + limits],
    ]
    slow_log = [
        [code("slow_query_log"), html.escape(env.var("slow_query_log", "?")),
         "Whether slow statements are recorded at all"],
        [code("long_query_time"), html.escape(env.var("long_query_time", "?")) + " seconds",
         "Threshold above which a statement is logged as slow"],
        [code("log_queries_not_using_indexes"), html.escape(env.var("log_queries_not_using_indexes", "?")),
         "Whether unindexed statements are logged regardless of duration"],
    ]

    caveat = (
        '<p class="caveat">The counters above are cumulative since the last restart '
        f'({html.escape(human_uptime(env.num("Uptime")))}). They describe the whole life of the '
        "server, not the present. Only the sampled charts below describe behaviour during the "
        "collection window." + recent_start_caveat(env, window) + "</p>"
    )

    pfs = env.var("performance_schema", "OFF")
    if pfs.upper() in ("ON", "1"):
        digest_html = render_digests(env, window)
    else:
        digest_html = (
            '<p class="unavailable"><strong>Unavailable.</strong> Performance Schema is OFF, so '
            "there is no statement-level profiling: which query patterns consume the most time, "
            "which indexes are used, and which tables generate the most I/O are all invisible. "
            "Enable it with " + code("performance_schema = ON") + " in the configuration file and "
            "restart. Overhead is modest.</p>"
        )

    return (
        "<h3>Global counters</h3>" + caveat
        + table_html(["Metric", "Total", "Rate (lifetime)", "What it means"], counters)
        + "<h3>Sampled metrics</h3>" + window_quality_note(window, env)
        + collector_errors_note(window) + window_activity_note(window, env, charts) + render_timeline(window, env)
        + ("<h3>Charts</h3>" if charts_html and window.timeline else "")
        + (charts_html or '<p class="none">No sampled metrics were provided.</p>')
        + "<h3>Slow query log</h3>"
        + table_html(["Setting", "Value", "What it means"], slow_log)
        + render_slow_log(env, window)
        + digest_html
    )


def number(value: str | None) -> float:
    try:
        return float(value or 0)
    except ValueError:
        return 0.0


# Longer statements are cut in the tables and given in full in an appendix.
STATEMENT_CHARS = 220


def short_statement(text: str, limit: int = STATEMENT_CHARS) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + " …"


# The lengths the collector cuts statements to: Performance Schema's text at 120 and
# 300 characters, the slow log summary's at 400.
STATEMENT_CUTS = (120, 300, 400)
CUT = "…"


def statement_key(text: str) -> str:
    """What is left of a statement when the sources' ways of writing it are removed:
    Performance Schema quotes names, spaces everything out and renames some words.
    Ends in … when the text was cut short, and only then may it match a longer one."""
    cut = len(text) in STATEMENT_CUTS or text.rstrip().endswith("...")
    if text.rstrip().endswith("..."):
        text = text.rstrip()[:-3]
    key = re.sub(r"[`\s]", "", text).lower()
    for written, plain in (("varcharacter", "varchar"), ("system_user", "user")):
        key = key.replace(written, plain)
    key = re.sub(r"\((?:\?\+|\?,\.\.\.|\.\.\.|\?(?:,\?)+)\)", "(?)", key)
    return key + CUT if cut else key


def same_statement(a: str, b: str) -> bool:
    """Whether two keys are one statement, when either may have been cut short."""
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    return (short.endswith(CUT) and len(short) >= 80
            and long.rstrip(CUT).startswith(short[:-1]))


def match_statement(key: str, candidates: dict[str, str]) -> str | None:
    """The one candidate {key: name} that is this statement; None if none or several."""
    if key in candidates:
        return candidates[key]
    found = {name for other, name in candidates.items() if same_statement(key, other)}
    return found.pop() if len(found) == 1 else None


def seen_text(first: str, last: str, window_day: str = "") -> str:
    """'15:31:28 – 16:21:19', with the date only where it is not the window's."""
    first, last = first.partition(".")[0], last.partition(".")[0]
    # Only when both are on that day: "2026-11-06 01:00 – 08:00" would read as one night.
    if window_day and all(not t or t.startswith(window_day) for t in (first, last)):
        first, last = first[11:], last[11:]
    return first if first == last or not last else f"{first} – {last}" if first else last


def window_day(window: Window | None) -> str:
    if window and window.start and window.stop and window.start.date() == window.stop.date():
        return window.start.strftime("%Y-%m-%d")
    return ""


def format_ms(ms: float) -> str:
    if ms >= 1000:
        return f"{ms / 1000:,.1f} s"
    return f"{format_number(ms)} ms"


# The metrics collector's own once-a-second and once-a-minute samples, as
# Performance Schema digests them. Worth labelling: on a quiet server they rank
# high, and SHOW GLOBAL STATUS writes a temporary table to disk on every call.
COLLECTOR_SAMPLES = (
    "SHOW GLOBAL STATUS", "SHOW ENGINE INNODB STATUS", "SHOW FULL PROCESSLIST",
    "SHOW SLAVE STATUS", "SHOW ALL SLAVES STATUS",
    "SELECT NAME , `subsystem` , `count` , `enabled` FROM `information_schema` . `INNODB_METRICS`",
    "SELECT `digest` , SCHEMA_NAME , `SUBSTR` ( `digest_text`", "SELECT digest, schema_name, SUBSTR(digest_text",
)


def collector_key(statement: str) -> str:
    return statement_key(statement).rstrip(CUT).replace("substring(", "substr(")


COLLECTOR_KEYS = tuple(collector_key(s) for s in COLLECTOR_SAMPLES)


def is_collector_sample(statement: str) -> bool:
    head = statement.lstrip()[:6].upper()
    return head.startswith(("SHOW", "SELECT")) and collector_key(statement).startswith(COLLECTOR_KEYS)


# A derived table or CTE is read by a scan of its temporary result, which sets
# Performance Schema's no-index flag even when every base table used an index.
DERIVED_TABLE = re.compile(r"^\s*WITH\b|\b(?:FROM|JOIN)\s*\(\s*SELECT\b", re.IGNORECASE)

# Below this many rows examined per call, a missing index costs little.
NO_INDEX_MIN_ROWS = 1000


def no_index_note(statement: str, no_index: float, calls: float, examined_per_call: float) -> str:
    if not no_index or examined_per_call < NO_INDEX_MIN_ROWS:
        return ""
    share = pct(no_index, calls, 0)
    if DERIVED_TABLE.search(statement):
        return (f"no-index flag in {share} of calls, which the scan of a derived table or CTE "
                "sets by itself: judge by rows examined")
    return f"no index used in {share} of calls"


@dataclass
class TwoSpeeds:
    """A statement whose slow calls and quick calls are far apart."""
    statement: str
    slow_calls: int
    slow_ms: float
    slow_rows: float
    quick_calls: int
    # None when the two sources' totals are too close to tell what the quick calls took.
    quick_ms: float | None
    quick_rows: float
    first: str
    last: str

    @property
    def rows_ratio(self) -> float:
        return self.slow_rows / max(self.quick_rows, 1.0)

    @property
    def reads_more(self) -> bool:
        return self.rows_ratio >= 10 and self.slow_rows >= 1000


def two_speeds(env: Env) -> list[TwoSpeeds]:
    """Statements with two very different speeds, found by taking the slow log's calls
    out of Performance Schema's totals. The mean of the two describes neither."""
    meta = key_values(env.text("slow_log_meta"))
    start = server_start(env)
    if start is None or meta.get("bytes_read") != meta.get("file_size"):
        return []
    # A log that keeps one slow call in N leaves slow calls among the others.
    if number(env.var("log_slow_rate_limit")) > 1:
        return []
    slow_rows = env.table("slow_log_summary")
    candidates: dict[str, str] = {}
    for i, r in enumerate(slow_rows):
        candidates[statement_key(r.get("statement", ""))] = str(i)
    found = []
    digests = {r.get("statement", ""): r for name in
               ("pfs_statements_by_time", "pfs_statements_by_rows_examined")
               for r in env.table(name)}
    for statement, digest in digests.items():
        index = match_statement(statement_key(statement), candidates)
        if index is None:
            continue
        slow = slow_rows[int(index)]
        first = parse_timestamp(slow.get("first_seen", "").partition(".")[0])
        counted_from = parse_timestamp(digest.get("first_seen", "").partition(".")[0])
        # The log may reach back before the restart, or before the digests were last
        # emptied; then it holds calls the totals do not. The log has when a call started,
        # Performance Schema when the first call ended, so allow for the call's length.
        if (slow.get("schema", "") != digest.get("schema_name", "") or first is None
                or first < start or (counted_from is not None and first + timedelta_seconds(
                    number(slow.get("max_s")) + 1) < counted_from)):
            continue
        calls, count = number(digest.get("count_star")), number(slow.get("count"))
        quick = calls - count
        if count < 3 or quick < 3:
            continue
        # The slow log and Performance Schema time a call slightly differently. When the slow
        # log's total is the larger, nothing is left to measure the quick calls by, and only
        # the limit is known: each quick call was under it.
        left_s = number(digest.get("total_s")) - number(slow.get("total_s"))
        quick_ms = left_s * 1000 / quick if left_s > 0 else None
        quick_rows = max(0.0, number(digest.get("sum_rows_examined"))
                         - number(slow.get("avg_rows_examined")) * count) / quick
        slow_ms = number(slow.get("avg_s")) * 1000
        bound_ms = quick_ms if quick_ms is not None else number(env.var("long_query_time")) * 1000
        if bound_ms and slow_ms >= 20 * bound_ms:
            found.append(TwoSpeeds(statement, int(count), slow_ms,
                                   number(slow.get("avg_rows_examined")), int(quick), quick_ms,
                                   quick_rows, slow.get("first_seen", ""), slow.get("last_seen", "")))
    return sorted(found, key=lambda t: -t.slow_calls * t.slow_ms)


def render_two_speeds(env: Env, names: dict[str, str], day: str) -> str:
    found = two_speeds(env)
    if not found:
        return ""
    limit = f"{number(env.var('long_query_time')):g}"
    rows = [[statement_cell(t.statement, names),
             f"{human_count(t.slow_calls)} of {human_count(t.slow_calls + t.quick_calls)}",
             format_ms(t.slow_ms), format_number(t.slow_rows),
             format_ms(t.quick_ms) if t.quick_ms is not None else
             f"under {limit} s each (too little time left over to measure)",
             # Two sources that round differently: a small remainder can come out below zero.
             format_number(t.quick_rows) if t.quick_rows else "few",
             html.escape(seen_text(t.first, t.last, day)),
             ("The slow calls read far more rows: another execution plan, or values that match far more"
              if t.reads_more else
              f"The slow calls read {t.rows_ratio:.1f} times the rows, which explains only part "
              "of the time: some of it was spent waiting" if t.rows_ratio >= 2 else
              "The slow calls read no more rows: they waited, for a lock or for their turn")]
            for t in found]
    logged = f"over {limit} s"
    if env.var("log_queries_not_using_indexes").upper() == "ON":
        logged += ", or using no index"
    examined = number(env.var("log_slow_min_examined_row_limit") or env.var("min_examined_row_limit"))
    caveat = ""
    if examined:
        logged += f", and examining at least {human_count(examined)} rows"
        caveat = " Slow calls that examined fewer rows are among the others."
    if env.var("log_slow_filter") and "full_scan" not in env.var("log_slow_filter"):
        caveat += (" The log's filter (log_slow_filter) leaves some kinds of slow call out; "
                   "those are among the others too.")
    return (
        "<h3>Statements with two speeds</h3>"
        f'<p class="lead">The calls in the slow log ({html.escape(logged)}) against all the others, '
        "which are Performance Schema's totals without them. The mean in the tables around this "
        "one describes neither group. First and last are when a slow call started. A statement "
        "whose calls were nearly all slow, or nearly all quick, is not here: it has one speed."
        + html.escape(caveat) + "</p>"
        + table_html(["Statement", "Slow calls", "Mean, slow", "Rows examined, slow", "Mean, others",
                      "Rows examined, others", "Slow first and last", "What differs"], rows))


def statement_cell(statement: str, names: dict[str, str]) -> str:
    """The statement, with the number it has in the timeline if it was caught there."""
    name = match_statement(statement_key(statement), names)
    return (f"{name} " if name else "") + code(short_statement(statement))


def digest_table(rows: list[dict[str, str]], cron: dict[str, CronJob] | None = None,
                 names: dict[str, str] | None = None, day: str = "") -> str:
    """Statement digests with time, rows examined against rows sent, and what went wrong."""
    out = []
    for r in rows:
        calls = number(r.get("count_star"))
        if not calls:
            continue
        notes = []
        statement = r.get("statement", "")
        if is_collector_sample(statement):
            notes.append("the metrics collector's own sampling")
        job = (cron or {}).get(statement)
        if job:
            notes.append(f"runs on the schedule of cron job {job.source} ({job.schedule})")
        note = no_index_note(statement, number(r.get("sum_no_index_used")), calls,
                             number(r.get("sum_rows_examined")) / calls)
        if note:
            notes.append(note)
        no_good = number(r.get("sum_no_good_index_used"))
        if no_good:
            notes.append(f"no good index in {pct(no_good, calls, 0)}")
        tmp_disk = number(r.get("sum_created_tmp_disk_tables"))
        if tmp_disk:
            notes.append(f"{human_count(tmp_disk)} temporary tables on disk")
        merges = number(r.get("sum_sort_merge_passes"))
        if merges:
            notes.append(f"{human_count(merges)} sort merge passes")
        errors = number(r.get("sum_errors"))
        if errors:
            notes.append(f"{human_count(errors)} errors")
        affected = number(r.get("sum_rows_affected"))
        if affected:
            notes.append(f"{format_number(affected / calls)} rows changed per call")
        longest = pfs_max_ms(r)
        if longest is None:
            notes.append("Max not shown: Performance Schema's timer wrapped for one call and "
                         "recorded 18,446,744 s (2^64 picoseconds), which is not a real time")
        out.append([
            html.escape(r.get("schema_name", "")), statement_cell(statement, names or {}),
            human_count(calls), f"{number(r.get('total_s')):,.1f} s",
            format_ms(number(r.get("avg_ms"))), format_ms(longest) if longest is not None else "–",
            format_number(number(r.get("sum_rows_examined")) / calls),
            format_number(number(r.get("sum_rows_sent")) / calls),
            html.escape(seen_text(r.get("first_seen", ""), r.get("last_seen", ""), day)),
            html.escape("; ".join(notes))])
    return table_html(["Schema", "Statement", "Calls", "Total time", "Mean", "Max",
                       "Rows examined / call", "Rows sent / call", "First and last seen", "Notes"], out,
                      "Performance Schema recorded no statements.")


def render_digests(env: Env, window: Window) -> str:
    names = {statement_key(q): name for q, name in statement_names(window.timeline).items()}
    day = window_day(window)
    uptime = html.escape(human_uptime(env.num("Uptime")))
    tmp_rows = [[html.escape(r.get("schema_name", "")), code(r.get("statement", "")),
                 human_count(number(r.get("count_star"))),
                 human_count(number(r.get("sum_created_tmp_disk_tables")))]
                for r in env.table("pfs_tmp_to_disk")[:10]]
    tmp_html = table_html(
        ["Schema", "Statement", "Executions", "Temp tables to disk"], tmp_rows,
        none_found(env, "pfs_tmp_to_disk",
                   "Performance Schema reported no statements using temporary tables."))
    if any(r.get("statement", "").startswith("SHOW GLOBAL STATUS")
           and number(r.get("sum_created_tmp_disk_tables"))
           for r in env.table("pfs_tmp_to_disk")):
        tmp_html += (
            '<p class="caveat">' + code("SHOW GLOBAL STATUS") + " is the metrics collector sampling "
            "once a second, and each call writes a temporary table to disk. About one "
            + code("Created_tmp_disk_tables") + " per second in the charts is the collector's own.</p>")
    if "pfs_statements_by_time" in env.errors:
        return ("<h3>Statements by total time</h3>"
                + table_html([], [], none_found(env, "pfs_statements_by_time", ""))
                + "<h3>Statements creating temporary tables on disk</h3>" + tmp_html)
    if not env.checked("pfs_statements_by_time"):
        return (
            "<h3>Statements creating temporary tables on disk</h3>"
            '<p class="caveat">This collection ranks statements only by temporary tables on disk. '
            "Newer collectors also rank them by total time and by rows examined, which is where "
            "slow statements show.</p>" + tmp_html)

    by_time = env.table("pfs_statements_by_time")
    cron = cron_digests(env)
    shown = {r.get("statement", "") for r in by_time[:15]}
    by_rows = [r for r in env.table("pfs_statements_by_rows_examined")
               if r.get("statement", "") not in shown and number(r.get("sum_rows_examined"))][:8]
    lead = (
        '<p class="lead">Cumulative since the server started (' + uptime + ") or since the digest "
        "table was last truncated, so not limited to the metrics window. Rows examined far above "
        "rows sent means rows read and thrown away: usually a missing index or a scan."
        + (" S1, S2 and so on are the statements caught running, as numbered in the timeline."
           if names else "")
        + (" Performance Schema rewrites some words in its statement text: a column named user "
           "shows as SYSTEM_USER, and VARCHAR as VARCHARACTER."
           if any(w in r.get("statement", "") for r in by_time[:15] + by_rows
                  for w in ("SYSTEM_USER", "VARCHARACTER")) else "") + "</p>")
    return (
        "<h3>Statements by total time</h3>" + lead + prepared_note(env)
        + digest_table(by_time[:15], cron, names, day)
        + render_two_speeds(env, names, day)
        + ("<h3>Statements examining the most rows</h3>"
           '<p class="lead">Not in the list above, but reading the most rows.</p>'
           + digest_table(by_rows, cron, names, day) if by_rows else "")
        + "<h3>Statements creating temporary tables on disk</h3>" + tmp_html)


def key_values(text: str) -> dict[str, str]:
    values = {}
    for line in text.splitlines():
        key, found, value = line.partition("\t")
        if found:
            values[key] = value
    return values


def render_slow_log(env: Env, window: Window) -> str:
    """The slow log summarised by statement shape, when the collector could read it."""
    meta = key_values(env.text("slow_log_meta"))
    slow = env.num("Slow_queries")
    if not meta:
        if not slow:
            return ""
        return ('<p class="caveat">' + human_count(slow) + " slow queries were counted since the "
                "last restart, but this collection holds no summary of the slow log. Newer "
                "collectors summarise it when it is readable.</p>")
    if not env.checked("slow_log_summary"):
        output = meta.get("log_output", "")
        if meta.get("error"):
            why = meta["error"]
        elif "FILE" not in output and "TABLE" not in output:
            why = f"log_output is {output or 'empty'}, so slow statements are written nowhere."
        else:
            why = "It could not be read."
        if meta.get("slow_query_log", "").upper() in ("OFF", "0") and not slow:
            return ""
        return ('<p class="unavailable"><strong>Slow log not summarised.</strong> '
                + html.escape(why[:300]) + "</p>")
    names = {statement_key(q): name for q, name in statement_names(window.timeline).items()}
    day = window_day(window)
    rows = [[html.escape(r.get("schema", "")), statement_cell(r.get("statement", ""), names),
             human_count(number(r.get("count"))), f"{number(r.get('total_s')):,.1f} s",
             f"{number(r.get('avg_s')):.2f} s", f"{number(r.get('max_s')):.2f} s",
             f"{format_number(number(r.get('avg_rows_examined')))} / "
             f"{format_number(number(r.get('max_rows_examined')))}",
             format_number(number(r.get("avg_rows_sent"))),
             html.escape(seen_text(r.get("first_seen", ""), r.get("last_seen", ""), day))]
            for r in env.table("slow_log_summary")]
    source = meta.get("source", "")
    partial = ""
    if meta.get("bytes_read") and meta.get("file_size") and meta["bytes_read"] != meta["file_size"]:
        partial = (f" Only the last {human_bytes(number(meta['bytes_read']))} of the "
                   f"{human_bytes(number(meta['file_size']))} file were read.")
    lead = (
        f'<p class="lead">{human_count(number(meta.get("entries")))} entries in '
        f"{code(source)}"
        + (f" ({human_bytes(number(meta['file_size']))})" if number(meta.get("file_size")) else "")
        + (f", {html.escape(meta.get('first', ''))} to {html.escape(meta.get('last', ''))}"
           if meta.get("first") else "")
        + f", grouped by statement shape with literals replaced by {code('?')}, ranked by total "
        "time. First and last are when a slow call started, so a statement that only ran in one "
        "stretch shows when that was. The log keeps every slow statement since it was created or "
        f"rotated, not only the metrics window.{partial}</p>")
    return (lead + table_html(
        ["Schema", "Statement", "Count", "Total", "Mean", "Max",
         "Rows examined (mean / max)", "Rows sent (mean)", "First and last"], rows,
        "The slow log holds no entries."))


def window_activity(charts: list[Chart]) -> dict[str, float] | None:
    """Mean and peak statement rate during the window, from the sampled Questions series."""
    for chart in charts:
        if not chart.title.startswith("MariaDB Query Traffic"):
            continue
        for name, values in chart.series.items():
            if name != "Questions":
                continue
            return chart.stats.get(name) or series_stats(values)
    return None


def window_activity_note(window: Window, env: Env, charts: list[Chart]) -> str:
    """Judge how busy the window was, so nobody reads an idle server as a healthy one.

    Duration is judged separately in window_quality_note. A ten-minute window that
    caught no work supports no workload conclusion, however long it ran.
    """
    activity = window_activity(charts)
    if activity is None:
        return ""
    # The collector's own sampling (SHOW GLOBAL STATUS and INNODB_METRICS every
    # second, more every minute) counts in Questions. Left in, it makes an idle
    # server look busy, so judge only what everything else sent. In any one
    # sample interval it adds at most one statement per stream.
    duration = window.duration_s
    own = window.collector_statements / duration if duration and duration > 0 else 0.0
    mean = max(0.0, activity["mean"] - own)
    peak = max(0.0, activity["max"] - window.collector_streams)
    own_note = (
        f" This leaves out the collector's own sampling, about {format_number(own)} "
        "statements/s, which still shows in the traffic, statement, temporary-table and "
        "row-access charts below."
        if own > 0 else ""
    )
    lifetime = ""
    uptime = env.num("Uptime") if env else 0.0
    questions = env.num("Questions") if env else 0.0
    if start_text(env, window):
        lifetime = (f" The server started at {html.escape(start_text(env, window))}, so its "
                    f"lifetime average covers only {html.escape(human_uptime(uptime))} and is no "
                    "guide to its usual state.")
    elif uptime > 0 and questions > 0:
        rate = questions / uptime
        if mean < 1.0 and rate < 1.0:
            # Both are idle; a ratio between two near-zero rates means nothing.
            comparison = "typical of"
        elif mean > rate * 1.5:
            comparison = "busier than"
        elif mean * 1.5 < rate:
            comparison = "quieter than"
        else:
            comparison = "typical of"
        lifetime = (
            f" The lifetime average is {format_number(rate)}/s, so this window was "
            f"{comparison} the server's usual state."
        )
    if mean < 1.0:
        return (
            f'<p class="caveat"><strong>Quiet window: {format_number(mean)} statements/s on '
            f"average, peaking at {format_number(peak)}/s.</strong> Almost nothing ran while this "
            "was collected, so the charts cannot support a workload conclusion and the absence of "
            "problems here is not evidence that there are none. Re-run during a busy period."
            f"{own_note}{lifetime}</p>"
        )
    return (
        f'<p class="caveat"><strong>Active window: {format_number(mean)} statements/s on average, '
        f"peaking at {format_number(peak)}/s.</strong> There was real work to measure, so the "
        f"sampled charts below describe genuine behaviour.{own_note}{lifetime}</p>"
    )


# What a reader loses when a stream could not be sampled.
STREAM_LOSS = {
    "vmstat": "the CPU, memory and process charts, and the timeline's CPU column",
    "mpstat": "CPU per core",
    "iostat": "disk throughput and wait times",
    "diskstats": "disk reads and writes from the kernel",
    "statements": "statements over time",
    "table_io": "tables over time",
    "processlist": "what was running at each sample",
    "innodb_status": "the lock waits, open transactions and deadlocks of the window",
    "global_status": "every counter-based chart and the timeline",
    "innodb_metrics": "the InnoDB metrics charts",
}


def collector_errors_note(window: Window) -> str:
    """Say what the collector could not sample, so a missing chart is not read as a quiet one."""
    if not window.collector_errors:
        return ""
    items, missing_tools = [], False
    for line in window.collector_errors[:8]:
        stream = line.split(":", 1)[0].strip()
        key = stream.split(".", 1)[0]
        loss = STREAM_LOSS.get(key)
        missing_tools |= "executable file not found" in line
        items.append(f"<li>{html.escape(line[:200])}"
                     + (f" — so this report is without {html.escape(loss)}." if loss else "") + "</li>")
    more = len(window.collector_errors) - 8
    return (
        '<div class="caveat"><strong>The collector could not sample everything.</strong> '
        "A chart or column missing below for this reason says nothing about the server."
        f"<ul>{''.join(items)}</ul>"
        + (f"<p>And {more} more in collector-errors.log.</p>" if more > 0 else "")
        + ("<p>On the database host, the tools come from the sysstat package (mpstat, iostat) "
           "and procps (vmstat). Install them and collect again.</p>" if missing_tools else "")
        + (f"<p>Without the {code('PROCESS')} privilege the process list, too, shows only the "
           "collector's own sessions: the statements caught running and the sessions by account "
           "below are not the server's.</p>"
           if any("PROCESS privilege" in line for line in window.collector_errors) else "")
        + "</div>")


def window_quality_note(window: Window, env: Env) -> str:
    """State plainly what the collection window can and cannot support."""
    duration = window.duration_s
    if not duration:
        return (
            '<p class="unavailable"><strong>No metrics were sampled.</strong> Run '
            + code("vibeDba collect-metrics --duration=10m")
            + " across a period you care about to get workload analysis.</p>"
        )
    if duration < 300:
        return (
            f'<p class="caveat"><strong>Short window: {html.escape(format_duration(duration))}.</strong> '
            "This is too short to characterise a workload. Treat the charts as a spot check, not "
            "evidence. Re-run for at least 10 minutes, timed to cover the period you are asking "
            "about.</p>"
        )
    return (
        f'<p class="caveat">Sampled over {html.escape(format_duration(duration))}. Conclusions apply '
        "to this window only. If the behaviour you care about happens at another time, collect "
        "then.</p>"
    )


def render_schema(env: Env) -> str:
    schemas = [[html.escape(r.get("schema_name", "")), r.get("tables", "0"),
                html.escape(r.get("default_character_set_name", "")),
                html.escape(r.get("default_collation_name", ""))]
               for r in env.table("schemas_all")]
    usage = disk_usage(env)
    gb = 1024 ** 3
    sizes = [[html.escape(r.get("table_schema", "")), r.get("total_gb", ""), r.get("data_gb", ""), r.get("index_gb", "")]
             + ([f"{usage.schemas.get(r.get('table_schema', ''), 0) / gb:.2f}"] if usage else [])
             for r in env.table("data_usage_by_schema")]
    size_headers = (["Database", "Total (GB)", "Data (GB)", "Index (GB)"]
                    + (["InnoDB on disk (GB)"] if usage else []))
    engines = [[html.escape(r.get("engine", "")), r.get("tables", ""), r.get("total_gb", "")]
               # A view has no engine; older collectors counted views here.
               for r in env.table("data_usage_by_storage_engine") if r.get("engine") not in ("", "NULL", None)]
    size_note = (
        '<p class="lead">Data and index sizes are what information_schema reports. It leaves out '
        "full-text indexes' auxiliary tables and vector indexes, and shows next to nothing for "
        "large columns stored off-page; the on-disk column is the tablespace files.</p>"
        if usage else "")

    # The server's own views fill the list up when the account sees fewer than ten tables.
    top_rows = [r for r in env.table("top10_large_tables")
                if not r.get("tbl", "").startswith("information_schema.")]
    if usage:
        top_headers, top = largest_tables(top_rows, usage)
    else:
        total_bytes = sum(cell_number(r, "total_gb") for r in top_rows)
        top_headers = ["Table", "Engine", "Rows", "Data (GB)", "Index (GB)", "Total (GB)", "Share"]
        top = [[code(r.get("tbl", "")), html.escape(r.get("engine", "")),
                human_count(cell_number(r, "table_rows")), r.get("data_gb", ""), r.get("index_gb", ""),
                r.get("total_gb", ""), pct(cell_number(r, "total_gb"), total_bytes)]
               for r in top_rows]

    nopk = [[html.escape(r.get("table_schema", "")), code(r.get("table_name", "")),
             human_count(cell_number(r, "table_rows"))]
            for r in env.table("tables_without_primarykey")]
    digests = digest_rows(env)

    def scans_naming(table: str) -> str:
        """How many digests that name the table used no index, so a reader can tell a
        table only ever read by its key from one that is scanned."""
        if not digests:
            return "–"
        name = re.compile(r"(?<![\w$`])`?" + re.escape(table) + r"`?(?![\w$`])", re.I)
        naming = [d for d in digests if name.search(d.get("statement", ""))]
        scanned = [d for d in naming if number(d.get("sum_no_index_used"))]
        if not naming:
            return "none in the lists"
        return f"{len(scanned)} of {len(naming)}"

    index_reads: dict[tuple[str, str], dict[str, float]] = {}
    for r in env.table("pfs_index_reads"):
        index_reads.setdefault((r.get("object_schema", ""), r.get("object_name", "")), {})[
            r.get("index_name", "")] = number(r.get("count_fetch"))

    def reads_by_key(schema: str, table: str, rows: float) -> str:
        """Rows read through the primary key and with no index since the start, from
        Performance Schema's per-index totals, which count prepared statements too."""
        if not env.checked("pfs_index_reads") or performance_schema_off(env):
            return "–"
        reads = index_reads.get((schema, table), {})
        by_key, none = reads.get("PRIMARY", 0.0), reads.get("", 0.0)
        if not by_key and not none:
            return "none read"
        return (f"{human_count(by_key)} / {human_count(none)}"
                + (f" ({none / rows:.1f} times the table)" if none and rows else ""))

    nosec = [[html.escape(r.get("table_schema", "")), code(r.get("table_name", "")),
              human_count(cell_number(r, "table_rows")), r.get("size_mb", ""),
              reads_by_key(r.get("table_schema", ""), r.get("table_name", ""),
                           cell_number(r, "table_rows")),
              scans_naming(r.get("table_name", ""))]
             for r in env.table("tables_without_secondary_index")]

    measured = []
    for r in env.table("mariadb_autoincrement_fill"):
        col_type = r.get("column_type", "").lower()
        limit = integer_column_max(r.get("data_type", ""), col_type)
        current = cell_number(r, "auto_increment")
        measured.append((current / limit if limit else -1.0, r, col_type, limit, current))
    measured.sort(key=lambda m: m[0], reverse=True)
    auto = [[html.escape(r.get("table_schema", "")), code(r.get("table_name", "")),
             code(r.get("column_name", "")), html.escape(col_type), human_count(current),
             human_count(max(limit - current + 1, 0)) if limit else "n/a",
             pct(current, limit) if limit else "n/a"]
            for _, r, col_type, limit, current in measured]
    nearly_full = [
        f"{code(r.get('table_schema', '') + '.' + r.get('table_name', '') + '.' + r.get('column_name', ''))} "
        f"({html.escape(col_type)}) has used {pct(current, limit)} of its range, "
        f"{human_count(max(limit - current + 1, 0))} values left"
        for used, r, col_type, limit, current in measured if used >= 0.5]
    auto_note = (
        '<p class="caveat"><strong>Running out:</strong> ' + "; ".join(nearly_full)
        + ". When the counter reaches the type's maximum, every insert fails. Widen the "
        "column before then.</p>" if nearly_full else "")

    redundant = [[html.escape(r["schema"]), code(r["table"]), code(r["index"]),
                  code(r["covered_by"]), code(r["columns"]), html.escape(r["note"])]
                 for r in redundant_indexes(env)]
    legacy_tables = legacy_charset_tables(env)
    legacy = [[html.escape(t["schema"]), code(t["table"]), html.escape(t["engine"]),
               html.escape(", ".join(t["charsets"])), html.escape(t["columns"])]
              for t in legacy_tables]
    legacy_note = ""
    if legacy:
        found = {c for t in legacy_tables for c in t["charsets"]}
        why = []
        if found & {"utf8mb3", "utf8"}:
            why.append("utf8mb3 cannot store characters outside the Basic Multilingual Plane, "
                       "such as emoji")
        if found - {"utf8mb3", "utf8", "ucs2", "utf16", "utf16le", "utf32"}:
            why.append("a single-byte character set such as latin1 cannot store most of "
                       "Unicode: other scripts become ? or are rejected")
        reason = "; ".join(why)
        legacy_note = (
            '<p class="lead">Text columns not in utf8mb4. ' + html.escape(reason[:1].upper() + reason[1:])
            + ". Comparing or joining them with utf8mb4 columns converts on the fly, which can stop "
            "an index from being used. " + code("ALTER TABLE … CONVERT TO CHARACTER SET utf8mb4")
            + " rebuilds the table.</p>")

    return (
        "<h3>Databases</h3>"
        + table_html(["Database", "Tables", "Character set", "Collation"], schemas,
                     none_found(env, "schemas_all", ""))
        + ("<h3>Legacy character sets</h3>" + legacy_note
           + table_html(["Database", "Table", "Engine", "Character set", "Columns"], legacy)
           if legacy else "")
        + "<h3>Size by database</h3>"
        + size_note
        + table_html(size_headers, sizes, none_found(env, "data_usage_by_schema", ""))
        + "<h3>Storage engines</h3>"
        + table_html(["Engine", "Tables", "Total (GB)"], engines,
                     none_found(env, "data_usage_by_storage_engine", ""))
        + "<h3>Largest tables</h3>"
        + ('<p class="lead">A dash under Rows, Data or Index: information_schema did not list the '
           "table among its ten largest, because its own estimate was smaller. The files on disk "
           "are measured, so a table that is large on disk and missing there has a stale "
           "estimate or data stored where information_schema does not count it.</p>"
           if any(row[2] == "–" for row in top) and usage else "")
        + table_html(top_headers, top)
        + "<h3>Tables without a primary key</h3>"
        + '<p class="lead">InnoDB clusters rows on the primary key. Without one it creates a hidden '
          "6-byte row ID that is shared across all such tables, which becomes a write contention point.</p>"
        + table_html(["Database", "Table", "Rows"], nopk,
                     none_found(env, "tables_without_primarykey",
                                "No InnoDB tables are missing a primary key."))
        + "<h3>Tables with no secondary index</h3>"
        + '<p class="lead">Tables over 10,000 rows with no index but the primary key, if they '
          "have one. That is fine when every query finds its rows by the key; a query filtering "
          "on another column reads the whole table. Rows read since the start, through the "
          "primary key and with no index, show which happened; they are Performance Schema's "
          "per-index totals, which count every statement. The last column counts the "
          "statements in Performance Schema's top lists that name the table, and how many of "
          "them used no index (on this table or another in the same statement); prepared "
          "statements are not in those lists.</p>"
        + table_html(["Database", "Table", "Rows", "Size (MB)",
                      "Rows read by primary key / with no index",
                      "Statements naming it: no index"],
                     nosec,
                     none_found(env, "tables_without_secondary_index",
                                "Every large table has at least one secondary index."))
        + "<h3>Redundant indexes</h3>"
        + '<p class="lead">Indexes whose columns are the leading columns of another index of the '
          "same table. Every write maintains both, and the longer one serves the same lookups, "
          "so the shorter can usually be dropped.</p>"
        + table_html(["Database", "Table", "Index", "Covered by", "Columns", "Note"], redundant,
                     none_found(env, "native-duplicate-indexes", "No index is covered by another.")
                     if env.text("native-duplicate-indexes")
                     else "This collection has no duplicate-index check.")
        + "<h3>Auto-increment headroom</h3>"
        + auto_note
        + table_html(["Database", "Table", "Column", "Type", "Next value", "Left", "Used"], auto,
                     none_found(env, "mariadb_autoincrement_fill", "No auto-increment columns found."))
    )


def largest_tables(top_rows: list[dict[str, str]], usage: DiskUsage) -> tuple[list[str], list[list[str]]]:
    """The ten largest tables by whichever is larger, information_schema or disk.

    A table can be large on disk and near zero in information_schema (a vector
    column stored off-page), so the information_schema top ten alone can miss it."""
    gb = 1024 ** 3
    merged: dict[tuple[str, str], dict] = {}
    for r in top_rows:
        schema, _, table = r.get("tbl", "").partition(".")
        merged[(schema, table)] = {"row": r, "reported": cell_number(r, "total_gb") * gb}
    for key, entry in sorted(usage.tables.items(), key=lambda item: -item[1]["bytes"])[:10]:
        merged.setdefault(key, {"row": {"engine": "InnoDB"}, "reported": 0.0})
    for key, item in merged.items():
        item["disk"] = usage.tables.get(key)
    ranked = sorted(merged.items(), key=lambda kv: -max(kv[1]["reported"], (kv[1]["disk"] or {}).get("bytes", 0)))
    rows = []
    for (schema, table), item in ranked[:10]:
        r, disk = item["row"], item["disk"]
        parts = []
        if disk:
            if disk["fts"]:
                parts.append(f"full-text index {disk['fts'] / gb:.2f}")
            if disk["vector"]:
                parts.append(f"vector index {disk['vector'] / gb:.2f}")
            if disk["partitions"]:
                parts.append(f"{int(disk['partitions'])} partitions")
        rows.append([
            code(f"{schema}.{table}"), html.escape(r.get("engine", "")),
            human_count(float(r["table_rows"])) if is_number(r.get("table_rows", "")) else "–",
            r.get("data_gb", "") or "–", r.get("index_gb", "") or "–",
            f"{disk['bytes'] / gb:.2f}" if disk else "", html.escape(", ".join(parts))])
    return ["Table", "Engine", "Rows", "Data (GB)", "Index (GB)", "On disk (GB)", "Of which"], rows


def tsv_rows(text: str) -> list[dict[str, str]]:
    """A header line and tab-separated rows, after any `-----` title lines."""
    lines = [line for line in text.splitlines() if line.strip() and not line.startswith("-----")]
    if not lines or lines[0].startswith("ERROR") or "\t" not in lines[0]:
        return []
    header = lines[0].split("\t")
    return [dict(zip(header, line.split("\t"))) for line in lines[1:] if not line.startswith("ERROR")]


def redundant_indexes(env: Env) -> list[dict[str, str]]:
    """Indexes covered by a longer one, from the native duplicate-index check.

    The check pairs indexes on their columns only, so the report sorts out what
    it cannot: the primary key is never redundant (InnoDB clusters rows on it),
    two identical indexes show up once per direction, and a unique index enforces
    a rule the longer index does not."""
    rows = tsv_rows(env.text("native-duplicate-indexes"))
    pairs = {(r.get("table_schema"), r.get("table_name"), r.get("duplicate_index"), r.get("covered_by_index"))
             for r in rows}
    out = []
    for r in rows:
        schema, table = r.get("table_schema", ""), r.get("table_name", "")
        index, covering = r.get("duplicate_index", ""), r.get("covered_by_index", "")
        if index == "PRIMARY":
            continue
        identical = (schema, table, covering, index) in pairs
        if identical and covering != "PRIMARY" and index < covering:
            continue  # listed once, from the other side
        if identical:
            note = "identical to the other index"
        elif r.get("is_unique", "").upper() == "YES":
            note = "unique: it enforces a constraint the longer index does not"
        else:
            note = ""
        out.append({"schema": schema, "table": table, "index": index, "covered_by": covering,
                    "columns": r.get("duplicate_columns", ""), "note": note})
    return out


# Character sets that hold all of Unicode, and binary, which is not text.
FULL_UNICODE = ("utf8mb4", "utf16", "utf16le", "utf32", "binary")
TEXT_TYPES = ("char", "varchar", "tinytext", "text", "mediumtext", "longtext", "enum", "set")


def legacy_charset_tables(env: Env) -> list[dict]:
    """User tables with text columns in a character set that is not utf8mb4.

    Read from the SHOW CREATE TABLE output in mariadb_schema: a column names its
    character set only where it differs from the table's default."""
    if env.root is None:
        return []
    try:
        ddl = (env.root / "mariadb_schema").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    found = []
    schema = table = ""
    columns: list[tuple[str, str | None]] = []
    for line in ddl.splitlines():
        if line.startswith("USE `"):
            schema = line[5:].rstrip(";").rstrip("`").replace("``", "`")
            continue
        start = re.match(r"CREATE TABLE `((?:[^`]|``)+)` \($", line)
        if start:
            table, columns = start.group(1).replace("``", "`"), []
            continue
        if not table:
            continue
        column = re.match(r"\s+`((?:[^`]|``)+)` (\w+)(.*)$", line)
        if column:
            if column.group(2).lower() in TEXT_TYPES:
                explicit = re.search(r"CHARACTER SET (\w+)", column.group(3))
                columns.append((column.group(1), explicit.group(1) if explicit else None))
            continue
        end = re.match(r"\) ENGINE=(\w+).*?DEFAULT CHARSET=(\w+)", line)
        if end or line.startswith(")"):
            default = end.group(2) if end else ""
            engine = end.group(1) if end else ""
            legacy: dict[str, list[str]] = {}
            for name, charset in columns:
                effective = charset or default
                if effective and effective not in FULL_UNICODE:
                    legacy.setdefault(effective, []).append(name)
            if schema not in SYSTEM_SCHEMAS and legacy:
                names = [n for names in legacy.values() for n in names]
                text_columns = len(columns)
                found.append({
                    "schema": schema, "table": table, "engine": engine,
                    "charsets": sorted(legacy),
                    "columns": ("all " if len(names) == text_columns and text_columns > 1 else "")
                    + ", ".join(names[:8]) + (f" and {len(names) - 8} more" if len(names) > 8 else "")})
            table = ""
    return found


# Definitions and full statements are for looking things up, so they are capped.
DEFINITIONS_MAX = 25
DEFINITION_CHARS = 6000
FULL_STATEMENT_CHARS = 3000


def table_definitions(env: Env) -> dict[tuple[str, str], str]:
    """(schema, table) to its CREATE TABLE statement, for the users' own schemas."""
    if env.root is None:
        return {}
    try:
        ddl = (env.root / "mariadb_schema").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    found: dict[tuple[str, str], str] = {}
    schema, name, lines = "", "", []
    for line in ddl.splitlines():
        if line.startswith("USE `"):
            schema = line[5:].rstrip(";").rstrip("`").replace("``", "`")
            continue
        start = re.match(r"CREATE TABLE `((?:[^`]|``)+)` \($", line)
        if start:
            name, lines = start.group(1).replace("``", "`"), []
        if not name:
            continue
        lines.append(line)
        if line.endswith(";"):
            if schema not in SYSTEM_SCHEMAS:
                found[(schema, name)] = "\n".join(lines)
            name = ""
    return found


def statements_reported(env: Env, window: Window) -> list[str]:
    """Every statement the report shows, the heaviest first."""
    timeline = window.timeline
    return (
        [r.get("statement", "") for r in env.table("pfs_statements_by_time")[:15]
         if not is_collector_sample(r.get("statement", ""))]
        + [r.get("statement", "") for r in env.table("slow_log_summary")]
        + list(statement_names(timeline))
        + [r.get("statement", "") for r in env.table("pfs_statements_by_rows_examined")[:8]]
        + [t.statement for t in two_speeds(env)]
        + ([q.statement for q in timeline.loads[:LOADS_MAX + 10]] if timeline else [])
        + [t.statement for d in window.deadlocks for t in d.transactions]
        + ([what for t in timeline.open_transactions[:15] for what in t.doing if what != "idle"]
           if timeline else []))


_TRIGGER = re.compile(
    r"CREATE\b[^;]*?\bTRIGGER\s+(?:`(?:[^`]|``)+`|[\w$]+)\s+(?:BEFORE|AFTER)\s+(?:INSERT|UPDATE|DELETE)"
    r"\s+ON\s+(?:(?:`((?:[^`]|``)+)`|([\w$]+))\s*\.\s*)?(?:`((?:[^`]|``)+)`|([\w$]+))", re.I)


def schema_triggers(env: Env) -> dict[tuple[str, str], list[str]]:
    """Each table's triggers, as the schema dump has them. A column change on a table can
    break the trigger that copies it, so they belong next to the definition."""
    found: dict[tuple[str, str], list[str]] = {}
    schema = ""
    for block in re.split(r"\n\s*\n", env.text("mariadb_schema")):
        current = re.search(r"Current Database: `((?:[^`]|``)+)`", block)
        if current:
            schema = current.group(1).replace("``", "`")
        match = _TRIGGER.search(block)
        if not match:
            continue
        owner = (match.group(1) or match.group(2) or schema).replace("``", "`")
        table = (match.group(3) or match.group(4) or "").replace("``", "`")
        text = "\n".join(line for line in block.splitlines() if not line.startswith("--")).strip()
        found.setdefault((owner, table), []).append(text)
    return found


def render_definitions(env: Env, window: Window) -> str:
    """SHOW CREATE TABLE for the tables the report has something to say about: advice on
    an index or a column type needs the definition."""
    definitions = table_definitions(env)
    if not definitions:
        return '<p class="none">No table definitions were collected.</p>'
    by_name: dict[str, list[tuple[str, str]]] = {}
    for key in definitions:
        by_name.setdefault(key[1], []).append(key)
    wanted: list[tuple[str, str]] = []
    name = r"(?:`((?:[^`]|``)+)`|([\w$]+))"
    for statement in statements_reported(env, window):
        for found in re.finditer(name + r"\s*\.\s*" + name, statement):
            schema = (found.group(1) or found.group(2) or "").replace("``", "`")
            table = (found.group(3) or found.group(4) or "").replace("``", "`")
            if (schema, table) in definitions:
                wanted.append((schema, table))
        for found in re.finditer(name, statement):
            keys = by_name.get((found.group(1) or found.group(2) or "").replace("``", "`"), [])
            # The same name in many schemas: without the schema, no way to tell which.
            if len(keys) <= 3:
                wanted.extend(keys)
    for r in env.table("mariadb_autoincrement_fill"):
        limit = integer_column_max(r.get("data_type", ""), r.get("column_type", "").lower())
        if limit and number(r.get("auto_increment")) / limit >= 0.5:
            wanted.append((r.get("table_schema", ""), r.get("table_name", "")))
    wanted.extend((r["schema"], r["table"]) for r in redundant_indexes(env))
    wanted.extend((r.get("table_schema", ""), r.get("table_name", ""))
                  for r in env.table("tables_without_primarykey"))
    for r in env.table("mariadb_trigger_files"):
        # The trigger's own table, and those whose names say they belong to it.
        schema, table = r.get("trigger_schema", ""), r.get("event_object_table", "")
        wanted.extend(key for key in definitions if key[0] == schema and key[1].startswith(table))
    chosen = [key for key in dict.fromkeys(wanted) if key in definitions]
    if not chosen:
        return '<p class="none">No table is named by a statement or a finding in this report.</p>'
    triggers = schema_triggers(env)
    out = []
    for key in chosen[:DEFINITIONS_MAX]:
        text = definitions[key]
        if len(text) > DEFINITION_CHARS:
            text = text[:DEFINITION_CHARS].rstrip() + "\n… cut short"
        for trigger in triggers.get(key, []):
            text += "\n\n" + trigger
        out.append(f"<h3>{html.escape('.'.join(key))}</h3><pre>{html.escape(text)}</pre>")
    left = len(definitions) - min(len(chosen), DEFINITIONS_MAX)
    return (
        '<p class="lead">Tables named by a statement or a finding in this report, each with its '
        "triggers"
        + (f"; {human_count(left)} others are in the collector output as {code('mariadb_schema')}"
           if left else "") + ".</p>" + "".join(out))


def render_full_statements(env: Env, window: Window) -> str:
    """The statements the tables cut short, at the greatest length any source kept."""
    texts: dict[str, str] = {}
    for statement in statements_reported(env, window):
        key = statement_key(statement)
        match = next((k for k in texts if same_statement(k, key)), None)
        if match is None:
            texts[key] = statement
        elif len(key) > len(match):
            # The same place in the list, with the longer text.
            texts = {key if k == match else k: statement if k == match else t
                     for k, t in texts.items()}
    names = {statement_key(q): name for q, name in statement_names(window.timeline).items()}
    cut = [(match_statement(key, names), text) for key, text in texts.items()
           if len(text) > STATEMENT_CHARS]
    if not cut:
        return '<p class="none">No statement in the report\'s tables was cut short.</p>'
    out = []
    for name, text in sorted(cut, key=lambda c: (c[0] is None, int(c[0][1:]) if c[0] else 0)):
        shown = text if len(text) <= FULL_STATEMENT_CHARS else text[:FULL_STATEMENT_CHARS] + " …"
        out.append(f"<h3>{html.escape(name or short_statement(text, 60))}</h3>"
                   + f"<pre class=\"wrap\">{html.escape(shown)}</pre>")
    return (
        '<p class="lead">Literal values replaced by ?. Performance Schema and the slow log summary '
        "keep only the first few hundred characters; a statement caught running is complete.</p>"
        + "".join(out))


# Largest signed value of each integer type; unsigned doubles it and adds one.
INTEGER_MAX = {"tinyint": 127, "smallint": 32767, "mediumint": 8388607,
               "int": 2147483647, "integer": 2147483647, "bigint": 9223372036854775807}


def integer_column_max(data_type: str, column_type: str) -> int:
    """The largest value an integer column holds, or 0 if it is not an integer.

    Read from data_type, which names the type alone. Matching substrings of
    column_type gets it wrong: "int(" is also in "smallint(5)"."""
    base = data_type.strip().lower()
    if base not in INTEGER_MAX:
        match = re.match(r"\s*(tinyint|smallint|mediumint|bigint|integer|int)\b", column_type.lower())
        base = match.group(1) if match else ""
    limit = INTEGER_MAX.get(base, 0)
    if limit and "unsigned" in column_type.lower():
        limit = limit * 2 + 1
    return limit


def network_exposure(env: Env) -> tuple[bool, str]:
    """Whether the server accepts TCP connections, and from where.

    This is not a finding on its own — a production database is meant to be
    reachable. It is a severity modifier: a weak account on a loopback-only
    server is a bad habit, the same account on a server listening on every
    interface is an open door.
    """
    if env.var("skip_networking", "OFF").upper() in ("ON", "1"):
        return False, "networking disabled — socket connections only"
    bind = env.var("bind_address", "").strip()
    if bind in ("", "*", "0.0.0.0", "::"):
        return True, "listening on all interfaces"
    if bind in ("127.0.0.1", "localhost", "::1"):
        return False, f"listening on {bind} only — not reachable from the network"
    return True, f"listening on {bind}"


def security_findings(env: Env) -> list[tuple[str, str]]:
    """Severity-ranked security findings derived from the collected data."""
    findings: list[tuple[str, str]] = []

    exposed, exposure_text = network_exposure(env)
    reach = (f" The server is {html.escape(exposure_text)}, so this is reachable beyond this machine."
             if exposed else
             f" The server is {html.escape(exposure_text)}, which limits the exposure.")

    anon = [r for r in env.table("anonymous_accounts") if r.get("User", r.get("user", "")) == ""]
    if anon:
        names = ", ".join(f"''@'{r.get('Host', r.get('host',''))}'" for r in anon)
        findings.append(("CRITICAL",
                         f"Anonymous accounts exist ({html.escape(names)}) — anyone matching the host "
                         f"pattern can connect without credentials.{reach} Remove with "
                         f"{code('DROP USER ' + chr(39) + chr(39) + '@' + chr(39) + 'localhost' + chr(39) + ';')}"))

    remote_root = env.table("non_local_root_accounts")
    if remote_root:
        names = ", ".join(f"root@'{r.get('host', r.get('Host',''))}'" for r in remote_root)
        findings.append(("CRITICAL" if exposed else "HIGH",
                         f"root is defined for a non-local host ({html.escape(names)}).{reach}"))

    grants = account_grants(env)
    for r in env.table("security_shared_passwords"):
        accounts = [a for a in r.get("accounts", "").split(",") if a]
        # One user defined for several hosts (root@localhost and root@'%') keeps
        # one password: that is how accounts are made, not a reused password.
        if len({a.rpartition("@")[0] for a in accounts}) <= 1:
            continue
        # 'invalid' is MariaDB's placeholder for "no password login", as in
        # Homebrew's root and OS-user accounts that log in by unix_socket.
        if all(any("USING 'invalid'" in line
                   for line in grants.get(tuple(a.rsplit("@", 1)), []))
               for a in accounts):
            continue
        findings.append(("MEDIUM",
                         f"{r.get('sharing','?')} accounts share the same password hash: "
                         f"{html.escape(r.get('accounts',''))}."))

    for user, host in empty_password_accounts(env):
        remote = host not in LOCAL_HOSTS
        held = granted_privileges(grants.get((user, host), []))
        findings.append((
            "CRITICAL" if remote and exposed else "HIGH",
            f"Account {code(user + '@' + host)} has no password: anyone who can connect "
            + ("from any host" if host in ("%", "") else f"from {html.escape(host)}")
            + " can log in as it"
            + (f" and use {html.escape(held)}" if held else "") + "."
            + (reach if remote else "")
            + f" Set one with {code('ALTER USER ... IDENTIFIED BY ...')} or drop the account."))

    collecting = collecting_account(env)
    for r in env.table("security_admin_grants"):
        user, host = r.get("User", r.get("user", "")), r.get("Host", r.get("host", ""))
        privileges = [p for p in r.get("admin_privileges", "").split(",") if p]
        if privileges == ["PROCESS"]:
            # PROCESS alone is what a monitoring account needs, and what the
            # collector's own account is told to have. Not a finding for that
            # account; worth knowing about any other.
            if collecting and user == collecting[0]:
                continue
            findings.append(("LOW",
                             f"Account {code(user + '@' + host)} holds {code('PROCESS')}: it can see "
                             "every session's statements and the InnoDB status. Monitoring accounts "
                             "need it; application accounts should not have it."))
            continue
        remote = host not in LOCAL_HOSTS
        lines = grants.get((user, host), [])
        everything = next((line for line in lines if line.startswith("GRANT ALL PRIVILEGES ON *.* ")), "")
        where = "from any host" if host in ("%", "") else f"from {html.escape(host)}"
        if everything:
            # As much as root, under another name.
            held = "ALL PRIVILEGES ON *.*" + (" WITH GRANT OPTION" if "WITH GRANT OPTION" in everything else "")
            findings.append((
                ("CRITICAL" if exposed else "HIGH") if remote else "MEDIUM",
                f"Account {code(user + '@' + host)} holds {code(held)} {where}: it can do "
                "anything root can." + (reach if remote else "")
                + " That suits a person's administrator account; an application account needs "
                + "only the data privileges on its own database, such as "
                + f"{code('SELECT, INSERT, UPDATE, DELETE ON db.*')}."))
            continue
        powerful = {"SUPER", "FILE", "CREATE USER", "GRANT OPTION"} & set(privileges)
        findings.append(("HIGH" if powerful and remote and exposed else "MEDIUM",
                         f"Non-root account {code(user + '@' + host)}"
                         f" holds administrative privileges: {html.escape(r.get('admin_privileges',''))}."
                         + (reach if powerful and remote else "")))

    if env.var("require_secure_transport", "OFF").upper() in ("OFF", "0"):
        if exposed:
            findings.append(("MEDIUM", f"{code('require_secure_transport')} is OFF — clients may "
                                       "connect unencrypted."))
        else:
            findings.append(("LOW", f"{code('require_secure_transport')} is OFF, but the server is "
                                    f"{html.escape(exposure_text)}, so unencrypted traffic stays on "
                                    "this machine. It matters if the server is opened to the network."))

    if env.var("local_infile", "OFF").upper() in ("ON", "1"):
        findings.append(("LOW", f"{code('local_infile')} is ON — clients can load local files into the server."))

    if any(r.get("schema_name") == "test" for r in env.table("schemas_all")):
        findings.append(("LOW", "A database named 'test' exists; default test databases should not be present in production."))

    order = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
    findings.sort(key=lambda f: order.get(f[0], 9))
    return findings


SECURITY_QUERIES = ("anonymous_accounts", "non_local_root_accounts", "security_shared_passwords",
                    "security_empty_passwords", "security_admin_grants")


def unchecked_security(env: Env) -> str:
    """' (2 checks failed)' when the server refused some of the queries behind the findings."""
    failed = sum(name in env.errors for name in SECURITY_QUERIES)
    return f" ({plural(failed, 'check')} failed, see Not collected)" if failed else ""


LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def collecting_account(env: Env) -> tuple[str, str] | None:
    """The account the collection ran as, from CURRENT_USER()."""
    text = env.text("mariadb_current_user")
    if not text or text.startswith("ERROR"):
        return None
    user, found, host = text.splitlines()[0].strip().rpartition("@")
    return (user, host) if found else None


def account_grants(env: Env) -> dict[tuple[str, str], list[str]]:
    """GRANT lines per account, from the collector's SHOW GRANTS for each."""
    grants: dict[tuple[str, str], list[str]] = {}
    current = None
    for line in env.text("native-show-grants").splitlines():
        # A role is asked for by name alone.
        match = (re.match(r"^##### SHOW GRANTS FOR '(.*)'@'(.*)' #####$", line)
                 or re.match(r"^##### SHOW GRANTS FOR '(.*)'() #####$", line))
        if match:
            current = tuple(m.replace("\\'", "'").replace("\\\\", "\\") for m in match.groups())
            grants[current] = []
        elif current and line.startswith("GRANT "):
            grants[current].append(line)
    return grants


def granted_privileges(lines: list[str]) -> str:
    """'SELECT ON `wikiload`.*; ...' from GRANT lines, leaving out bare USAGE."""
    held = []
    for line in lines:
        match = re.match(r"^GRANT (.+?) ON (\S+) TO ", line)
        if match and match.group(1) != "USAGE" and not match.group(1).startswith("PROXY"):
            held.append(f"{match.group(1)} ON {match.group(2)}")
    return "; ".join(held)


def empty_password_accounts(env: Env) -> list[tuple[str, str]]:
    """Accounts that log in with no password.

    From the collector's global_priv query where it ran; for older collections,
    from SHOW GRANTS, where an account with a password carries IDENTIFIED BY
    PASSWORD or IDENTIFIED VIA on its global grant. That fallback cannot see
    whether an account is locked, so it skips expired ones, as mariadb.sys is."""
    if env.checked("security_empty_passwords"):
        return [(r.get("user", r.get("User", "")), r.get("host", r.get("Host", "")))
                for r in env.table("security_empty_passwords")]
    accounts = {(r.get("User", r.get("user", "")), r.get("Host", r.get("host", ""))): r
                for r in env.table("security_accounts")}
    found = []
    for account, lines in account_grants(env).items():
        row = accounts.get(account)
        if (row is None or row.get("is_role") == "Y" or row.get("password_expired") == "Y"
                or row.get("plugin", "") not in ("mysql_native_password", "mysql_old_password", "")):
            continue
        global_grant = next((line for line in lines if " ON *.* TO " in line), "")
        if global_grant and " IDENTIFIED " not in global_grant:
            found.append(account)
    return found


def render_security(env: Env) -> str:
    findings = security_findings(env)
    exposed, exposure_text = network_exposure(env)
    network = (
        '<p class="lead"><strong>Network reach:</strong> '
        + html.escape(exposure_text[0].upper() + exposure_text[1:])
        + f' ({code("bind_address")} '
        + (f'= {html.escape(env.var("bind_address"))}' if env.var("bind_address") else "unset")
        + f', {code("skip_networking")} = {html.escape(env.var("skip_networking", "?"))}). '
        + ("Account weaknesses below are reachable from other machines."
           if exposed else
           "Account weaknesses below are limited to this machine.")
        + "</p>"
    )
    collecting = collecting_account(env)
    if collecting:
        user, host = collecting
        process_only = any(
            r.get("User", r.get("user", "")) == user and r.get("admin_privileges", "") == "PROCESS"
            for r in env.table("security_admin_grants"))
        network += (
            f'<p class="lead">Collected as {code(user + "@" + host)}.'
            + (f" Its {code('PROCESS')} privilege, which the collector needs for the InnoDB "
               "status and the processlist, is not listed as a finding." if process_only else "")
            + "</p>")
    rows = [[str(i + 1), f'<span class="sev sev-{sev.lower()}">{sev}</span>', text]
            for i, (sev, text) in enumerate(findings)]
    accounts = [[code(f"{r.get('User', r.get('user',''))}@{r.get('Host', r.get('host',''))}"),
                 html.escape(r.get("plugin", "")),
                 html.escape(r.get("is_role", "")), html.escape(r.get("password_expired", ""))]
                for r in env.table("security_accounts")]
    return (
        network
        + ('<p class="caveat"><strong>Not checked:</strong> '
           + html.escape(", ".join(QUERY_SUBJECTS[name].removeprefix("Security: ")
                                   for name in SECURITY_QUERIES if name in env.errors))
           + ". The queries failed on this server; see Not collected in section 1.</p>"
           if unchecked_security(env) else "")
        + table_html(["#", "Severity", "Finding"], rows, "No security findings.")
        + "<h3>Accounts</h3>"
        + table_html(["Account", "Auth plugin", "Is role", "Password expired"], accounts,
                     none_found(env, "security_accounts", ""))
    )


def global_privilege(grants: str, privilege: str) -> bool:
    """Whether SHOW GRANTS output gives `privilege` on *.*."""
    for line in grants.splitlines():
        match = re.match(r"^GRANT (.+?) ON \*\.\* TO ", line)
        if match:
            held = [p.strip().upper() for p in match.group(1).split(",")]
            if "ALL PRIVILEGES" in held or privilege.upper() in held:
                return True
    return False


def unverifiable_features(env: Env) -> dict[str, str]:
    """Features whose absence this collection cannot establish, with the reason.

    information_schema shows triggers only to an account with TRIGGER, and
    events only with EVENT. The recommended read-only account has neither, so
    an empty result there means "not visible", not "not in use"."""
    grants = env.text("mariadb_current_grants")
    known = bool(grants) and not grants.startswith("ERROR")
    reasons: dict[str, str] = {}
    if not env.checked("mariadb_trigger_files") and not (known and global_privilege(grants, "TRIGGER")):
        why = ("information_schema.triggers lists only triggers on tables the collecting account "
               "holds the TRIGGER privilege on")
        why += (", and it holds none on *.*" if known
                else "; this collection does not record which privileges the account had")
        if "mariadb_trigger_files" in env.errors:
            why += (". Reading them from the data directory failed too: "
                    + re.sub(r"^ERROR:\s*", "", env.errors["mariadb_trigger_files"]))
        elif "hostInfo=false" in env.text("collector"):
            why += (". Run the collector on the database server, as a user that can read the "
                    "data directory, to list them from there")
        else:
            why += (". Newer collectors also list them from the data directory when they run "
                    "on the database server")
        reasons["Triggers"] = why + "."
    if ("Compressed columns" not in env.queries.get("mariadb_features_in_use", "")
            and not env.text("mariadb_schema")):
        reasons["Compressed columns"] = ("This collection did not look for them; newer collectors "
                                         "do.")
    if not env.checked("mariadb_events") and not (known and global_privilege(grants, "EVENT")):
        reasons["Events"] = ("information_schema.events lists events only to an account with the "
                             "EVENT privilege; this collection did not read mysql.event, which "
                             "newer collectors do.")
    return reasons


def compressed_columns(env: Env) -> list[str]:
    """schema.table.column for every COMPRESSED column in the collected DDL."""
    found = []
    schema = table = ""
    for line in env.text("mariadb_schema").splitlines():
        match = re.match(r"^USE `((?:[^`]|``)+)`;", line)
        if match:
            schema = match.group(1).replace("``", "`")
            continue
        match = re.match(r"^CREATE TABLE `((?:[^`]|``)+)` \(", line)
        if match:
            table = match.group(1).replace("``", "`")
            continue
        match = re.match(r"^\s+`((?:[^`]|``)+)` .*\bCOMPRESSED\b", line)
        if match and schema not in SYSTEM_SCHEMAS:
            found.append(f"{schema}.{table}.{match.group(1).replace('``', '`')}")
    return found


def full_text_columns(env: Env, location: str) -> str:
    """'schema.table.index (col, col)' for an older collection that listed the index
    by name only. Its columns are known when the table has one full-text index."""
    schema, _, rest = location.partition(".")
    table, _, index = rest.partition(".")
    rows = [r for r in env.table("mariadb_full_text")
            if r.get("table_schema") == schema and r.get("table_name") == table
            and r.get("index_name", index) == index]
    columns = [r.get("column_name", "") for r in rows]
    return f"{location} ({', '.join(columns)})" if columns else location


def server_release(env: Env) -> tuple[int, int] | None:
    """(major, minor) of the server, or None when the collection does not say."""
    match = re.match(r"(\d+)\.(\d+)", env.var("version"))
    return (int(match.group(1)), int(match.group(2))) if match else None


def in_release(since: str, release: tuple[int, int] | None) -> bool:
    """Whether a feature tagged "11.7+" is in the server's release. Unknown counts as yes."""
    match = re.match(r"(\d+)\.(\d+)\+", since)
    return (release is None or match is None
            or release >= (int(match.group(1)), int(match.group(2))))


def render_features(env: Env) -> str:
    in_use: dict[str, list[str]] = {}
    for row in env.table("mariadb_features_in_use"):
        locations = in_use.setdefault(row.get("feature", ""), [])
        location = row.get("location", "")
        if row.get("feature") == "Full-text indexes" and "(" not in location:
            same_table = [r.get("location", "").rpartition(".")[0] for r in env.table("mariadb_features_in_use")
                          if r.get("feature") == "Full-text indexes"]
            if same_table.count(location.rpartition(".")[0]) == 1:
                location = full_text_columns(env, location)
        # Older collectors listed an index once per column it covers.
        if location not in locations:
            locations.append(location)
    for location in compressed_columns(env):
        columns = in_use.setdefault("Compressed columns", [])
        if location not in columns:
            columns.append(location)
    for row in env.table("mariadb_trigger_files"):
        if row.get("trigger_schema", "") in SYSTEM_SCHEMAS:
            continue
        name = f"{row.get('trigger_schema', '')}.{row.get('trigger_name', '')}"
        triggers = in_use.setdefault("Triggers", [])
        if not any(t == name or t.startswith(name + " ") for t in triggers):
            triggers.append(f"{name} (on {row.get('event_object_table', '')})")
    for row in env.table("mariadb_events"):
        name = f"{row.get('db', '')}.{row.get('name', '')}"
        events = in_use.setdefault("Events", [])
        if name not in events:
            events.append(name)
    unverifiable = unverifiable_features(env)

    used_rows = []
    for name, locations in sorted(in_use.items()):
        shown = ", ".join(code(loc) for loc in locations[:6])
        if len(locations) > 6:
            shown += f" and {len(locations) - 6} more"
        used_rows.append([html.escape(name), str(len(locations)), shown])

    release = server_release(env)
    unused_rows = [[html.escape(name), html.escape(version), html.escape(note)]
                   for name, version, note in ADOPTABLE_FEATURES
                   if name not in in_use and name not in unverifiable
                   and in_release(version, release)
                   and "mariadb_features_in_use" not in env.errors]
    newer = [f"{name} ({version})" for name, version, _ in ADOPTABLE_FEATURES
             if name not in in_use and not in_release(version, release)]
    newer_html = (
        '<p class="lead">Not in this server, which is MariaDB '
        f"{release[0]}.{release[1]}: {html.escape(', '.join(newer))}.</p>"
        if newer and release else "")
    hidden_rows = [[html.escape(name), html.escape(why)]
                   for name, why in unverifiable.items() if name not in in_use]
    hidden_html = (
        "<h3>Not visible to this collection</h3>"
        '<p class="lead">These may be in use: the collecting account could not see them, so their '
        "absence above means nothing.</p>"
        + table_html(["Feature", "Why"], hidden_rows)
        if hidden_rows else "")

    events = env.table("mariadb_events")
    events_html = ""
    if events:
        # Newer collectors convert to the server's time zone, which the charts use.
        local = "starts_local" in events[0]
        suffix = "_local" if local else "_utc"
        event_rows = [[code(f"{r.get('db', '')}.{r.get('name', '')}"), html.escape(r.get("status", "")),
                       html.escape(r.get("schedule", "")), html.escape(r.get("starts" + suffix, "")),
                       html.escape(r.get("last_executed" + suffix, "")), code(r.get("body", ""))]
                      for r in events]
        when = ("Times are the server's local time, like the charts." if local else
                "Times are UTC, as mysql.event stores them; the charts use the server's local "
                f"time ({html.escape(env.var('system_time_zone', 'unknown'))}), so convert before "
                "comparing.")
        events_html = (
            "<h3>Scheduled events</h3>"
            '<p class="lead">Jobs the server runs by itself. A periodic spike in the charts that '
            f"matches a schedule here has its cause. {when}</p>"
            + table_html(["Event", "Status", "Schedule",
                          "Starts" if local else "Starts (UTC)",
                          "Last run" if local else "Last run (UTC)", "Does"],
                         event_rows))

    # Vector index options are worth showing verbatim: the per-index DISTANCE
    # appears nowhere in information_schema, and an index that omits it inherits
    # mhnsw_default_distance. Two indexes ranking by different metrics is a silent
    # correctness problem, so put the definitions where they can be compared.
    vectors = env.text("mariadb_vector_indexes")
    vector_html = ""
    if vectors:
        default_distance = env.var("mhnsw_default_distance", "the server default")
        vector_html = (
            "<h3>Vector index definitions</h3>"
            '<p class="lead">An index that does not name a <code>DISTANCE</code> inherits '
            f"<code>mhnsw_default_distance</code>, currently <strong>{html.escape(default_distance)}</strong>. "
            "Indexes ranking by different metrics is a correctness problem that produces "
            "subtly wrong results rather than an error.</p>"
            f"<pre>{html.escape(vectors)}</pre>"
        )

    return (
        "<h3>In use</h3>"
        + table_html(["Feature", "Count", "Where"], used_rows,
                     none_found(env, "mariadb_features_in_use",
                                "No MariaDB-specific features were detected."))
        + vector_html
        + events_html
        + "<h3>Available but not in use</h3>"
        + '<p class="lead">Capabilities this server supports that nothing currently uses. Not every one '
          "is worth adopting — this is an inventory, not a recommendation.</p>"
        + table_html(["Feature", "Available since", "What it gives you"], unused_rows,
                     none_found(env, "mariadb_features_in_use", "Every tracked feature is in use."))
        + newer_html
        + hidden_html
    )


def render_replication(env: Env) -> str:
    replica = env.text("mariadb_replica_status")
    master = env.text("mariadb_master_status")
    parts = []
    if replica and "Slave_IO_State" in replica:
        parts.append("<h3>This server is a replica</h3><pre>" + html.escape(replica[:20000]) + "</pre>")
    else:
        parts.append(f'<p class="none">'
                     f'{none_found(env, "mariadb_replica_status", "Not configured as a replica.")}</p>')
    if "mariadb_master_status" in env.errors:
        parts.append(f'<h3>Binary log position</h3><p class="none">'
                     f'{none_found(env, "mariadb_master_status", "")}</p>')
    elif master and "File" in master:
        parts.append("<h3>Binary log position</h3><pre>" + html.escape(master[:2000]) + "</pre>")
    elif env.var("log_bin", "OFF").upper() in ("OFF", "0"):
        parts.append(
            '<p class="caveat">The binary log is disabled. Without it there is no point-in-time '
            "recovery and no replication.</p>")
    return "".join(parts)


def render_raw_config(env: Env) -> str:
    rows = []
    for key in RAW_CONFIG_KEYS:
        if key not in env.variables:
            continue
        raw = env.variables[key]
        if key in BYTE_VARS:
            try:
                shown = f"{html.escape(raw)} ({human_bytes(float(raw))})"
            except ValueError:
                shown = html.escape(raw)
        else:
            shown = html.escape(raw) if raw else "<em>empty</em>"
        rows.append([code(key), shown])
    return (
        table_html(["Variable", "Value"], rows, "No configuration variables were collected.")
        + f'<p class="lead">A selection: {len(env.variables)} variables were collected, and one that is '
          f'not listed here may still exist on this server. The full set is in the collector output '
          f'as {code("mariadb_variables")}.</p>'
    )


def render_methodology(env: Env, window: Window) -> str:
    started = env.text("collection_start")
    no_host_note = ""
    if "hostInfo=false" in env.text("collector"):
        no_host_note = (
            "\n<p><strong>No operating-system data.</strong> The collector did not run on the "
            "database server's host, so hardware, configuration files, the error log and the "
            "OS and disk charts are absent. Their absence says nothing about the server.</p>")
    return f"""
<p>Every value in this report was gathered with read-only statements — {code('SELECT')} and
{code('SHOW')} only — plus reads of configuration files and system files. Nothing was written to
the server and no setting was changed.</p>
<p>Environment data was collected once{' at ' + html.escape(started) if started else ''} by
{code('vibeDba.collectEnvironment')}. Sampled metrics were collected by {code('vibeDba.collectMetrics')}
over {html.escape(format_window(window))}.</p>{no_host_note}
<p>Counter rates are computed from the real elapsed time between samples rather than an assumed
interval. Values labelled <em>lifetime</em> are cumulative since the server last restarted and
describe the whole life of the server, not the collection window.</p>
<p>The exact query set is in the MariaDB Shell plugin, in
{code('shell-plugin/vibe_dba/environment.py')} and {code('shell-plugin/vibe_dba/metrics.py')}.</p>
<p><strong>Provenance.</strong> Everything in this report is mechanically generated unless it
carries an <span class="prov-chip prov-ai">AI ANALYSIS</span> or
<span class="prov-chip prov-human">DBA NOTE</span> label. Marked blocks are additions on top of the
measured data; remove them and the report still stands.</p>
"""


# ---------------------------------------------------------------------------
# Annotations — AI and human additions, kept separate from mechanical output
# ---------------------------------------------------------------------------


def load_annotations(path: Path | None) -> list[dict[str, str]]:
    """Load AI/human annotations to merge into the report.

    The generator owns the HTML; annotations are a separate keyed input, so an
    agent contributes structured data and cannot restyle mechanical content to
    look like a measurement.
    """
    if path is None or not path.exists():
        return []
    import json

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"warning: could not read annotations: {exc}", file=sys.stderr)
        return []
    if isinstance(data, dict):
        data = data.get("annotations", [])
    notes = [a for a in data if isinstance(a, dict)]
    kept = []
    for note in notes:
        anchor = note.get("section", "")
        if anchor in ANNOTATION_SECTIONS:
            kept.append(note)
            continue
        # Silently dropping these is worse than losing them loudly: the analysis
        # disappears from the report and the exit code still says success.
        print(
            f"warning: annotation dropped — unknown section {anchor!r}. "
            f"Valid sections: {', '.join(sorted(ANNOTATION_SECTIONS))}",
            file=sys.stderr,
        )
    return kept


def annotation_html(body: str) -> str:
    """An annotation's text as HTML. A little Markdown works, so that commands and steps
    are readable: `code`, **bold**, *italics*, lines starting "- " or "1. ", and ``` blocks.

    Everything is escaped first, so a note can still not add markup of its own."""
    def inline(text: str) -> str:
        parts = re.split(r"(`[^`\n]+`)", text)
        codes = [code(part[1:-1]) for part in parts[1::2]]
        # Code stands in as \x00N\x00 while bold is found, so bold may hold code.
        joined = "".join(html.escape(part.replace("\x00", "")) if i % 2 == 0 else f"\x00{i // 2}\x00"
                         for i, part in enumerate(parts))
        joined = re.sub(r"\*\*(\S(?:.*?\S)?)\*\*", r"<strong>\1</strong>", joined)
        # *Italics*, as the skill names report sections, but not the * of arithmetic or a
        # SELECT *: the star must touch a letter on the inside and nothing word-like outside.
        joined = re.sub(r"(?<![\w*])\*(?=[A-Za-z])([^*\n]*?[\w.)?!])\*(?![\w*])", r"<em>\1</em>", joined)
        return re.sub(r"\x00(\d+)\x00", lambda m: codes[int(m.group(1))], joined)

    # ```SET x=1;``` on one line is code within the text, not the start of a block.
    body = re.sub(r"(?m)^([ \t]*)```([^`\n]+)```[ \t]*$", r"\1`\2`", body)
    out: list[str] = []
    for i, block in enumerate(re.split(r"(?m)^[ \t]*```[^\n]*\n?", body)):
        if i % 2:
            out.append(f'<pre class="wrap">{html.escape(block.rstrip())}</pre>')
            continue
        for paragraph in re.split(r"\n\s*\n", block):
            # Runs of lines that belong together: each list item starts a new one.
            runs: list[tuple[bool, list[str]]] = []
            for line in paragraph.strip().splitlines():
                starts_item = re.match(r"\s*(?:[-*]|\d+[.)])\s+\S", line) is not None
                if starts_item or not runs:
                    runs.append((starts_item, []))
                runs[-1][1].append(inline(re.sub(r"^[-*]\s+", "• ", line.strip())))
            for is_item, lines in runs:
                out.append(('<p class="item">' if is_item else "<p>") + "<br>".join(lines) + "</p>")
    return "".join(out)


def render_annotations(annotations: list[dict[str, str]], anchor: str) -> str:
    out = []
    for note in annotations:
        if note.get("section", "") != anchor:
            continue
        source = note.get("source", "ai").lower()
        kind = "human" if source in ("human", "dba") else "ai"
        label = "DBA NOTE" if kind == "human" else "AI ANALYSIS"
        author = note.get("author", "Claude" if kind == "ai" else "")
        stamp = note.get("timestamp", "")
        meta = " · ".join(x for x in (label, author, stamp) if x)
        paragraphs = annotation_html(note.get("body", ""))
        title = note.get("title", "")
        heading = f"<h4>{html.escape(title)}</h4>" if title else ""
        out.append(
            f'<div class="prov prov-{kind}">'
            f'<div class="prov-meta"><span class="prov-chip prov-{kind}">{html.escape(label)}</span>'
            f'<span class="prov-attr">{html.escape(meta[len(label):].lstrip(" ·"))}</span></div>'
            f"{heading}{paragraphs}</div>"
        )
    return "".join(out)


def render_credits(generated: datetime) -> str:
    stamp = generated.strftime("%Y-%m-%d %H:%M")
    return f"""
<section class="appendix">
  <h2>Credits</h2>
  <p>{html.escape(REPORT_TITLE)} created {html.escape(stamp)}</p>
  <p>Auditor: Claude Code with Vibe DBA skill</p>
  <p>Developed by @robertsilen based on DBA skills by @lefred and an idea by @kajarnocom</p>
  <p style="margin-top:10px">Install:</p>
  <pre>{html.escape(INSTALL_COMMANDS)}</pre>
</section>
"""


def x_tick_format(span_seconds: float) -> str:
    if span_seconds <= 600:
        return "%H:%M:%S"
    if span_seconds <= 86400:
        return "%H:%M"
    return "%m-%d %H:%M"


def build_x_axis(
    chart: Chart, left: int, plot_w: int
) -> tuple[list[float], list[tuple[float, str]]]:
    """Return per-point x positions and the (x, label) pairs for the axis.

    Points are placed at their true position in time, so an interval that
    stalled shows as a visibly wider gap.
    """
    count = max((len(v) for v in chart.series.values()), default=0)
    times = chart.times[:count] if chart.times else []
    known = [t for t in times if t is not None]

    if len(times) == count and len(known) >= 2 and known[-1] > known[0]:
        first, last = known[0], known[-1]
        span = (last - first).total_seconds()
        positions = []
        for idx in range(count):
            stamp = times[idx]
            if stamp is None:
                positions.append(left + plot_w * idx / max(count - 1, 1))
            else:
                positions.append(left + plot_w * (stamp - first).total_seconds() / span)
        fmt = x_tick_format(span)
        ticks = []
        tick_count = 5
        for i in range(tick_count + 1):
            x = left + plot_w * i / tick_count
            moment = first + timedelta_seconds(span * i / tick_count)
            ticks.append((x, moment.strftime(fmt)))
        return positions, ticks

    positions = [left + plot_w * i / max(count - 1, 1) for i in range(count)]
    return positions, []


def render_chart(chart: Chart, idx: int) -> str:
    width, height = 900, 260
    left, right, top, bottom = 52, 14, 14, 34
    plot_w = width - left - right
    plot_h = height - top - bottom
    values = [v for series in chart.series.values() for v in series if v is not None]
    ymin = min(values) if values else 0
    ymax = max(values) if values else 1
    if ymin > 0:
        ymin = 0
    if ymax == ymin:
        ymax = ymin + 1

    y_ticks = []
    for i in range(5):
        val = ymin + (ymax - ymin) * i / 4
        y = top + plot_h - (plot_h * i / 4)
        y_ticks.append((y, val))

    x_positions, x_ticks = build_x_axis(chart, left, plot_w)

    polylines = []
    legend = []
    for sidx, (name, raw_values) in enumerate(chart.series.items()):
        color = f"var(--series-{sidx % SERIES_COLORS + 1})"
        pts = []
        for i, value in enumerate(raw_values):
            if value is None or i >= len(x_positions):
                continue
            x = x_positions[i]
            y = top + plot_h - ((value - ymin) / (ymax - ymin) * plot_h)
            pts.append(f"{x:.1f},{y:.1f}")
        if pts:
            polylines.append(
                f'<polyline class="line" stroke="{color}" points="{" ".join(pts)}" />'
            )
            legend.append(
                f'<span><span class="swatch" style="background:{color}"></span>{html.escape(name)}</span>'
            )

    grid = []
    labels = []
    for y, val in y_ticks:
        grid.append(
            f'<line class="axis" x1="{left}" y1="{y:.1f}" x2="{width-right}" y2="{y:.1f}" />'
        )
        labels.append(
            f'<text class="tick" x="8" y="{y+3:.1f}">{html.escape(format_number(val))}</text>'
        )
    for x, label in x_ticks:
        grid.append(
            f'<line class="vgrid" x1="{x:.1f}" y1="{top}" x2="{x:.1f}" y2="{height-bottom}" />'
        )
        labels.append(
            f'<text class="xtick" x="{x:.1f}" y="{height-bottom+15}">{html.escape(label)}</text>'
        )
    grid.append(
        f'<line class="axis" x1="{left}" y1="{top}" x2="{left}" y2="{height-bottom}" />'
    )
    grid.append(
        f'<line class="axis" x1="{left}" y1="{height-bottom}" x2="{width-right}" y2="{height-bottom}" />'
    )

    approx = (
        ' <span class="approx">approximate time</span>'
        if chart.time_source == TIME_EVEN
        else ""
    )

    return f"""
<article class="card" id="chart-{idx}">
  <h2>{html.escape(chart.title)} <span class="sub">({html.escape(chart.unit)})</span>{approx}</h2>
  <svg viewBox="0 0 {width} {height}" role="img" aria-label="{html.escape(chart.title)}">
    {"".join(grid)}
    {"".join(labels)}
    {"".join(polylines)}
  </svg>
  <div class="legend">{"".join(legend)}</div>
</article>
"""


def series_stats(values: list[float | None],
                 times: list[datetime | None] | None = None) -> dict | None:
    """Summarise one series, with the time of its maximum when the samples have times.
    Returns None if the series holds no numbers."""
    numbers = [v for v in values if v is not None]
    if not numbers:
        return None
    ordered = sorted(numbers)
    # Nearest-rank p95, which needs no interpolation and is stable on short series.
    rank = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return {
        "min": ordered[0],
        "mean": sum(numbers) / len(numbers),
        "p95": ordered[rank],
        "max": ordered[-1],
        "first": numbers[0],
        "last": numbers[-1],
        "points": float(len(numbers)),
        "max_at": next((t for v, t in zip(values, times or []) if v == ordered[-1]), None),
    }


def chart_text(chart: Chart) -> str:
    """Per-series statistics for the text report.

    The HTML draws the shape; text readers get the numbers behind it. Without this
    the text report silently drops every sampled value, which leaves an agent with
    nothing but lifetime counters — the snapshot this tool exists to avoid.
    """
    rows = []
    known = [t for t in chart.times if t is not None]
    clock = "%H:%M:%S" if not known or known[0].date() == known[-1].date() else "%Y-%m-%d %H:%M:%S"
    for name, values in chart.series.items():
        stats = chart.stats.get(name) or series_stats(values, chart.times)
        if stats is None:
            continue
        max_at = stats.get("max_at")
        rows.append(
            f"{name} | {format_number(stats['min'])} | {format_number(stats['mean'])} | "
            f"{format_number(stats['p95'])} | {format_number(stats['max'])} | "
            f"{max_at.strftime(clock) if max_at else '-'} | {format_number(stats['last'])}"
        )
    if not rows:
        return "[chart: no numeric samples]"
    approx = " (approximate time)" if chart.time_source == TIME_EVEN else ""
    header = (
        f"[chart: {chart.title} — {chart.unit}{approx}]\n"
        "Series | Min | Mean | p95 | Max | Max at | Last"
    )
    return header + "\n" + "\n".join(rows)


def html_to_text(document: str, charts: list[Chart] | None = None) -> str:
    """Plain-text rendering of the report, for reading in a terminal or by an agent.

    The HTML is the deliverable; this is a convenience view so nobody has to write
    their own parser to read the numbers. Charts are substituted in render order —
    render_html emits exactly one <svg> per chart, in the order of `charts`.
    """
    text = re.sub(r"<script.*?</script>", "", document, flags=re.S)
    text = re.sub(r"<style.*?</style>", "", text, flags=re.S)
    pending = list(charts or [])

    def chart_block(_match: re.Match[str]) -> str:
        if not pending:
            return "[chart]"
        return chart_text(pending.pop(0))

    text = re.sub(r"<svg.*?</svg>", chart_block, text, flags=re.S)
    # The chart's numbers name each series already; its colour key would run them together.
    text = re.sub(r'<div class="legend">.*?</div>', "", text, flags=re.S)
    # The theme toggle is a control, not content.
    text = re.sub(r"<button[^>]*>.*?</button>", "", text, flags=re.S)
    text = text.replace('</span><span class="prov-attr">', " · ")
    text = re.sub(r"<h1[^>]*>", "\n\n# ", text)
    text = re.sub(r"<h2[^>]*>", "\n\n## ", text)
    text = re.sub(r"<h3[^>]*>", "\n\n### ", text)
    text = re.sub(r"<h4[^>]*>", "\n\n#### ", text)
    text = re.sub(r'<div class="prov prov-(\w+)"[^>]*>', r"\n\n[\1 annotation]\n", text)
    text = re.sub(r"<(p|div|li|tr|br)[^>]*>", "\n", text)
    text = re.sub(r"</t[dh]>", " | ", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\| *\n", "\n", text)
    text = re.sub(r"(?m)^[ \t]+$", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip() + "\n"


def format_number(value: float) -> str:
    abs_value = abs(value)
    if abs_value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if abs_value >= 1_000:
        return f"{value / 1_000:.1f}k"
    if abs_value >= 10:
        return f"{value:.0f}"
    if abs_value >= 1:
        return f"{value:.1f}"
    return f"{value:.2f}"


def is_number(value: str) -> bool:
    try:
        float(value)
        return True
    except ValueError:
        return False


if __name__ == "__main__":
    raise SystemExit(main())
