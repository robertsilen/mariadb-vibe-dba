# Changelog

## Unreleased

In the repository, not yet in the released plugin. From a code review of the collector:

- Only the user who collects can read the files. They were readable by every user on the
  server, and in a shared `/tmp` someone else could have put a link where a file was to go.
- The server stops a query of the collector after 60 seconds, 10 during a metrics window
  (`queryTimeout`), and the collector waits at most 5 seconds for a locked table. There was no
  limit before.
- The check for redundant indexes took 4 minutes on a server with 3,000 tables, and now well
  under a second. It no longer calls an index redundant when the other one holds only a part
  of the column or sorts it the other way, or, for full-text indexes, has more columns.
- After a server restart or a killed connection, a metrics collection connects again and goes
  on. It used to write only errors for the rest of the window.
- `vmstat`, `mpstat` and `iostat` end by themselves if the shell is killed. They could go on
  writing until the disk was full.
- A replica whose connections have names was reported as "Not configured as a replica".
- A port on `localhost` that is an SSH tunnel or a container's no longer gives the report the
  wrong machine's memory, processors and disks.
- Two environment collections on the same day no longer end up in one directory.
- One database dropped during the collection no longer costs the definitions of all others.
- Accounts that log in through PAM are no longer said to share a password.
- In the slow log, a statement after an "administrator command" got that command's time.
- Triggers in databases with letters such as ö in their names are listed under the right name.
- The error log's last lines are read from its end; the whole file was read before.
- `cleanup` together with `package=false` is refused: it deleted the collection. The `name`
  option can no longer point outside the output directory.
- The README says what collecting costs the server, measured with and without it.
- Tests on real servers: `collector/tests/server/run.py` starts a MariaDB version in a
  container, collects under load and checks the files and the report. GitHub runs it at every
  push on 10.6, 10.11, 11.4, 11.8, 12.3 and 13.1.

## 1.2.0 — 2026-12-22

Passwords stay on the server. A collection held the password hash of every account:

- The collector takes passwords, password hashes and keys out before it writes anything, and
  puts `<removed>` in their place: the hashes in `SHOW GRANTS`, for every authentication
  plugin; password options in option files, cron jobs and the kernel command line; the
  `report_password` variable, which the server shows in clear text; and passwords in
  statements, events, routines, table options and connection strings. The report's
  security findings are the same, from new collections and from older ones.
- Only the `*.cnf` files of an included configuration directory are copied, as only those
  are read by the server. An encryption key file kept beside them was copied too.
- The README lists what a collection still holds that is sensitive, such as names and
  values from statements.
- Collections made before 22 December 2026 hold the hashes, and their reports can show a
  password written in an event, a cron job or a table option. Keep them to yourself, or
  collect again.

Tested on MariaDB 10.6, 10.11, 11.4, 11.8 and 12.3, which showed statements in the report
that were wrong:

- A query that failed could read as good news, such as "No InnoDB tables are missing a
  primary key", or a security finding could silently disappear. Section 1 now has a table,
  *Not collected*, with what could not be read, why, and what is lost without it. That
  covers metric queries too: without `PROCESS`, the process list shows only the
  collector's own sessions.
- "Refused at the limit: 0" while clients were getting "Too many connections". The server
  counts only some refusals, and the report now says so.
- "Not configured as a replica" was printed when the account was not allowed to ask.
- System-versioned tables were left out of the table count and of the checks for a missing
  primary key or secondary index. The collector asks for them now.
- `SHOW GRANTS` for a role failed on every version.
- The report crashed when the account could see only its own small database.
- Features the server does not have, such as `VECTOR` on 10.6, were listed as available but
  not in use, and sequences were called gap-free.
- The InnoDB status of 10.5 and older is understood, and its deadlock counter, which stays
  at 0, is no longer believed.
- Smaller ones: views counted as engine "NULL", "at the limit in 0 minutes", and "none
  read" for every table when Performance Schema is off.
- The README says which versions are tested, and how to connect when the server has no TLS
  or resolves no host names.

Left over from the fourth blind test, where agents had to read the raw collection or
misread the report:

- A stretch of several minutes gives when its peak was: "09:38–09:48 (peak 11.4k at 09:39,
  14.9×)". Two of three agents read the bracketed figure as the level of the whole stretch.
- New table, *Lock waits caught*: the sessions InnoDB's status showed waiting for a lock,
  with the table and index they waited on, how long, and the transactions open with row
  locks at the time as likely holders. All three agents grepped InnoDB status for this.
- *Deadlocks* gives the minutes each kind was seen, so kinds can be matched to the
  timeline's counts.
- The collector counts the error log's errors and warnings per minute and kind, and the
  report shows the metrics window's minutes: the order of a connection storm, which the
  first and last times of each kind do not give.
- Section 4 gives the window's own connection peak and the minutes at the limit, and how
  many refusals fell in the window. The server's peak is since its start.
