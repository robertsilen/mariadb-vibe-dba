# Changelog

## Unreleased

Gaps found by auditing a load-test server with problems planted on purpose.

- Auto-increment headroom reads the column's `data_type`. A `SMALLINT UNSIGNED` counter
  at 94.7 % showed as ~0 %, because `"int("` also matched `smallint(5)`. Columns past
  half their range are called out, and the table is sorted by how full each is.
- Accounts with no password are a security finding: CRITICAL when they can connect from
  other hosts to a server that listens on the network, HIGH otherwise. Locked accounts,
  such as `mariadb.sys`, are left out.
- The collecting account's own `PROCESS` grant, which the README asks for, is no longer
  a MEDIUM finding. Any other account whose only administrative privilege is `PROCESS`
  is LOW. The report names the account it was collected as.
- Triggers and events are no longer reported as "not in use" when the account cannot
  see them. Events come from `mysql.event`, with their schedule and last run; triggers
  from the data directory when the collector runs on the server. Otherwise the report
  lists them under *Not visible to this collection*, with the reason.
- Data size comes from the InnoDB tablespace files. `information_schema.tables` leaves
  out full-text indexes' auxiliary tables and vector indexes, and shows next to nothing
  for large off-page columns: on the test server it said 0.39 GB of 1.1 GB. Section 3
  compares the buffer pool with the on-disk size, and *Largest tables* shows what each
  table's full-text and vector indexes take.
- Statement digests are ranked by total time, with rows examined against rows sent per
  call and what went wrong (no index, temporary tables on disk, errors), plus the
  statements examining the most rows. The collector's own sampling is labelled.
- The slow query log is summarised when it is readable: from `mysql.slow_log`, or from
  the file when the collector runs on the server. Only statement shapes with literals
  removed leave the server.
- New charts: InnoDB history list length, and the age of the oldest open transaction
  from the per-minute InnoDB status. A long-running transaction shows in both.
- The features table lists a multi-column full-text index once, not once per column.
- Redundant indexes, those whose columns lead another index, are listed in section 6.
  They were collected but never shown. The check now pairs indexes of the same type only,
  so a B-tree index is not "covered" by a full-text one, and marks unique indexes.
- Cron jobs are listed in section 2, without the distribution's own housekeeping. Next to
  each job are the statements, from the slow log and the digests, whose first and last
  run both fell just after the job's scheduled times. The digest tables mark them too.
- New chart: InnoDB checkpoint age against its maximum. Section 3 gives the window's peak
  and the redo written in the busiest minute, and warns when the peak passes 75 %. Past
  7/8, InnoDB flushes as fast as it can.
- Tables with text columns not in utf8mb4, such as a latin1 table, are listed under
  *Legacy character sets*, read from the collected table definitions.
- "No index used" is left out for statements that examine under 1,000 rows per call. For
  statements with a derived table or CTE, the note says the flag may come from scanning
  it: Performance Schema sets it for a vector search that examines 40 rows per call.
- Event times are converted to the server's time zone, as the charts use. For older
  collections the columns stay UTC, and the note names the server's time zone.
- The busy/quiet verdict on the metrics window leaves out the collector's own sampling,
  about 2 statements a second. An idle server was reported as an active window, with
  "real work to measure". The note now gives the collector's rate, which still shows
  in the charts.

Gaps found by a 60-minute run on the same server:

- The error log is in section 2. The collector counts every kind of message in the whole
  log, with names and numbers replaced by `?`, and records the server's starts and crash
  recoveries. The report shows errors and warnings with their first and last time, and
  says when the last start followed a crash. A tail of 1,000 lines had held nothing but
  one connection storm's "Too many connections"; for collections that only have the
  tail, the report summarises it and says what it may be missing.
- Section 4 shows connections refused at the limit (`Connection_errors_max_connections`)
  and when connections peaked, and says so when clients were refused. Counters are no
  longer scaled to a daily rate on a server up for less than a day: an hour with one
  connection storm in it became "67292.3/day" aborted connects.
- Section 3 lists deadlocks: `Innodb_deadlocks`, and each distinct deadlock found in the
  per-minute InnoDB status, grouped by the statements and accounts involved, with which
  transaction was rolled back.
- When the server started shortly before the metrics window, the report says when, and
  no longer calls the window "typical of the server's usual state" by comparing it with
  a lifetime that is the window itself.
- `Created_tmp_disk_tables` leaves out the collector's own `SHOW GLOBAL STATUS`, which
  writes one temporary table to disk per sample: on the test server, 3,721 of 6,787.
  The note gives `tmp_table_size` and `max_heap_table_size`, and says that tables with
  TEXT or BLOB columns go to disk at any size.
- An account with `ALL PRIVILEGES ON *.*` is rated like a second root: CRITICAL from any
  host on a server that listens on the network, MEDIUM when local only. It was MEDIUM
  everywhere, under root@'%' at CRITICAL.
- Accounts of one user on several hosts sharing a password, and accounts whose password
  is MariaDB's `'invalid'` placeholder (unix_socket logins), are no longer reported as
  sharing a password hash.
- Compressed columns (`COMPRESSED`, 10.3+) are listed among the features in use, from
  the collector or, for older collections, from the table definitions.
- Full-text, spatial and vector indexes are listed with their columns.

## 1.1.0 — 2026-12-06

- The collector runs as two tools of the MariaDB MCP server,
  `vibe_dba.collect_environment` and `vibe_dba.collect_metrics`, in the extension
  group `vibe_dba`. Each runs as a background task with progress, and cancelling a
  metrics task keeps the shorter window. Needs MariaDB Shell 26.12.0 or later.
- The shell plugin installs from a plugin repository (`plugins.repositories.add`,
  `plugins.install('vibeDba')`), and `vibeDba.version()` reports its version.
  `scripts/build-plugin-package.py` builds the zip and the repository manifest.
- Vibe DBA has its own repository, `robertsilen/mariadb-vibe-dba`, with its history
  from MariaDB/skills.
- The repository is a Claude Code plugin, `vibe-dba@mariadb-vibe-dba`. It uses the
  `mariadb` MCP server of MariaDB's ai-plugins rather than starting its own, and
  `/vibe-dba:setup` makes that server offer the collector. Nothing in ai-plugins
  changes.
- `scripts/vibe-dba-setup.py` does the same for any agent: installs the shell plugin,
  adds `vibe_dba` to the served extension groups while keeping the others, and allows
  a collection directory. `--check` reports without changing anything.
- The output directory is the first argument:
  `vibeDba collect-metrics /tmp/collect --duration=10m`. `--outputDir` is gone.

## 1.0 — 2026-10-19

- The Go collector is replaced by a MariaDB Shell plugin, run as
  `mariadb-shell … -- vibeDba collect-environment` and `collect-metrics`. It keeps
  the file names and the `mariadb` client's output formats: run side by side against
  one server, every analysis-query file was byte-identical to the Go collector's.
