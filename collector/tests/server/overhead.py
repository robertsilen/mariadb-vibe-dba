#!/usr/bin/env python3
"""What collecting costs the server: the same load with and without the collector.

    python3 collector/tests/server/overhead.py 12.3
    python3 collector/tests/server/overhead.py 12.3 --tables 3000 --connections 300

Eight clients keep the container busy. Prints the CPU time that a metrics window and one
environment collection took: in the server, by its own count for the collector's account,
and in the shell with its tools. Then pauses and resumes a second metrics collection every
three seconds, and compares the statements a second with and without it. Takes four minutes.
"""

import argparse
import re
import statistics
import sys
import time

from run import HERE, PLUGIN, Server, run

CLIENT = """awk -v seed=%d 'BEGIN { srand(seed); while (1) { r = rand()
  if (r < .8) printf "SELECT name, city FROM customer WHERE id = %%d;\\n", 1 + rand() * 50000
  else printf "UPDATE stock SET qty = qty - 1 WHERE id = %%d;\\n", 1 + rand() * 500 } }' \
| mariadb -uweb -pZZPLANT-shared shop > /dev/null 2>&1 &"""
IDLE = ("import time\nfrom mysqlsh import globals as g\n"
        "held = [g.shell.open_session() for _ in range(%d)]\ntime.sleep(3600)\n")
TABLE = ("CREATE TABLE t%d (id INT AUTO_INCREMENT PRIMARY KEY, a INT, b INT, c VARCHAR(50), "
         "KEY a (a), KEY ab (a, b), KEY c (c));INSERT INTO t%d (a) VALUES (1);")


def root(server, sql):
    return server.sh(f'mariadb -uroot -pZZPLANT-root -N -e "{sql}"').stdout.strip()


# The load drifts by itself, so neighbouring stretches are compared: with, without, without,
# with. [v] keeps pkill from finding this script.
SWITCH = """
all() { pkill -$1 -f '[v]ibeDba collect-metrics'; pkill -$1 'vmstat|mpstat|iostat'; }
count() { mariadb -uroot -pZZPLANT-root -N -e "SELECT variable_value, UNIX_TIMESTAMP(NOW(6)) FROM
  information_schema.global_status WHERE variable_name = 'QUESTIONS'"; }
for n in $(seq %d); do for signal in CONT STOP STOP CONT; do
  all $signal; echo $signal $(count) $(sleep 3; count); done; done; all CONT; true"""


def compare(output):
    """(statements a second without the collector, change with it, standard error)."""
    rates = {"CONT": [], "STOP": []}
    for line in output.strip().splitlines():
        signal, first, start, last, end = line.split()
        rates[signal].append((float(last) - float(first)) / (float(end) - float(start)))
    changes = [on / off - 1 for on, off in zip(rates["CONT"], rates["STOP"])]
    return (statistics.mean(rates["STOP"]), statistics.mean(changes),
            statistics.stdev(changes) / len(changes) ** .5)


def server_cpu(server):
    """CPU seconds the server has spent on the collector's account."""
    return float(root(server, "SELECT IFNULL(SUM(cpu_time), 0) FROM information_schema.user_statistics "
                              "WHERE user = 'collector'"))


def shell_cpu(output):
    """User and system seconds from bash's `time -p`: the shell and the tools it started."""
    return sum(float(s) for s in re.findall(r"(?m)^(?:user|sys) (\S+)$", output))


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("version")
    parser.add_argument("--tables", type=int, default=0, help="extra tables")
    parser.add_argument("--connections", type=int, default=0, help="extra idle connections")
    parser.add_argument("--seconds", type=int, default=60, help="the metrics window")
    parser.add_argument("--rounds", type=int, default=8, help="of 12 seconds, with and without")
    parser.add_argument("--no-build", action="store_true")
    args = parser.parse_args()
    tls = "--ssl-mode=DISABLED" if args.version.startswith("10.") else ""
    shell = f"mariadb-shell --no-defaults --socket=/run/mysqld/mysqld.sock {tls} "

    with Server(args.version, not args.no_build) as server:
        run("docker", "cp", HERE / "schema.sql", f"{server.name}:/schema.sql")
        server.sh("mariadb -uroot -pZZPLANT-root < /schema.sql; mkdir -p /root/.mariadb-shell/plugins")
        run("docker", "cp", PLUGIN, f"{server.name}:/root/.mariadb-shell/plugins/vibe_dba")
        root(server, "SET GLOBAL userstat = 1, GLOBAL max_connections = 2000, GLOBAL slow_query_log = 0, "
                     "GLOBAL sync_binlog = 0, GLOBAL innodb_flush_log_at_trx_commit = 0")
        if args.tables:
            tables = "CREATE DATABASE many; USE many;" + "".join(
                TABLE % (n, n) for n in range(args.tables))
            run("docker", "exec", "-i", server.name, "mariadb", "-uroot", "-pZZPLANT-root", input=tables)
        if args.connections:
            server.sh(f"cat > /idle.py <<'E'\n{IDLE % args.connections}E\n"
                      f"nohup {shell} --user=root --password=ZZPLANT-root --py -f /idle.py > /dev/null 2>&1 &")
        server.sh("\n".join(CLIENT % n for n in range(8)))
        time.sleep(8)

        collect = f"time -p {shell} --user=collector --password=ZZPLANT-collector -- vibeDba "
        out = server.sh(collect + f"collect-metrics /c --duration={args.seconds}s").stdout
        metrics = server_cpu(server), shell_cpu(out)
        started = time.monotonic()
        out = server.sh(collect + "collect-environment /c").stdout
        took = time.monotonic() - started
        environment = server_cpu(server) - metrics[0], shell_cpu(out)
        connections = root(server, "SELECT COUNT(*) FROM information_schema.processlist")
        cores = int(server.sh("nproc").stdout)
        # First with nothing to pause, for what the comparison shows by itself.
        control = compare(server.sh(SWITCH % args.rounds).stdout)
        server.sh(f"({collect} collect-metrics /c --duration=10m) > /dev/null 2>&1 &")
        time.sleep(3)
        compared = compare(server.sh(SWITCH % args.rounds).stdout)

    print(f"MariaDB {args.version}, {cores} cores, {args.tables} extra tables, {connections} connections")
    for what, (inside, outside), seconds in (("metrics window", metrics, args.seconds),
                                             ("environment", environment, took)):
        print(f"  {what}, {seconds:.0f} s: {inside:.2f} s of CPU in the server, {outside:.2f} s in the "
              f"shell and tools: {(inside + outside) / seconds:.1%} of one core")
    for what, (without, change, error) in (("with the metrics window", compared),
                                           ("with nothing, as a control", control)):
        print(f"  statements a second: {without:,.0f}, {change:+.1%} (± {error:.1%}) {what}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