- When the collector ran in a container (an overlay root file system), section 2 says
  that CPU, memory, disks and network are the whole host's, and the CPU stretch is marked
  *whole host*. `analysis.md` says high CPU alone then does not show that MariaDB used it.
- *Tables with no secondary index* gives the rows each table read through its primary key
  and with no index, from Performance Schema's per-index totals, which count prepared
  statements too. On the lab, `page_stats` was mostly read by its key but also scanned
  about twice, and `page_view_log`, which has no index at all, read 21 times over.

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

Gaps found by a blind AI analysis of that run, where the agent had only the skill and the
collection:

- Section 5 has a timeline: one row per minute for an hour's window, longer steps for
  longer windows. Each row has statements, sessions running and connected, rows read, disk
  reads, lock waits, deadlocks, refused connections, checkpoint age, CPU and the oldest
  transaction. The text report had only lowest, mean and highest values, so nothing in it
  had a time.
- The process list is shown. It was collected every minute but never read. The timeline
  names the statements each sample caught running, and a table lists them by shape, with
  literals replaced by `?`, the account, and how many sessions ran them at once.
- Transactions held open for 30 seconds or more are listed with their account, when they
  started, what they locked and changed, and whether the session was idle.
- Charts keep their peaks. A long window was drawn from every n-th sample, and the figures
  in the text report came from those too: the highest buffer pool read rate showed as
  21.7M/s when it was 60.1M/s. Figures now come from every sample, with the time of the
  highest, and drawing keeps the lowest and highest sample of every stretch.
- `SKILL.md` gives the right path to the report script, and writes the text report again
  with the annotations in it.
- The agent may recommend a variable that Appendix A does not list, once it has found it
  in `mariadb_variables`. The old rule took Appendix A for the full list and ruled out
  variables that exist, such as `max_statement_time`. Appendix A now has the timeouts and
  says it is a selection.

Gaps found by repeating that test:

- *Stretches that stand out* opens section 5: for each figure, when it was well above its
  usual level, and by how much. Both tests had missed that traffic doubled in a stretch
  where a slow statement was running too. The timeline also has `Selects/s`, and the
  history list when it grew long.
- *Statements with two speeds* takes the slow log's calls out of Performance Schema's totals.
  A statement whose plan changed showed a mean of 5.4 s; its calls had taken either 4 ms or
  9.4 s. The table also tells calls that read more rows from calls that waited.
- The collector samples Performance Schema's statement totals once a minute, and *Statements
  over time* shows when each statement ran more often than usual, or took longer. The process
  list catches only what is running at that instant, so it cannot say what a rise in short
  statements was. The section says so when the window was too short to judge, or when
  nothing stood out, so that an empty space does not read as "not collected". Tried on
  MariaDB 11.8 and 12.2.
- *Sessions by account* shows who held the connections, idle sessions included.
- The slow log and digest tables give the first and last time of each statement, and the
  number it has in the timeline.
- Appendix C has the statements that the tables cut short, in full where the process list
  caught them. Appendix D has the definitions of the tables that a statement or a finding
  names, so that advice on an index or a column can be exact.
- Annotations may use `` `code` ``, `**bold**`, list lines and code blocks. Single line
  breaks are kept. They were run together, and a command looked like the text around it.
- The logo shows again. Its files had been renamed upstream, so every report had a broken
  image. The link is now pinned to a commit.
- The report generator has tests: `python3 -m unittest discover collector/tests`.
- `references/analysis.md` asks for a cause for every stretch that stands out, and for one
  line that names the smaller findings left for later.

Found by a code review of that work, with input from other servers' output formats:

- Literal values no longer leak into the report through a comment or a quoted name. An
  apostrophe in `/* don't cache */` or in `` `customer's` `` made the next string a name
  and the name a string. Comments are left out, as in Performance Schema's digests, and
  a multi-row `INSERT` is one statement whatever its number of rows.
- A statement cut short is matched to a longer one only if it was cut at a length the
  collector cuts to. Before, any statement of 80 characters or more matched every longer
  one it began, so a query took another's slow log entries.
- *Statements with two speeds* skips a statement whose totals were emptied after the slow
  log began, and a log that keeps only one slow call in N. Slow calls that read 2 to 10
  times the rows are no longer said to have read "no more". The lead names what the log
  records when it is more than calls over `long_query_time`.
- *Transactions held open* takes the account from the process list. InnoDB prints host,
  address and user, any of which may be missing, and a TCP session showed as `127.0.0.1`.
- A stall now shows in *Stretches that stand out*: sessions and other gauges are judged on
  every step, not only on those with traffic.
- A gap in the samples is spread over the rows it covers instead of piled into the last.
  A sample cut short before `Uptime` no longer reads as a restart, and a compressed file
  cut short gives what it holds instead of stopping the report.
- First and last times keep their dates unless both fall on the window's day: one end
  on another day read as a few hours.
- Process list samples that failed, such as "Too many connections", no longer count as
  samples with nothing running. Replica worker threads are not an account.
