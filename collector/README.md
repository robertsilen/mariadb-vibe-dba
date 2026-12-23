# MariaDB Collector

The collector is a [MariaDB Shell](https://github.com/mariadb-corporation/mariadb-shell)
plugin, `shell-plugin/vibe_dba/`. It runs on the Python the shell bundles, connects
through the shell's own session, and needs nothing else on the server — no client
tools, no toolchain.

## Install

The plugin needs MariaDB Shell 26.12.0 or later; an older shell refuses to load it and
says which version it needs. Install the shell, then the plugin from its repository:

```sh
curl -fsSL https://github.com/mariadb-corporation/mariadb-shell/raw/main/install.sh | bash
mariadb-shell --no-defaults --py -e "plugins.repositories.add('https://raw.githubusercontent.com/robertsilen/mariadb-vibe-dba/main/mariadb-shell-plugins-manifest.json')"
mariadb-shell --no-defaults --py -e "plugins.install('vibeDba')"
```

The installer writes to `~/.local` and needs no root. Adding the repository shows what
it contains and asks you to type `yes`. `--no-defaults` keeps the shell from logging in
to a server first, which it does when your client settings hold a password.
`plugins.update('vibeDba')` fetches a newer version later, and
`plugins.uninstall('vibeDba')` removes it.

From a checkout of this repository, link the plugin instead, so edits take effect at
the next shell start:

```sh
mkdir -p ~/.mariadb-shell/plugins
ln -s "$(pwd)/shell-plugin/vibe_dba" ~/.mariadb-shell/plugins/vibe_dba
```

## Usage

The plugin registers a global `vibeDba` object with two collection functions. The
connection is the shell's own, so credentials, sockets, TLS and the credential store
work as usual. The first argument is the directory to write under:

```sh
mariadb-shell collector@localhost -- vibeDba collect-environment /tmp/collect
mariadb-shell collector@localhost -- vibeDba collect-metrics /tmp/collect --duration=10m
```

From the shell's Python mode the same calls are
`vibeDba.collect_environment('/tmp/collect')` and
`vibeDba.collect_metrics('/tmp/collect', duration='10m')`. `\? vibeDba` lists every
option, and `vibeDba.version()` gives the plugin version. Each call returns the path it
wrote, whether operating-system data was collected, and whether any collector failed.

| Argument or option | Default | |
|---|---|---|
| output directory | current directory | Each run writes `<host>_environment_<timestamp>/` or `<name>_metrics_<timestamp>/` under it |
| `duration` | `5m` | Metrics only. `10m`, `1h30m`, `90s`, plain minutes, or `ctrlc` |
| `hostInfo` | `true` | Collect OS data. Skipped automatically when the server is not on this host |
| `replication` | `false` | Metrics only. Also sample `SHOW ALL SLAVES STATUS` every second |
| `queryTimeout` | `60`, metrics `10` | Seconds after which the server stops a query of the collector. `0` is no limit |
| `name` | server hostname | Metrics only. Name used in the output directory |
| `package` | `true` | Write a `.tgz` beside the directory |
| `cleanup` | `false` | Remove the directory, keeping only the `.tgz`. Refused together with `package=false` |
| `verbose` | `false` | Print each collector as it runs |

Only the user who runs the shell can read what it writes: the directory has mode 0700, the
files and the `.tgz` 0600. Collect as the user who will fetch the package, or change its
owner afterwards.

The collector sets two limits for its own session and changes no other setting.
`max_statement_time` is the `queryTimeout` above, and `lock_wait_timeout` is 5 seconds, so
that it does not queue behind an `ALTER TABLE`. A lower limit the server already has stays.
What a stopped query leaves out is listed in the report under *Not collected*. If the server
restarts during a metrics window, or someone kills the connection, the collector connects
again and goes on; over MCP it cannot, as the connection is the MCP server's.

`duration='ctrlc'` only works from Python mode: the command-line integration (`--`)
does not pass Ctrl-C to plugins, and an agent cannot send one, so give it a fixed
duration.

## Agents: the MCP tools

Both collection functions are also tools of the
[MariaDB MCP Server](https://github.com/mariadb-corporation/mariadb-shell), in the
extension group `vibe_dba`: `vibe_dba.collect_environment` and
`vibe_dba.collect_metrics`. Installing the plugin does not serve them. The setup
script installs the plugin from this checkout if needed, turns the group on, and allows
the directory the agent may write collections to:

```sh
python3 scripts/vibe-dba-setup.py --check          # report only
python3 scripts/vibe-dba-setup.py /tmp/collect
```

By hand, the second step is `mariadb-shell -- mcp setup --extensionGroups=vibe_dba
--addPaths=/tmp/collect`, but `--extensionGroups` replaces the list of served groups,
so name any that `mcp setup --show` already lists. The script keeps them.

A running MCP server keeps its tools until it restarts. The agent then opens a
connection with `db.connect` and passes its `connection_id`, an `output_dir` and the
options above as `options`. Each call starts a background task and returns its id at
once; the agent follows it with `task.get`, which shows progress, and gets the same
result as the shell call when it ends. Cancelling a metrics task with `task.cancel`
stops sampling and keeps the shorter window. A directory outside the allowed paths is
refused, after the server asks the user whether to trust it.

The group is not called `dba`: the MCP server reserves that name for its own tools.
A multi-tenant MCP server serves no extension groups, so agents reach these tools only
through a server for a single user.

## Publishing a version

`scripts/build-plugin-package.py` reads `VERSION` from `shell-plugin/vibe_dba/common.py`
and writes the plugin zip to `dist/` and the repository manifest to the root of the
repository:

```sh
python3 scripts/build-plugin-package.py
gh release create v1.1.0 dist/vibe_dba-1.1.0.zip --repo robertsilen/mariadb-vibe-dba \
  --prerelease --target main --title "Vibe DBA 1.1.0"
```

Upload the zip before pushing the manifest that points at it. Bump `VERSION` for every
release, so `plugins.update()` sees it, together with the version in
`.claude-plugin/plugin.json`. `--base-url` and `--manifest-url` move both to another
host, for example when the repository moves.

OS data is read from the host the shell runs on, so it only describes the database
server when the two are the same machine. The plugin takes them to be the same when it is
connected through a socket, when `@@hostname` is this host's name, or, for `localhost`,
when the server's data directory exists here: a port on `localhost` alone can be an SSH
tunnel or a container's. Otherwise it skips OS data and says so. A `collector` file in each output records the
plugin and shell versions and whether OS data was collected.

## What it collects

`collectEnvironment` runs once: hardware identity, OS files and commands, cron,
configuration files and the error log tail, version, variables, status, engines and
plugins, replication status, every object definition (`SHOW CREATE`), sizes, the
analysis queries, vector index definitions, duplicate indexes and grants. It also records
the account it ran as and that account's grants, reads triggers from the data directory
(which SQL shows only to an account with `TRIGGER`), and summarises the slow query log by
statement shape, from `mysql.slow_log` or, on the server, from the file. Only that
summary leaves the server, with literals replaced by `?`; the log itself does not
(`vibe_dba/slowlog.py`). On the server it also counts every kind of message in the error
log, with the server's starts and crash recoveries, and the errors and warnings of each
kind per minute over the last day that had any (`vibe_dba/errorlog.py`): the tail alone
can hold nothing but one flood of the same warning. When Performance Schema is on, it
also reads the rows each table has read through each index, and with none, since the
server started.

`collectMetrics` samples over the window: `SHOW GLOBAL STATUS` and
`information_schema.INNODB_METRICS` every second, `SHOW ENGINE INNODB STATUS` and
`SHOW FULL PROCESSLIST` every minute, and, when Performance Schema is on, the totals of
the 100 heaviest statements and the rows read and written per table every minute, plus `vmstat`, `mpstat`, `iostat -mx` and
`/proc/diskstats` on Linux. Every SQL sample is preceded by a `#TS` timestamp line.

Query results are written in the `mariadb` client's output formats (`-B`, `-N -B`,
`\G`), one file per query, so the raw files are readable without this tool. Percona
Toolkit is not required: the `pt-summary`, `pt-mysql-summary`,
`pt-duplicate-key-checker` and `pt-show-grants` roles are covered by the
`native-*` collectors.

## What is taken out

Everything collected passes through `vibe_dba/redact.py` before it is written. It replaces
a secret by `<removed>` and keeps what is around it:

| Where | What |
|---|---|
| `mariadb_current_grants`, `native-show-grants` | The hash or authentication string of every plugin. `IDENTIFIED BY PASSWORD` and `IDENTIFIED VIA <plugin> USING` stay, so an account with a password still differs from one without. An empty string and the server's own `invalid` stay too |
| `etc_*`, `included_*` | The value of password, passphrase, token and key options, `wsrep_sst_auth` and `file_key_management_filekey`, in commented-out lines too. From an `!includedir`, only the `*.cnf` files the server reads are copied |
| `mariadb_variables` | `report_password`, which the server shows in clear text, and other variables that hold a secret |
| `crontabs`, `cmdline`, `dmesg` | `--password=`, `-p<password>`, `MYSQL_PWD=` and similar variables, `curl -u user:<password>` |
| Statements: the process list, InnoDB status, error log, events, routines and other definitions | `IDENTIFIED BY '...'`, `PASSWORD('...')`, `MASTER_PASSWORD='...'`, and a string given to anything whose name ends in password, secret or token |
| Table options, any text | `scheme://user:<password>@host`, Spider's and CONNECT's password options |

It knows where secrets are written, not what they look like, so these can remain:

- a password in a comment, as a plain argument to a script in a cron job, under a name
  that does not say what it is, or in a format of an application's own;
- encryption keys written into statements or routines, as in `AES_ENCRYPT(name, 'key')`;
- every other literal value in the process list, InnoDB status (with the rows of the last
  deadlock), the error log's tail, and the definitions of views, routines, triggers and
  events. The slow log summary and the statement digests hold none;
- names: hosts, IP and network addresses, accounts, schemas, tables, columns and paths, and
  serial numbers in `dmidecode` or `system_profiler_hardware`.

When in doubt it takes out too much: a comparison such as `password <> 'x'` in a table
definition loses its value too.

## Reports

Create an HTML report from a collection directory or package:

```sh
python3 scripts/mariadb-report.py /tmp/collect -o report.html
python3 scripts/mariadb-report.py /tmp/collect/host_metrics_2026-06-26_10-00-00.tgz -o report.html
```

If no path is provided, the script asks for one. Given a parent directory, it finds
both collections underneath it.

`--text` also writes the report as plain text, for a terminal or an agent. Each chart
becomes a table of its lowest, mean, 95th percentile and highest value, with the time of
the highest. `--max-points` limits how many points each line in a chart is drawn with
(default 900, 0 for all). Thinning keeps the lowest and highest sample of every stretch,
and all figures come from every sample.

## Adding Collectors

For a one-off collector, add a `(name, enabled, function)` entry to `collectors()` in
`shell-plugin/vibe_dba/environment.py`; entries run in order and a failure is logged to
`collector-errors.log` without stopping the run. For a sampled stream, add an entry to
`SQL_STREAMS` in `shell-plugin/vibe_dba/metrics.py`. Render query results with
`ctx.query_text()`, which matches the `mariadb` client's formats. Write through
`ctx.write()`, `ctx.capture_file()` or a stream, which take passwords out; if the new data
holds secrets in another form, add it to `vibe_dba/redact.py` with a line in
`tests/test_redact.py`.

## Tests

```sh
python3 -m unittest discover -s collector/tests       # a second
python3 collector/tests/server/run.py 12.3            # two minutes, needs Docker
```

The unit tests check the report script and the removal of passwords against collections made
up for the purpose. They answer the collector's queries themselves, so they cannot show that
a server refuses one. `tests/server/run.py` does: it starts the MariaDB version you name in a
container, collects under a small load as the account in the main README and as one that may
see a single database, and checks the files and the reports, with passwords planted to see
that none come out. It also kills the collector's connection and has the server stop its
queries. GitHub runs both at every push, the second on every maintained long-term
version, 10.6 and the newest rolling release. `tests/server/overhead.py` measures what
collecting costs the server; run it by hand, on a machine with nothing else to do.
