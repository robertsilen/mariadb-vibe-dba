"""One-off environment collection: hardware, OS, configuration, schema, accounts."""

import os
import platform
import re

from vibe_dba import errorlog, redact, slowlog
from vibe_dba.common import format_batch, format_error, quote_identifier


def collectors(ctx):
    host = ctx.host_info
    return [
        ("005-hardware", host, collect_hardware),
        ("010-system-files", host, collect_system_files),
        ("020-system-commands", host, collect_system_commands),
        ("030-cron", host, collect_cron),
        ("100-mariadb-snapshots", True, collect_mariadb_snapshots),
        ("110-mariadb-schema-and-usage", True, collect_schema_and_usage),
        ("120-mariadb-analysis-queries", True, collect_analysis_queries),
        ("125-mariadb-vector-indexes", True, collect_vector_indexes),
        ("127-mariadb-trigger-files", host, collect_trigger_files),
        ("130-mariadb-config-files", host, collect_config_files),
        ("140-mariadb-slow-log", True, collect_slow_log),
        ("200-native-summary", host, collect_native_system_summary),
        ("210-native-mariadb-summary", True, collect_native_mariadb_summary),
        ("220-native-duplicate-indexes", True, collect_native_duplicate_indexes),
        ("230-native-grants", True, collect_native_grants),
    ]


# ---------------------------------------------------------------------------
# Hardware
# ---------------------------------------------------------------------------
#
# Hardware identity is normalised at collection time into a single tab-separated
# key/value file, so the report has one parser regardless of the platform the
# collector ran on. Total memory feeds the buffer-pool-to-RAM ratio; without it
# that line silently disappears from the report.