- "other ×N" in the timeline is the most at once in one sample, not a sum of peaks from
  different samples.
- The collector's own statements are recognised as MariaDB 12 writes them.
- CPU in the timeline says its times are approximate where the tool printed none.
- One-line ```` ``` ```` code and bold around `code` work in annotations.
- Appendix C names each statement, lists every one the tables cut, and no longer merges
  a statement into a longer one it begins. Appendix D prefers the table a statement names
  with its schema, and handles names that need quoting.
- A process list that showed only the collector's own session says the account may lack
  `PROCESS`, instead of that nothing ran. A replica thread's `Time`, which can be its lag,
  no longer counts as a statement's longest run.
- A chart thinned to fit keeps the break at a restart instead of drawing across it.
- When the collector could not sample something, such as `vmstat` missing on the host,
  the report says what failed and which charts that leaves out. The charts were simply
  missing, which read like a quiet server.
- Unencrypted connections allowed (`require_secure_transport = OFF`) is LOW, not MEDIUM, on a
  server that listens on the loopback address only: the traffic never leaves the machine.
- `--pdf` prints the report to a PDF with a Chrome, Chromium or Edge on the machine. The
  print layout lets long notes and tables run across pages, so a note that did not fit no
  longer left half a page empty: the test report went from 70 pages to 29.
- Following transactions and building Appendix C no longer grow with the square of their
  input.

Found by a third blind test, on a new lab hour with the incidents at times nobody knew:

- A Performance Schema maximum of 18,446,744 s is shown as "–" with a note. It is 2^64
  picoseconds, a timer that wrapped for one call, not a duration, and the agents had to
  argue with a number the report presented as real.
- *Statements with two speeds* no longer shows the quick calls at 0.00 ms when the slow
  log's total is a little above Performance Schema's. It says they were each under
  `long_query_time`, which is all that is known.
- A cron job's statement that ran fewer times than the job was due, between its first and
  last call, is called out: in the test, the midnight run was refused in a connection
  storm, and no report line said so.
- Appendix D shows each table's triggers with its definition. Advice to widen a column
  that a trigger copies needs the trigger, and it was only in the raw schema dump.
- Section 2 shows the free space on the filesystem that holds the data directory.
- A peak of one connection above `max_connections` is explained: the slot kept for an
  account with CONNECTION ADMIN, which an application account with ALL PRIVILEGES can take.
- Refused and aborted connections in the error log keep their account, so they group by
  account. Grouped with the account as `?`, one example made all of them look like one
  user's.
- *Tables with no secondary index* says whether the statements that name each table used
  an index. A table only ever read by its key is not a finding.
- *Largest tables* marks with a dash what information_schema did not list, and says why.
- The text report drops the theme toggle and blank lines, and puts a separator between
  "AI ANALYSIS" and the author.
- Annotations may use `*italics*`, as the skill itself names report sections.
- `references/analysis.md`: say early when the data contradicts the interview (a restart
  or a rebuild nobody mentioned); write one line per event, not per stretch; a `SET
  GLOBAL` reaches only new connections, so a pool must be recycled; raising the buffer
  pool may go with the first query fix when all the data fits; a larger redo log with a
  small pool helps less, rather than flushing more.
- *Statements over time* says why it is empty: a collection from an older collector, or
  Performance Schema's totals came back empty.
- *Statements with two speeds* says that a statement whose calls were nearly all slow has
  one speed, and is not listed.
- The text report leaves out the charts' colour keys, which ran series names together.
- A stretch within one day names its date once, and tables keep a date and time on one line
  in print.
- When many statements ran as prepared statements (`Com_stmt_execute`), *Statements by total
  time* and *Statements over time* say that Performance Schema did not count them
  (MDEV-38103). Tried on MariaDB 11.8.10: a prepared UPDATE added nothing to the digest table,
  the same UPDATE as text did; MariaDB Connector/Python prepares INSERT, UPDATE and DELETE
  but not SELECT. In the lab 59% of all statements were prepared, among them every edit and
  every view-counter update, which is why no agent could name the bot's or the viral
  article's statements.
- The collector samples Performance Schema's table I/O totals once a minute
  (`table_io.out.gz`), and the report's new *Tables over time* lists when a table had far
  more rows read, inserted, updated or deleted than usual. They are counted where the storage
  engine is called, so prepared statements are in them.
- The metrics window says how much the collector wrote for it, and the error log and slow
  log sections give each file's size.

Found by a fourth blind test, three agents on a new lab hour:

- A statement is listed against a cron job only if it ran on at least a third of the job's
  runs. An `ALTER TABLE` run by hand twice, ten hours apart, each time just after a scheduled
  run, was credited to the job, with "38 runs did not get this far".
- When clients were refused at the connection limit, the report names a client leaving
  connections idle as a cause, and points to *Sessions by account* to tell idle from running.
- SKILL.md says where the flags are explained: both READMEs and each script's `--help`.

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