GO_ARCH = {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


def _trimmed(ctx, args):
    out, error = ctx.command_output(args)
    return "" if error else out.strip()


def collect_hardware(ctx):
    facts = {}
    system = platform.system().lower()
    if system == "darwin":
        _hardware_darwin(ctx, facts)
    else:
        _hardware_linux(ctx, facts)

    if not facts.get("cpu_cores"):
        facts["cpu_cores"] = str(os.cpu_count() or "")
    machine = platform.machine().lower()
    facts["platform"] = f"{system}/{GO_ARCH.get(machine, machine)}"

    keys = ("platform", "os_name", "os_version", "kernel", "cpu_model",
            "cpu_cores", "memory_bytes", "disk_root_bytes", "disk_root_ssd")
    ctx.write("hardware", "".join(
        f"{k}\t{facts[k].strip()}\n" for k in keys if facts.get(k, "").strip()))


def _key_values(text, sep):
    for line in text.splitlines():
        name, found, value = line.partition(sep)
        if found:
            yield name.strip(), value.strip()


def _hardware_darwin(ctx, facts):
    facts["cpu_model"] = _trimmed(ctx, ["sysctl", "-n", "machdep.cpu.brand_string"])
    facts["cpu_cores"] = _trimmed(ctx, ["sysctl", "-n", "hw.ncpu"])
    facts["memory_bytes"] = _trimmed(ctx, ["sysctl", "-n", "hw.memsize"])
    facts["kernel"] = _trimmed(ctx, ["uname", "-sr"])

    for name, value in _key_values(_trimmed(ctx, ["sw_vers"]), ":"):
        if name == "ProductName":
            facts["os_name"] = value
        elif name == "ProductVersion":
            facts["os_version"] = value

    # Root filesystem size and whether it is solid state.
    for name, value in _key_values(_trimmed(ctx, ["diskutil", "info", "/"]), ":"):
        if name in ("Disk Size", "Volume Total Space"):
            size = _bytes_in_parens(value)
            if size and not facts.get("disk_root_bytes"):
                facts["disk_root_bytes"] = size
        elif name == "Solid State":
            facts["disk_root_ssd"] = value.lower()

    # Raw captures, for anyone who wants more than the normalised facts.
    for name, *args in (
        ("sw_vers", "sw_vers"),
        ("vm_stat", "vm_stat"),
        ("diskutil_info", "diskutil", "info", "/"),
        ("system_profiler_hardware", "system_profiler", "SPHardwareDataType"),
        ("sysctl_hw", "sysctl", "hw"),
    ):
        ctx.capture_command(name, args)


def _hardware_linux(ctx, facts):
    # x86 reports "model name"; ARM reports none of that, so count "processor"
    # lines for cores and fall back to lscpu for the model.
    try:
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as f:
            cpuinfo = f.read()
    except OSError:
        cpuinfo = ""
    cores = 0
    for name, value in _key_values(cpuinfo, ":"):
        if name == "processor":
            cores += 1
        elif name in ("model name", "Model", "Hardware", "cpu model"):
            if not facts.get("cpu_model") and value:
                facts["cpu_model"] = value
    if cores:
        facts["cpu_cores"] = str(cores)

    if not facts.get("cpu_model"):
        for name, value in _key_values(_trimmed(ctx, ["lscpu"]), ":"):
            if name == "Model name":
                if value and value != "-":
                    facts["cpu_model"] = value
                break

    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    fields = line.split()
                    if len(fields) >= 2:
                        facts["memory_bytes"] = str(int(float(fields[1]) * 1024))
                    break
    except (OSError, ValueError):
        pass

    try:
        with open("/etc/os-release", encoding="utf-8") as f:
            for name, value in _key_values(f.read(), "="):
                value = value.strip('"')
                if name == "NAME":
                    facts["os_name"] = value
                elif name == "VERSION_ID":
                    facts["os_version"] = value
    except OSError:
        pass

    facts["kernel"] = _trimmed(ctx, ["uname", "-sr"])


def _bytes_in_parens(value):
    """Pull the byte count out of "494.4 GB (494384795648 Bytes) (exactly ...)"."""
    while True:
        start = value.find("(")
        if start < 0:
            return ""
        end = value.find(")", start)
        if end < 0:
            return ""
        fields = value[start + 1:end].split()
        if len(fields) >= 2 and fields[1].lower() == "bytes" and fields[0].isdigit():
            return fields[0]
        value = value[end:]


# ---------------------------------------------------------------------------
# Operating system
# ---------------------------------------------------------------------------

SYSTEM_FILES = {
    "cpuinfo": "/proc/cpuinfo",
    "meminfo": "/proc/meminfo",
    "swappiness": "/proc/sys/vm/swappiness",
    "mounts": "/proc/mounts",
    "diskstats": "/proc/diskstats",
    "interrupts": "/proc/interrupts",
    "softirqs": "/proc/softirqs",
    "cmdline": "/proc/cmdline",
    "os-release": "/etc/os-release",
    "limits.conf": "/etc/security/limits.conf",
    "systemd-limits": "/proc/1/limits",
}

SYSTEM_COMMANDS = (
    ("hostnamectl", ["hostnamectl"]),
    ("uname", ["uname", "-a"]),
    ("uptime", ["uptime"]),
    ("lscpu", ["lscpu"]),
    ("lsblk", ["lsblk", "-a", "-o", "NAME,MAJ:MIN,SIZE,TYPE,FSTYPE,MOUNTPOINTS,MODEL,ROTA,SCHED,DISC-MAX"]),
    ("blkid", ["blkid"]),
    ("df", ["df", "-hT"]),
    ("free", ["free", "-m"]),
    ("sysctl", ["sysctl", "-a"]),
    ("dmesg", ["dmesg"]),
    ("lspci", ["lspci"]),
    ("ip_addr", ["ip", "addr"]),
    ("ip_route", ["ip", "route"]),
    ("ss", ["ss", "-s"]),
    ("netstat", ["netstat", "-s"]),
    ("numa", ["numactl", "--hardware"]),
    ("numastat", ["numastat", "-m"]),
    ("dmidecode", ["dmidecode"]),
    ("lvdisplay", ["lvdisplay"]),
    ("vgdisplay", ["vgdisplay"]),
    ("pvdisplay", ["pvdisplay"]),
    ("lvs_segments", ["lvs", "--segments"]),
)


def collect_system_files(ctx):
    for name, path in SYSTEM_FILES.items():
        ctx.capture_file(name, path)


def collect_system_commands(ctx):
    for name, args in SYSTEM_COMMANDS:
        ctx.log(f"capture command {name}")
        ctx.capture_command(name, args)
    if os.path.exists("/dev/mapper"):
        ctx.capture_command("dev_mapper", ["ls", "-alhs", "/dev/mapper"])


def collect_cron(ctx):
    parts = []
    for root in ("/var/spool/cron", "/etc/cron.d"):
        for dirpath, _, files in sorted(os.walk(root)):
            for name in sorted(files):
                path = os.path.join(dirpath, name)
                try:
                    with open(path, encoding="utf-8", errors="replace") as f:
                        parts.append(f"##### {path} #####\n{f.read()}\n")
                except OSError:
                    pass
    try:
        with open("/etc/crontab", encoding="utf-8", errors="replace") as f:
            parts.append(f"##### /etc/crontab #####\n{f.read()}\n")
    except OSError:
        pass
    ctx.write("crontabs", "".join(parts))


# ---------------------------------------------------------------------------
# MariaDB
# ---------------------------------------------------------------------------


def collect_mariadb_snapshots(ctx):
    for name, sql, mode in (
        ("mariadb_collect_start", "SELECT NOW()", "plain"),
        ("mariadb_version", "SELECT VERSION(), @@version_comment", "batch"),
        ("mariadb_variables", "SHOW GLOBAL VARIABLES", "plain"),
        ("mariadb_global_status", "SHOW GLOBAL STATUS", "plain"),
        ("mariadb_innodb_status", "SHOW ENGINE INNODB STATUS", "vertical"),
        ("mariadb_plugins", "SHOW PLUGINS", "batch"),
        ("mariadb_engines", "SHOW ENGINES", "batch"),
        # ALL: without it, a replica whose connections have names shows nothing.
        ("mariadb_replica_status", "SHOW ALL SLAVES STATUS", "vertical"),
        ("mariadb_master_status", "SHOW MASTER STATUS", "vertical"),
        # The account the collection ran as, and what it may see: the report
        # needs both to tell "none exist" from "not visible to this account"
        # (triggers need TRIGGER), and to recognise its own PROCESS grant.
        ("mariadb_current_user", "SELECT CURRENT_USER()", "plain"),
        ("mariadb_current_grants", "SHOW GRANTS", "plain"),
        ("mariadb_collect_end", "SELECT NOW()", "plain"),
    ):
        ctx.capture_query(name, sql, mode)


def collect_schema_and_usage(ctx):
    ctx.write("mariadb_schema", schema_ddl(ctx))

    datadir = ctx.scalar("SELECT @@datadir")
    if datadir:
        ctx.write("datadir", datadir + "\n")
        if ctx.host_info:
            ctx.capture_command("data_usage_raw", ["du", "-sh", datadir])
            ctx.capture_command("data_usage_innodb_raw",
                                ["find", datadir, "-name", "*.ibd", "-o", "-name", "ibdata*"])


def schema_ddl(ctx):
    """All object definitions, in place of `mariadb-dump --no-data`.

    Read through the shell's own session so that no client binary is needed on
    the server. Covers what the dump options did: tables, views, sequences,
    triggers, routines and events, for every schema the dump would include.
    """
    out = ["-- Schema definitions collected by the vibeDba MariaDB Shell plugin\n"]

    # Without TRIGGER and EVENT privileges SHOW TRIGGERS and information_schema.events
    # come back empty. Events are also in mysql.event, which SELECT covers; triggers
    # only in the data directory, readable when the collector runs on the server.
    file_triggers = {}
    if ctx.host_info:
        try:
            file_triggers = datadir_triggers(ctx)
        except OSError:
            pass

    def show(sql, column=1):
        _, rows = ctx.query(sql)
        return _text_value(rows[0][column]) if rows else ""

    def emit(label, sql, column=1):
        try:
            out.append(show(sql, column).rstrip(";\n") + ";\n\n")
        except Exception as error:
            out.append(f"-- ERROR reading {label}: {error}\n\n")

    def names(label, sql):
        # A database can be dropped while it is read: the others are still wanted.
        try:
            return ctx.query(sql)[1]
        except Exception as error:
            out.append(f"-- ERROR reading {label}: {error}\n\n")
            return []

    _, schemas = ctx.query("SHOW DATABASES")
    for (schema,) in schemas:
        if schema in ("information_schema", "performance_schema", "sys"):
            continue
        q = quote_identifier(schema)
        out.append(f"--\n-- Current Database: {q}\n--\n\n")
        emit(f"database {schema}", f"SHOW CREATE DATABASE {q}")
        out.append(f"USE {q};\n\n")

        tables = names(
            f"the tables of {schema}",
            "SELECT table_name, table_type FROM information_schema.tables "
            f"WHERE table_schema = '{_sql_string(schema)}' "
            "ORDER BY table_type = 'VIEW', table_name")
        for name, kind in tables:
            obj = f"{q}.{quote_identifier(name)}"
            if kind == "VIEW":
                emit(f"view {schema}.{name}", f"SHOW CREATE VIEW {obj}")
            elif kind == "SEQUENCE":
                emit(f"sequence {schema}.{name}", f"SHOW CREATE SEQUENCE {obj}")
            else:
                emit(f"table {schema}.{name}", f"SHOW CREATE TABLE {obj}")

        triggers = names(f"the triggers of {schema}", f"SHOW TRIGGERS FROM {q}")
        for row in triggers:
            emit(f"trigger {schema}.{row[0]}",
                 f"SHOW CREATE TRIGGER {q}.{quote_identifier(row[0])}", 2)
        if not triggers:
            for name, table, create in file_triggers.get(schema, []):
                out.append(f"-- trigger {name} on {table}, read from the data directory: "
                           "SHOW TRIGGERS needs the TRIGGER privilege\n")
                out.append(create.rstrip(";\n") + ";\n\n")

        routines = names(
            f"the routines of {schema}",
            "SELECT routine_name, routine_type FROM information_schema.routines "
            f"WHERE routine_schema = '{_sql_string(schema)}' ORDER BY routine_type, routine_name")
        for name, kind in routines:
            emit(f"{kind.lower()} {schema}.{name}",
                 f"SHOW CREATE {kind} {q}.{quote_identifier(name)}", 2)

        events = names(
            f"the events of {schema}",
            "SELECT event_name FROM information_schema.events "
            f"WHERE event_schema = '{_sql_string(schema)}' ORDER BY event_name")
        for (name,) in events:
            emit(f"event {schema}.{name}", f"SHOW CREATE EVENT {q}.{quote_identifier(name)}", 3)
        if not events:
            out.extend(_events_from_mysql_event(ctx, schema))
    return "".join(out)


def _events_from_mysql_event(ctx, schema):
    """CREATE EVENT statements rebuilt from mysql.event, for an account without
    the EVENT privilege that SHOW CREATE EVENT and information_schema need."""
    try:
        _, rows = ctx.query(
            "SELECT name, definer, status, interval_value, interval_field, execute_at, "
            "starts, ends, on_completion, body FROM mysql.event "
            f"WHERE db = '{_sql_string(schema)}' ORDER BY name")
    except Exception:
        return []
    out = []
    for name, definer, status, every, field, at, starts, ends, completion, body in rows:
        name, definer, field = _text_value(name), _text_value(definer), _text_value(field)
        user, _, host = definer.rpartition("@")
        if every is not None:
            value = _text_value(every)
            schedule = f"EVERY {value if '_' not in field else repr(value)} {field}"
            if starts is not None:
                schedule += f" STARTS '{_text_value(starts)}'"
            if ends is not None:
                schedule += f" ENDS '{_text_value(ends)}'"
        else:
            schedule = f"AT '{_text_value(at)}'"
        state = {"ENABLED": "ENABLE", "DISABLED": "DISABLE"}.get(
            _text_value(status), "DISABLE ON SLAVE")
        preserve = "PRESERVE" if _text_value(completion) == "PRESERVE" else "NOT PRESERVE"
        out.append(f"-- event {name}, rebuilt from mysql.event (times in UTC): "
                   "SHOW CREATE EVENT needs the EVENT privilege\n")
        out.append(f"CREATE DEFINER={quote_identifier(user)}@{quote_identifier(host)} EVENT "
                   f"{quote_identifier(name)} ON SCHEDULE {schedule} ON COMPLETION {preserve} "
                   f"{state} DO {_text_value(body).rstrip(';')};\n\n")
    return out


# ---------------------------------------------------------------------------
# Triggers from the data directory
# ---------------------------------------------------------------------------


def _decode_filename(ctx, name):
    """Undo the server's file-name encoding of identifiers: @0020 for a space, and forms of
    its own for other letters, such as @1ip for ö, which only the server can undo."""
    if re.fullmatch(r"[\w$#@-]*@[\w$#@-]*", name, re.A):
        decoded = ctx.scalar(f"SELECT CONVERT(_filename'{name}' USING utf8mb4)")
        if decoded:
            return decoded
    return re.sub(r"@([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), name)


def _unescape(text):
    codes = {"n": "\n", "t": "\t", "r": "\r", "0": "\0", "Z": "\x1a"}
    return re.sub(r"\\(.)", lambda m: codes.get(m.group(1), m.group(1)), text, flags=re.S)


_NAME_PART = r"(?:`(?:[^`]|``)+`|[^\s`(.]+)"
_IDENT = rf"({_NAME_PART}(?:\.{_NAME_PART})?)"


def _identifier(text):
    """The last part of a possibly schema-qualified, possibly quoted name."""
    last = re.findall(_NAME_PART, text)[-1]
    if last.startswith("`"):
        return last[1:-1].replace("``", "`")
    return last


def datadir_triggers(ctx):
    """Triggers in the data directory, as {schema: [(name, table, CREATE TRIGGER)]}.

    The server keeps each table's triggers in <datadir>/<schema>/<table>.TRG,
    which holds their definitions. Raises OSError when the data directory
    cannot be read, so a caller can tell "none" from "could not look"."""
    datadir = ctx.scalar("SELECT @@datadir")
    if not datadir:
        raise OSError("the data directory is unknown")
    found = {}
    for entry in sorted(os.listdir(datadir)):
        path = os.path.join(datadir, entry)
        # Not schemas: lost+found on a dedicated filesystem is readable by root only.
        if not os.path.isdir(path) or entry == "lost+found" or entry.startswith(("#", ".")):
            continue
        schema = _decode_filename(ctx, entry)
        for name in sorted(os.listdir(path)):
            if not name.endswith(".TRG"):
                continue
            with open(os.path.join(path, name), encoding="utf-8", errors="replace") as f:
                content = f.read()
            match = re.search(r"(?m)^triggers=(.*)$", content)
            if not match:
                continue
            for quoted in re.findall(r"'((?:[^'\\]|\\.)*)'", match.group(1)):
                create = _unescape(quoted)
                head = re.search(r"\bTRIGGER\s+" + _IDENT + r".*?\bON\s+" + _IDENT,
                                 create, flags=re.S | re.I)
                if not head:
                    continue
                found.setdefault(schema, []).append(
                    (_identifier(head.group(1)), _identifier(head.group(2)), create))
    return found


def collect_trigger_files(ctx):
    """Every trigger, read from the data directory, in the analysis-query format.

    An error line in place of the result says the directory could not be read,
    which the report shows as "not visible" rather than "none"."""
    header = "-----triggers read from the data directory (<schema>/<table>.TRG)=====\n"
    try:
        found = datadir_triggers(ctx)
    except OSError as error:
        ctx.write("mariadb_trigger_files", header + f"ERROR: {error}\n")
        return
    rows = [(schema, name, table) for schema in sorted(found)
            for name, table, _ in found[schema]]
    ctx.write("mariadb_trigger_files", header + format_batch(
        ["trigger_schema", "trigger_name", "event_object_table"], rows))


# ---------------------------------------------------------------------------
# Slow query log
# ---------------------------------------------------------------------------


def collect_slow_log(ctx):
    """Summarise the slow query log: statements grouped by their shape, with
    literals removed, ranked by total time.

    Read from mysql.slow_log when log_output includes TABLE, which works from
    anywhere; from the file when the collector runs on the server. Only the
    summary is kept: the log itself holds literal values from every query."""
    output = ctx.scalar("SELECT @@log_output").upper()
    path = ctx.scalar("SELECT @@slow_query_log_file")
    meta = {"slow_query_log": ctx.scalar("SELECT @@slow_query_log"),
            "log_output": output, "long_query_time": ctx.scalar("SELECT @@long_query_time")}
    summary = None
    if "TABLE" in output:
        meta["source"] = "mysql.slow_log"
        try:
            _, rows = ctx.query(slowlog.TABLE_SQL)
            summary = slowlog.summarize(slowlog.entries_from_rows(rows))
        except Exception as error:
            meta["error"] = str(error)
    if summary is None and "FILE" in output and path:
        if not os.path.isabs(path):
            path = os.path.join(ctx.scalar("SELECT @@datadir"), path)
        meta["source"] = path
        if not ctx.host_info:
            meta["error"] = ("the slow log is a file on the database server, and the "
                             "collector did not run there")
        else:
            try:
                lines, read, size = slowlog.read_tail(path)
                meta["bytes_read"], meta["file_size"] = str(read), str(size)
                summary = slowlog.summarize(slowlog.parse(lines))
            except OSError as error:
                meta["error"] = str(error)
    if summary is not None:
        columns, rows, stats = summary
        meta.update(stats)
        ctx.write("slow_log_summary",
                  f"-----slow query log statements by total time, from {meta['source']}=====\n"
                  + format_batch(columns, rows))
    ctx.write("slow_log_meta", "".join(
        f"{k}\t{str(v).replace(chr(9), ' ').replace(chr(10), ' ')}\n" for k, v in meta.items()))


def _sql_string(value):
    return str(value).replace("\\", "\\\\").replace("'", "''")


def _text_value(value):
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return "" if value is None else str(value)


def collect_analysis_queries(ctx):
    for name, sql in ANALYSIS_QUERIES:
        ctx.write(name, "-----" + sql + "=====\n" + ctx.query_text(sql, "batch"))


def collect_vector_indexes(ctx):
    # Vector index options (11.7+) are not exposed through information_schema:
    # the per-index DISTANCE appears only in SHOW CREATE TABLE. An index that
    # does not name one silently inherits mhnsw_default_distance, so two indexes
    # in the same server can rank by different metrics — which fails as subtly
    # wrong results rather than as an error. Capture the definitions on their
    # own so the report does not have to dig them out of the schema dump.
    try:
        _, tables = ctx.query(
            "SELECT DISTINCT table_schema, table_name FROM information_schema.statistics "
            "WHERE index_type='VECTOR'")
    except Exception:
        return
    parts = []
    for schema, table in tables:
        try:
            _, rows = ctx.query(
                f"SHOW CREATE TABLE {quote_identifier(schema)}.{quote_identifier(table)}")
        except Exception:
            continue
        parts.append(f"##### {schema}.{table} #####\n")
        for line in _text_value(rows[0][1]).splitlines():
            trimmed = line.strip()
            if "vector(" in trimmed or "VECTOR KEY" in trimmed.upper():
                parts.append(trimmed + "\n")
        parts.append("\n")
    if parts:
        ctx.write("mariadb_vector_indexes", "".join(parts))


def collect_config_files(ctx):
    for candidate in ("/etc/my.cnf", "/etc/mysql/my.cnf", "/etc/mysql/mariadb.cnf"):
        try:
            with open(candidate, encoding="utf-8", errors="replace") as f:
                content = f.read()
        except OSError:
            continue
        ctx.write(candidate.strip("/").replace("/", "_"), redact.config(content))
        _copy_includes(ctx, candidate, content)

    error_log = ctx.scalar("SELECT @@log_error")
    if error_log:
        if not os.path.isabs(error_log):
            error_log = os.path.join(ctx.scalar("SELECT @@datadir"), error_log)
        collect_error_log(ctx, error_log)
    ctx.capture_command("tmpdir_lsof_deleted",
                        "pidof mysqld mariadbd | xargs -r lsof -p | grep deleted", shell=True)


def collect_error_log(ctx, path):
    """The log's last lines, and every kind of message in it, counted, with the server's
    starts and crash recoveries: the tail alone can hold a single flood of one warning."""
    meta = {"source": path}
    try:
        lines, read, size = errorlog.read_tail(path)
        ctx.write("error_log_tail", "".join(line + "\n" for line in lines[-1000:]))
        meta["bytes_read"], meta["file_size"] = str(read), str(size)
        minutes = {}
        # Before the summary, which takes quoted parts out itself: a statement quoted in a
        # message has quotes of its own, and its password would be left outside them.
        columns, rows, stats = errorlog.summarize(redact.lines(lines), minutes=minutes)
    except OSError as error:
        ctx.write("error_log_tail", f"\nERROR: {error}\n")
        meta["error"] = str(error)
    else:
        meta.update(stats)
        ctx.write("error_log_summary",
                  f"-----error log messages by kind, from {path}=====\n"
                  + format_batch(columns, rows))
        columns, rows = errorlog.minute_rows(minutes)
        ctx.write("error_log_minutes",
                  f"-----error log errors and warnings per minute, from {path}=====\n"
                  + format_batch(columns, rows))
    ctx.write("error_log_meta", "".join(
        f"{k}\t{str(v).replace(chr(9), ' ').replace(chr(10), ' ')}\n" for k, v in meta.items()))


def _copy_includes(ctx, base_path, content):
    def capture(path):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                ctx.write("included_" + path.lstrip("/").replace("/", "_"),
                          redact.config(f.read()))
        except OSError:
            pass

    for line in content.splitlines():
        fields = line.split()
        if len(fields) != 2:
            continue
        if fields[0] == "!include":
            path = fields[1]
            if not path.startswith("/"):
                path = os.path.join(os.path.dirname(base_path), path)
            capture(path)
        elif fields[0] == "!includedir":
            try:
                entries = sorted(os.listdir(fields[1]))
            except OSError:
                continue
            for entry in entries:
                # The server reads only these. Anything else, such as an encryption key
                # kept beside them, is not configuration.
                if not entry.endswith(".cnf"):
                    continue
                path = os.path.join(fields[1], entry)
                if os.path.isfile(path):
                    capture(path)


# ---------------------------------------------------------------------------
# Summaries that replace the Percona Toolkit tools
# ---------------------------------------------------------------------------


def collect_native_system_summary(ctx):
    sections = (
        ("Kernel", ["uname", "-a"]),
        ("Uptime", ["uptime"]),
        ("CPU", ["lscpu"]),
        ("Memory", ["free", "-m"]),
        ("Filesystems", ["df", "-hT"]),
        ("Block Devices", ["lsblk", "-o", "NAME,SIZE,TYPE,FSTYPE,MOUNTPOINTS,MODEL,ROTA,SCHED"]),
        ("Network Addresses", ["ip", "addr"]),
        ("Network Routes", ["ip", "route"]),
        ("Sysctl VM", ["sysctl", "vm.swappiness", "vm.dirty_ratio",
                       "vm.dirty_background_ratio", "vm.overcommit_memory"]),
    )
    parts = []
    for title, args in sections:
        out, error = ctx.command_output(args)
        parts.append(f"##### {title} #####\n{out}")
        if error:
            parts.append(f"ERROR: {error}\n")
        parts.append("\n")
    ctx.write("native-system-summary", "".join(parts))


def collect_native_mariadb_summary(ctx):
    queries = (
        ("Version", "SELECT VERSION() version, @@version_comment version_comment, @@hostname hostname, @@port port, @@socket socket"),
        ("Important Variables", "SHOW VARIABLES WHERE Variable_name IN ('basedir','datadir','tmpdir','log_error','innodb_buffer_pool_size','innodb_log_file_size','innodb_flush_log_at_trx_commit','sync_binlog','max_connections','table_open_cache','open_files_limit','performance_schema')"),
        ("Important Status", "SHOW GLOBAL STATUS WHERE Variable_name IN ('Uptime','Threads_connected','Threads_running','Connections','Max_used_connections','Questions','Queries','Slow_queries','Created_tmp_disk_tables','Created_tmp_tables','Innodb_buffer_pool_reads','Innodb_buffer_pool_read_requests','Innodb_log_waits','Innodb_row_lock_waits')"),
        ("Schema Sizes", "SELECT table_schema, ROUND(SUM(data_length+index_length)/1024/1024/1024,2) total_gb, COUNT(*) tables FROM information_schema.tables WHERE table_schema NOT IN ('mysql','information_schema','performance_schema','sys') GROUP BY table_schema ORDER BY total_gb DESC"),
        ("Engine Counts", "SELECT engine, COUNT(*) tables FROM information_schema.tables WHERE table_schema NOT IN ('mysql','information_schema','performance_schema','sys') GROUP BY engine ORDER BY tables DESC"),
    )
    ctx.write("native-mariadb-summary", "".join(
        f"##### {title} #####\n{sql}\n{ctx.query_text(sql)}\n" for title, sql in queries))


# Compared here and not in SQL: joining information_schema.statistics with itself has the
# server open every table again for each index: 4 minutes for 3,000 tables.
INDEXES_SQL = (
    "SELECT table_schema, table_name, index_name, index_type, non_unique, column_name, "
    "collation, sub_part FROM information_schema.statistics "
    "WHERE table_schema NOT IN ('mysql','information_schema','performance_schema','sys') "
    "ORDER BY table_schema, table_name, index_name, seq_in_index")

DUPLICATE_COLUMNS = ["table_schema", "table_name", "duplicate_index", "covered_by_index",
                     "duplicate_columns", "is_unique"]


def _covers(longer, shorter, kind):
    """Whether an index on the columns `longer` serves every lookup one on `shorter` does.
    Each column is (name, sort order, prefix length or None for all of it)."""
    # Only a B-tree can be used by its first columns alone.
    if len(longer) < len(shorter) or (kind != "BTREE" and len(longer) != len(shorter)):
        return False
    return all(
        a[0] is not None and a[:2] == b[:2]
        and (b[2] is None or (a[2] is not None and a[2] <= b[2]))
        for a, b in zip(shorter, longer))


def duplicate_indexes(rows):
    """Rows for DUPLICATE_COLUMNS from the rows of INDEXES_SQL."""
    tables = {}
    for schema, table, index, kind, non_unique, column, order, prefix in rows:
        entry = tables.setdefault((schema, table), {}).setdefault(
            index, (kind, int(non_unique), []))
        entry[2].append((column, order, None if prefix is None else int(prefix)))
    return [
        (schema, table, name, other, ",".join(c[0] for c in columns), "NO" if non_unique else "YES")
        for (schema, table), indexes in tables.items()
        for name, (kind, non_unique, columns) in indexes.items()
        for other, (other_kind, _, other_columns) in indexes.items()
        if name != other and kind == other_kind and _covers(other_columns, columns, kind)]


def collect_native_duplicate_indexes(ctx):
    try:
        text = format_batch(DUPLICATE_COLUMNS, duplicate_indexes(ctx.query(INDEXES_SQL)[1]))
    except Exception as error:
        text = format_error(error)
    ctx.write("native-duplicate-indexes",
              "----- duplicate or left-prefix covered indexes -----\n" + text)


def collect_native_grants(ctx):
    try:
        _, users = ctx.query(
            # A role has no host, and asking for 'role'@'' is refused with error 1141.
            "SELECT IF(is_role='Y', QUOTE(user), CONCAT(QUOTE(user),'@',QUOTE(host))) "
            "FROM mysql.user ORDER BY user, host")
    except Exception as error:
        ctx.write("native-show-grants", f"\nERROR: {error}\n")
        return
    parts = []
    for (account,) in users:
        sql = f"SHOW GRANTS FOR {account}"
        parts.append(f"##### {sql} #####\n{ctx.query_text(sql, 'plain')}\n")
    ctx.write("native-show-grants", "".join(parts))


# ---------------------------------------------------------------------------
# Analysis queries — written as "-----<SQL>=====" followed by a -B result set.
# ---------------------------------------------------------------------------

ANALYSIS_QUERIES = (
    ("dataset", "SELECT CONCAT(ROUND(SUM(data_length)/(1024*1024*1024),2),'G') DATA, CONCAT(ROUND(SUM(index_length)/(1024*1024*1024),2),'G') INDEXES, CONCAT(ROUND((SUM(data_length)+SUM(index_length))/(1024*1024*1024),2),'G') TOTAL_SIZE FROM information_schema.TABLES"),
    ("top10_large_tables", "SELECT CONCAT(table_schema,'.',table_name) AS tbl, engine, table_rows, ROUND(data_length/1024/1024/1024,2) data_gb, ROUND(index_length/1024/1024/1024,2) index_gb, ROUND((data_length+index_length)/1024/1024/1024,2) total_gb FROM information_schema.TABLES ORDER BY data_length+index_length DESC LIMIT 10"),
    ("data_usage_by_schema", "SELECT table_schema, ROUND(SUM(data_length+index_length)/1024/1024/1024,2) total_gb, ROUND(SUM(data_length)/1024/1024/1024,2) data_gb, ROUND(SUM(index_length)/1024/1024/1024,2) index_gb FROM information_schema.tables WHERE table_schema NOT IN ('information_schema','mysql','performance_schema','sys') AND table_type <> 'VIEW' GROUP BY table_schema ORDER BY total_gb DESC"),
    ("data_usage_by_storage_engine", "SELECT engine, COUNT(*) tables, ROUND(SUM(data_length)/1024/1024/1024,2) data_gb, ROUND(SUM(index_length)/1024/1024/1024,2) index_gb, ROUND(SUM(data_length+index_length)/1024/1024/1024,2) total_gb FROM information_schema.TABLES WHERE table_type IN ('BASE TABLE','SYSTEM VERSIONED') AND table_schema NOT IN ('mysql','information_schema','performance_schema','sys') GROUP BY engine"),
    ("tables_without_primarykey", "SELECT t.table_schema, t.table_name, t.table_rows FROM information_schema.tables t LEFT JOIN information_schema.statistics s ON t.table_schema=s.table_schema AND t.table_name=s.table_name AND s.index_name='PRIMARY' WHERE s.table_name IS NULL AND t.table_type IN ('BASE TABLE','SYSTEM VERSIONED') AND t.engine='InnoDB'"),
    ("tables_with_partitions", "SELECT COUNT(*) partitions, table_schema, table_name, partition_expression FROM information_schema.PARTITIONS WHERE table_schema NOT IN ('mysql','information_schema','performance_schema','sys') GROUP BY table_schema, table_name, partition_expression HAVING COUNT(*) > 1"),
    ("mariadb_autoincrement_fill", "SELECT c.table_schema, c.table_name, c.column_name, c.data_type, c.column_type, t.auto_increment FROM information_schema.columns c JOIN information_schema.tables t USING (table_schema, table_name) WHERE c.extra='auto_increment' AND c.table_schema NOT IN ('mysql','information_schema','performance_schema','sys') ORDER BY t.auto_increment DESC"),
    ("mariadb_full_text", "SELECT table_schema, table_name, index_name, column_name FROM information_schema.statistics WHERE index_type='FULLTEXT' ORDER BY table_schema, table_name, index_name, seq_in_index"),
    ("mariadb_innodb_row_format", "SELECT table_schema, table_name, row_format FROM information_schema.tables WHERE engine='InnoDB'"),
    ("mariadb_innodb_free_space", "SELECT table_schema, table_name, ROUND(data_free/1024/1024,2) data_free_mb FROM information_schema.tables WHERE engine='InnoDB' AND data_free > 100*1024*1024"),
    ("non_local_root_accounts", "SELECT user, host FROM mysql.user WHERE user='root' AND host NOT IN ('localhost','127.0.0.1','::1')"),
    ("anonymous_accounts", "SELECT user, host FROM mysql.user WHERE user=''"),
    ("accounts_from_any_host", "SELECT user, host FROM mysql.user WHERE host='%' OR host=''"),
    ("pfs_hosts_blocked", "SELECT IP, HOST, COUNT_HOST_BLOCKED_ERRORS FROM performance_schema.host_cache WHERE COUNT_HOST_BLOCKED_ERRORS > 0"),
    ("pfs_tmp_to_disk", "SELECT schema_name, SUBSTR(digest_text,1,120) statement, count_star, sum_created_tmp_disk_tables, sum_created_tmp_tables FROM performance_schema.events_statements_summary_by_digest WHERE sum_created_tmp_disk_tables > 0 OR sum_created_tmp_tables > 0 ORDER BY sum_created_tmp_disk_tables DESC LIMIT 20"),
    # Where the server's time goes, and which statements read far more rows than
    # they return: a missing index shows as millions examined for a few sent.
    ("pfs_statements_by_time", "SELECT schema_name, SUBSTR(digest_text,1,300) AS statement, count_star, ROUND(sum_timer_wait/1e12,3) AS total_s, ROUND(avg_timer_wait/1e9,2) AS avg_ms, ROUND(max_timer_wait/1e9,2) AS max_ms, sum_rows_examined, sum_rows_sent, sum_rows_affected, sum_no_index_used, sum_no_good_index_used, sum_created_tmp_disk_tables, sum_sort_merge_passes, sum_errors, first_seen, last_seen FROM performance_schema.events_statements_summary_by_digest ORDER BY sum_timer_wait DESC LIMIT 25"),
    # Rows read through each index, and with none (index_name NULL), since the start. Unlike
    # the statement digests these count prepared statements too (MDEV-38103).
    ("pfs_index_reads", "SELECT object_schema, object_name, IFNULL(index_name, '') AS index_name, count_fetch FROM performance_schema.table_io_waits_summary_by_index_usage WHERE object_schema NOT IN ('mysql','performance_schema','information_schema','sys') AND count_fetch > 0 ORDER BY count_fetch DESC LIMIT 1000"),
    ("pfs_statements_by_rows_examined", "SELECT schema_name, SUBSTR(digest_text,1,300) AS statement, count_star, ROUND(sum_timer_wait/1e12,3) AS total_s, ROUND(avg_timer_wait/1e9,2) AS avg_ms, ROUND(max_timer_wait/1e9,2) AS max_ms, sum_rows_examined, sum_rows_sent, sum_rows_affected, sum_no_index_used, sum_no_good_index_used, sum_created_tmp_disk_tables, sum_sort_merge_passes, sum_errors, first_seen, last_seen FROM performance_schema.events_statements_summary_by_digest ORDER BY sum_rows_examined DESC LIMIT 15"),

    # Size on disk. information_schema.tables leaves out full-text indexes'
    # auxiliary tables (FTS_<table id in hex>_...) and vector indexes' hidden
    # tables (<table>#i#01), and can show next to nothing for a table whose large
    # columns are stored off-page. The tablespaces are what occupies disk and
    # competes for the buffer pool. Needs PROCESS.
    ("innodb_tablespaces", "SELECT ts.name AS tablespace, ts.file_size, ts.allocated_size, owner.name AS fts_owner FROM information_schema.innodb_sys_tablespaces ts LEFT JOIN information_schema.innodb_sys_tables owner ON ts.name LIKE '%/FTS\\_%' AND owner.table_id = CONV(SUBSTRING(SUBSTRING_INDEX(ts.name,'/',-1),5,16),16,10) ORDER BY ts.file_size DESC"),

    # Events from mysql.event, which SELECT covers: information_schema.events and
    # SHOW EVENTS need the EVENT privilege, which a read-only account lacks.
    # mysql.event stores times in UTC; the _local columns are in the session's
    # time zone, the server's own unless configured otherwise, as the charts are.
    ("mariadb_events", "SELECT db, name, status, IF(interval_value IS NULL, CONCAT('AT ', CONVERT_TZ(execute_at, '+00:00', @@session.time_zone)), CONCAT('EVERY ', interval_value, ' ', interval_field)) AS schedule, starts AS starts_utc, last_executed AS last_executed_utc, definer, on_completion, SUBSTR(body,1,300) AS body, CONVERT_TZ(starts, '+00:00', @@session.time_zone) AS starts_local, CONVERT_TZ(last_executed, '+00:00', @@session.time_zone) AS last_executed_local FROM mysql.event ORDER BY db, name"),

    # Object inventory. Counts of things the schema dump contains only as DDL
    # text, plus schemas that hold no tables and so never appear in a size query.
    ("object_counts", "SELECT 'schemas' AS object, COUNT(*) AS count FROM information_schema.schemata WHERE schema_name NOT IN ('mysql','information_schema','performance_schema','sys') UNION ALL SELECT 'base_tables', COUNT(*) FROM information_schema.tables WHERE table_type IN ('BASE TABLE','SYSTEM VERSIONED') AND table_schema NOT IN ('mysql','information_schema','performance_schema','sys') UNION ALL SELECT 'views', COUNT(*) FROM information_schema.views WHERE table_schema NOT IN ('mysql','information_schema','performance_schema','sys') UNION ALL SELECT 'routines', COUNT(*) FROM information_schema.routines WHERE routine_schema NOT IN ('mysql','sys') UNION ALL SELECT 'triggers_visible', COUNT(*) FROM information_schema.triggers WHERE trigger_schema NOT IN ('mysql','sys') UNION ALL SELECT 'events', COUNT(*) FROM mysql.event WHERE db NOT IN ('mysql','sys') UNION ALL SELECT 'sequences', COUNT(*) FROM information_schema.tables WHERE table_type='SEQUENCE' UNION ALL SELECT 'user_accounts', COUNT(*) FROM mysql.user UNION ALL SELECT 'estimated_rows', COALESCE(SUM(table_rows),0) FROM information_schema.tables WHERE table_schema NOT IN ('mysql','information_schema','performance_schema','sys')"),
    ("schemas_all", "SELECT s.schema_name, s.default_character_set_name, s.default_collation_name, COUNT(t.table_name) AS tables FROM information_schema.schemata s LEFT JOIN information_schema.tables t ON t.table_schema=s.schema_name AND t.table_type IN ('BASE TABLE','SYSTEM VERSIONED') WHERE s.schema_name NOT IN ('mysql','information_schema','performance_schema','sys') GROUP BY s.schema_name, s.default_character_set_name, s.default_collation_name ORDER BY s.schema_name"),

    # MariaDB feature adoption. Returns only what is in use; the report derives
    # "available but not in use" by subtracting from the known feature list.
    # information_schema only, so that an account without SELECT on mysql still
    # gets this; triggers and events there need TRIGGER and EVENT, so the report
    # adds them from mariadb_trigger_files and mariadb_events.
    # JSON columns are stored as LONGTEXT with a json_valid() CHECK constraint,
    # so they cannot be found through information_schema.columns.data_type.
    ("mariadb_features_in_use", "SELECT 'VECTOR columns' AS feature, CONCAT(table_schema,'.',table_name,'.',column_name) AS location FROM information_schema.columns WHERE data_type='vector' "
        "UNION ALL SELECT 'System-versioned tables', CONCAT(table_schema,'.',table_name) FROM information_schema.tables WHERE table_type='SYSTEM VERSIONED' "
        "UNION ALL SELECT 'Sequences', CONCAT(table_schema,'.',table_name) FROM information_schema.tables WHERE table_type='SEQUENCE' "
        "UNION ALL SELECT 'INET4/INET6/UUID columns', CONCAT(table_schema,'.',table_name,'.',column_name) FROM information_schema.columns WHERE data_type IN ('inet4','inet6','uuid') AND table_schema NOT IN ('mysql','information_schema','performance_schema','sys') "
        "UNION ALL SELECT 'JSON columns', CONCAT(constraint_schema,'.',table_name,'.',constraint_name) FROM information_schema.check_constraints WHERE check_clause LIKE '%json_valid%' AND constraint_schema NOT IN ('mysql','information_schema','performance_schema','sys') "
        "UNION ALL SELECT 'CHECK constraints', CONCAT(constraint_schema,'.',table_name,'.',constraint_name) FROM information_schema.check_constraints WHERE check_clause NOT LIKE '%json_valid%' AND constraint_schema NOT IN ('mysql','information_schema','performance_schema','sys') "
        "UNION ALL SELECT 'Generated columns', CONCAT(table_schema,'.',table_name,'.',column_name) FROM information_schema.columns WHERE is_generated<>'NEVER' AND table_schema NOT IN ('mysql','information_schema','performance_schema','sys') "
        "UNION ALL SELECT 'Compressed columns', CONCAT(table_schema,'.',table_name,'.',column_name) FROM information_schema.columns WHERE column_type LIKE '%COMPRESSED%' AND table_schema NOT IN ('mysql','information_schema','performance_schema','sys') "
        "UNION ALL SELECT 'Invisible columns', CONCAT(table_schema,'.',table_name,'.',column_name) FROM information_schema.columns WHERE extra LIKE '%INVISIBLE%' AND table_schema NOT IN ('mysql','information_schema','performance_schema','sys') "
        "UNION ALL SELECT 'Full-text indexes', CONCAT(table_schema,'.',table_name,'.',index_name,' (',GROUP_CONCAT(column_name ORDER BY seq_in_index SEPARATOR ', '),')') FROM information_schema.statistics WHERE index_type='FULLTEXT' AND table_schema NOT IN ('mysql','information_schema','performance_schema','sys') GROUP BY table_schema, table_name, index_name "
        "UNION ALL SELECT 'Spatial indexes', CONCAT(table_schema,'.',table_name,'.',index_name,' (',GROUP_CONCAT(column_name ORDER BY seq_in_index SEPARATOR ', '),')') FROM information_schema.statistics WHERE index_type='SPATIAL' AND table_schema NOT IN ('mysql','information_schema','performance_schema','sys') GROUP BY table_schema, table_name, index_name "
        "UNION ALL SELECT 'Vector indexes', CONCAT(table_schema,'.',table_name,'.',index_name,' (',GROUP_CONCAT(column_name ORDER BY seq_in_index SEPARATOR ', '),')') FROM information_schema.statistics WHERE index_type='VECTOR' AND table_schema NOT IN ('mysql','information_schema','performance_schema','sys') GROUP BY table_schema, table_name, index_name "
        "UNION ALL SELECT 'Triggers', CONCAT(trigger_schema,'.',trigger_name) FROM information_schema.triggers WHERE trigger_schema NOT IN ('mysql','sys') "
        "UNION ALL SELECT 'Views', CONCAT(table_schema,'.',table_name) FROM information_schema.views WHERE table_schema NOT IN ('mysql','information_schema','performance_schema','sys') "
        "UNION ALL SELECT 'Stored routines', CONCAT(routine_schema,'.',routine_name) FROM information_schema.routines WHERE routine_schema NOT IN ('mysql','sys') "
        "UNION ALL SELECT 'Events', CONCAT(event_schema,'.',event_name) FROM information_schema.events WHERE event_schema NOT IN ('mysql','sys') "
        "UNION ALL SELECT DISTINCT 'Partitioned tables', CONCAT(table_schema,'.',table_name) FROM information_schema.partitions WHERE partition_name IS NOT NULL AND table_schema NOT IN ('mysql','information_schema','performance_schema','sys') "
        "UNION ALL SELECT 'Page compression', CONCAT(table_schema,'.',table_name) FROM information_schema.tables WHERE create_options LIKE '%PAGE_COMPRESSED%' AND table_schema NOT IN ('mysql','information_schema','performance_schema','sys') "
        "UNION ALL SELECT 'Non-InnoDB engines', CONCAT(table_schema,'.',table_name,' (',engine,')') FROM information_schema.tables WHERE engine NOT IN ('InnoDB') AND engine IS NOT NULL AND table_type='BASE TABLE' AND table_schema NOT IN ('mysql','information_schema','performance_schema','sys')"),

    # Tables large enough that a missing secondary index means full scans.
    ("tables_without_secondary_index", "SELECT t.table_schema, t.table_name, t.table_rows, ROUND((t.data_length+t.index_length)/1024/1024,1) AS size_mb FROM information_schema.tables t WHERE t.table_type IN ('BASE TABLE','SYSTEM VERSIONED') AND t.table_schema NOT IN ('mysql','information_schema','performance_schema','sys') AND t.table_rows > 10000 AND NOT EXISTS (SELECT 1 FROM information_schema.statistics s WHERE s.table_schema=t.table_schema AND s.table_name=t.table_name AND s.index_name<>'PRIMARY') ORDER BY t.table_rows DESC"),

    # Security. mysql.user is a view over global_priv on MariaDB 10.4+.
    ("security_accounts", "SELECT user, host, plugin, password_expired, is_role FROM mysql.user ORDER BY user, host"),
    ("security_admin_grants", "SELECT user, host, CONCAT_WS(',', IF(Super_priv='Y','SUPER',NULL), IF(File_priv='Y','FILE',NULL), IF(Process_priv='Y','PROCESS',NULL), IF(Shutdown_priv='Y','SHUTDOWN',NULL), IF(Reload_priv='Y','RELOAD',NULL), IF(Create_user_priv='Y','CREATE USER',NULL), IF(Grant_priv='Y','GRANT OPTION',NULL)) AS admin_privileges FROM mysql.user WHERE user<>'root' AND is_role='N' AND (Super_priv='Y' OR File_priv='Y' OR Process_priv='Y' OR Shutdown_priv='Y' OR Reload_priv='Y' OR Create_user_priv='Y' OR Grant_priv='Y')"),
    # Only for plugins that keep a hash there: for PAM it is the name of a service, the same
    # for every account.
    ("security_shared_passwords", "SELECT GROUP_CONCAT(CONCAT(user,'@',host)) AS accounts, COUNT(*) AS sharing FROM mysql.user WHERE authentication_string NOT IN ('','invalid') AND plugin IN ('','mysql_native_password','mysql_old_password','ed25519') AND is_role='N' GROUP BY authentication_string HAVING COUNT(*) > 1"),
    # Accounts that log in with no password at all. Read from global_priv (10.4+)
    # because only it says whether an account is locked, as mariadb.sys is.
    # JSON_VALUE gives 1 for a JSON true.
    ("security_empty_passwords", "SELECT user, host, IFNULL(JSON_VALUE(priv,'$.plugin'),'mysql_native_password') AS plugin FROM mysql.global_priv WHERE IFNULL(JSON_VALUE(priv,'$.plugin'),'mysql_native_password') IN ('mysql_native_password','mysql_old_password') AND IFNULL(JSON_VALUE(priv,'$.authentication_string'),'') = '' AND IFNULL(JSON_VALUE(priv,'$.account_locked'),'') NOT IN ('1','true') AND IFNULL(JSON_VALUE(priv,'$.is_role'),'') NOT IN ('1','true') ORDER BY user, host"),
)
