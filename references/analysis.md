# Analysis reference

*Last updated: 2026-12-17*

Read this when writing the analysis in step 6 of `SKILL.md`. It covers how to weigh
a finding, what order to recommend fixes in, which correlations are worth attempting,
and which widely repeated advice is wrong on modern MariaDB.

Assume **11.8 LTS** unless the report says otherwise. The report states the actual
version — use it.

> **Read this file in full.** Do not `head` it; the constraints below are load-bearing.

## Hard limits — never conclude these

- **Nothing from a window the report called too short.** Say what you would need.
- **Nothing about query performance with Performance Schema off**, beyond what the
  aggregate counters support.
- **No OS or disk conclusion when the collector ran away from the server** (Appendix B
  says so) or on macOS.
  Those collectors produce nothing, and their absence is not evidence of health.
- **Never a clean bill of health from a quiet window.** "Nothing alarming appeared in
  this 10-minute window, which was idle" is honest; "your database is healthy" is not.
- **No recommendation whose variable does not exist on this server.** See below for how
  to check.

## Before recommending a change

**Check the definition before recommending an index or a column change.** Appendix D holds
`CREATE TABLE` for the tables the report talks about, and Appendix C the statements that the
tables cut short. Use them to write the exact `ALTER TABLE` or rewrite.

**Check the variable exists on that server.** Appendix A of the report lists the most
used variables, not all of them, so one missing there may still exist. Look it up in the
`mariadb_variables` file of the environment collection, which holds every variable with
its value:

```sh
grep -rh --include=mariadb_variables '^max_statement_time' /tmp/collect
```

In a `.tgz` package, use `tar -xzOf <package> --wildcards '*/mariadb_variables'` with GNU
tar, or the same without `--wildcards` on macOS. If the variable is absent from that file
too, it does not exist on that server, and recommending it makes the whole audit look
untrustworthy.

This matters more than usual here, because most published MySQL and MariaDB tuning
advice — including everything written before about 2020 — refers to variables that
modern MariaDB has removed.

### Advice that is dead on modern MariaDB

| Old advice | Reality |
|---|---|
| "Set `innodb_buffer_pool_instances` to 2–8 to reduce contention" | Deprecated and ignored from **10.5.1**, removed in **10.6.0**. The buffer pool is a single instance regardless of size. Never recommend it |
| "Convert tables to the Barracuda file format" | `innodb_file_format` no longer exists. Antelope/Barracuda is gone; row format is set per table |
| "Tune `innodb_log_files_in_group`" | Removed. There is one redo log |
| "Set `innodb_change_buffering=all`" | Default became `none` in **10.5.15**, deprecated **10.9**, removed in **11.0.0** |
| "Disable `innodb_adaptive_hash_index`" | Already `OFF` by default since **10.5**. Check before recommending |
| "Set `innodb_stats_on_metadata=OFF`" | Already `OFF` by default. Check before recommending |
| "Disable the query cache" | Still exists in MariaDB (unlike MySQL 8.0, which removed it), but `query_cache_type` already defaults to `OFF`. Only a finding if someone switched it on |

> Verify anything version-dependent against [mariadb.com/docs](https://mariadb.com/docs).
> The consulting material this tool draws on is MySQL 5.5/5.6-era and much of its
> tuning advice is now either default behaviour or impossible.

## Weighing a finding

Severity is not a property of the setting. It is:

**impact if it bites × likelihood it bites here × how much it costs to fix**

The same value is a different finding on different servers. `innodb_buffer_pool_size`
at 128 MB is critical on a 200 GB dataset serving production traffic, and irrelevant
on a 600 MB development database. **State the context you are judging against**, then
judge.

### Context that changes severity

| Signal in the report | Effect on judgement |
|---|---|
| Dataset size vs buffer pool size | The single most useful ratio. A pool larger than the data means most buffer-pool advice is moot |
| Peak connections vs `max_connections` | 4% used means connection tuning is noise; 90% means it is urgent |
| Uptime | A server up 3 days has counters that mean little. Say so. When it started just before the metrics window, the overview says when, and its lifetime counters are that window's |
| Read/write mix | Durability and redo-log findings matter far more on write-heavy systems |
| Window activity level | A quiet window cannot support a workload conclusion, whatever else you saw |
| Development vs production | Downgrade practical risk, but say the habit matters — that is how it reaches production |

Do not invent a severity scale for performance findings. The report already ranks
**security** findings as CRITICAL/HIGH/MEDIUM/LOW; reuse those, and for everything
else express priority through the order of your Next Steps.

## Order of recommendations

Some fixes make things worse in the wrong order. Getting the sequence right is a
large part of what the analysis is for.

**Known chains:**

1. **Buffer pool before redo log.** A larger `innodb_log_file_size` lets changed pages
   wait longer before they must be written, but a small buffer pool has to write them
   out anyway to make room, so on its own the larger log helps far less than it seems.
   Pool first, then log.
2. **Storage and filesystem before flush tuning.** `innodb_flush_neighbors=0` and
   raised `innodb_io_capacity` assume the storage can take it. On slow or shared
   disks they make things worse.
3. **Schema and indexes before memory tuning.** A table doing full scans because it
   lacks an index will consume any buffer pool you give it. Fix the scan, then size
   the cache — see `mariadb-query-optimization`. One exception: when all the data fits
   in the memory you can give the pool, raising it is dynamic and cheap and may go in
   with the first query fix. Say that it hides the scans rather than fixing them.
4. **Performance Schema before query-level work.** Without it there is no statement
   profiling, so any claim about *which* queries are slow is guesswork. Enabling it
   needs `performance_schema=ON` in the configuration file and a **restart**.
5. **A verified backup before anything risky.** If the report shows no binary log and
   no evidence of backups, that comes before tuning.
6. **Version upgrade before features that need it.** Do not recommend `VECTOR`
   (11.7+) or `UUID` columns (10.10+) to a server on 10.6 without saying an upgrade
   comes first.

**Always state the cost:**

- Dynamic and reversible — `SET GLOBAL`, testable immediately, low risk. Prefer these.
  A `SET GLOBAL` of a variable that also has a session value (`idle_transaction_timeout`,
  `max_statement_time`, the `optimizer_*` settings) reaches only connections opened
  after it. Behind a connection pool, say the pool has to be recycled.
- Needs a restart — `performance_schema`, `innodb_buffer_pool_size` on older
  versions, most `my.cnf` work. Say a maintenance window is required.
- Needs a rebuild or migration — row format changes, engine changes, adding indexes
  to large tables. Give the rough cost and point at online DDL options.

**When the data contradicts what you were told, say so early.** A restart, a table rebuild
or a job that nobody mentioned in the interview is often the most useful finding: the
owner's picture of the server is what is wrong. Name it, with the time and the evidence,
and ask who did it rather than assume it was routine.

## Correlations worth attempting

This is the work no rule engine can do. The collection contains several artefacts
that nothing in the report joins together — look across them.

**Work from *Stretches that stand out* and the *Timeline* in section 5.** The first lists
when each figure was well above its usual level; the second has the rows behind it. **Give
every stretch in that list a cause, or say that the report does not show one.** Two or three
figures that rise together are usually one event: write one line per event, naming the
stretches it explains, not one line per row of the list. For each, note when it starts and ends,
and ask what else changed in the same rows:

- *Statements/s*, *Selects/s*, *Writes/s* and *New connections* are demand: more work
  arrived. Say so in your account of that stretch, with the numbers, even when a slow
  statement is the bigger cause. A server that copes at one level of traffic and not at
  twice that level has two causes, and the reader can act on both.
- *Running* up with *Statements/s* flat or down means each statement takes longer.
- *Index rows/s* and *Scan rows/s* say how much reading the statements cause; *Disk
  reads/s* how much of it the buffer pool could not serve; *CPU* whether the host has
  anything left. If section 2 says the collector ran in a container, CPU and memory are the
  whole host's: an application or other containers on the same host use them too, so
  high CPU alone does not show that MariaDB used it.
- *Caught running* names the statements, numbered in the table below the timeline. Compare
  the rows inside a stretch with those outside it: a statement present in both is not
  what changed, though there may be more of it. It is a sample at one instant, so a
  statement missing from a row may still have run.
- A long stretch may hold two incidents, or one that started before another ended. Check
  that one cause explains every column that moved, and look for a column that starts or
  stops in the middle of it.

*Statements over time*, when the collection has it, settles what the process list cannot: it
counts every call. A statement listed under *More calls* is what the extra traffic was. One
listed only under *Slower* ran as often as before and is a victim or a changed plan, not the
source of the load. The same statement read more often can be two different incidents: many
different rows (disk reads rise with it) or one row read over and over (disk reads do not, and
an update of that row may show as lock waits). If the report notes that many statements ran as
prepared statements, Performance Schema did not count them, and the statement tables miss
them however often they ran: a burst of writes with no statement under *More calls* is likely
one of them. *Tables over time* counts those too: it shows which table had more rows read,
inserted or updated, though not which statement did it. Name the statement from the slow log,
the process list or the deadlock records, and say when only the table is known.

For the exact second of a peak, see *Max at* in the chart tables of the text report. For when
a statement began to be slow, see the first and last times in the slow log table. Those are
when a call started; the digests' last time is when one ended.

**Do not reason from a mean without checking *Statements with two speeds*.** It splits a
statement's slow calls from all the others. If the slow ones read far more rows, either the
execution plan changes or some values match far more than others: ask for an `EXPLAIN` taken
while it is slow. If they read no more rows, they waited, for a lock or for CPU, and the
cause is whatever held them up.

| Pattern | How to spot it |
|---|---|
| **A periodic spike caused by a scheduled job** | A metric spiking at regular intervals, matched against *Scheduled jobs (cron)* in section 2 and *Scheduled events* in section 8. The cron table names statements whose runs fell just after a job's times, and the digest tables mark them; that match is the evidence. A batch job every 30 minutes explains a great deal, and users often do not connect the two |
| **Slow queries caused by a missing index** | High `Select_scan` or `Handler_read_rnd_next` alongside an entry in *Tables with no secondary index* naming a large table, and a statement in the digests or the slow log examining hundreds of thousands of rows per call to return a few |
| **A long-running or forgotten transaction** | The *InnoDB History List Length* chart climbing steadily and then dropping at once, with *Oldest Open InnoDB Transaction* rising over the same minutes. *Transactions held open* in section 5 names the account and thread, when it started, the rows it locked, and whether its session was idle or running a statement. Lock wait timeouts on rows that transaction holds often come with it: *Lock waits caught* names the table and index the waiting sessions wanted, and the transactions that held row locks then. A saturated server also builds up a history list, with no forgotten transaction at all. `idle_transaction_timeout` ends any idle transaction; `idle_write_transaction_timeout` only one that has changed rows, so not one that merely holds locks |
| **Temp tables spilling to disk** | `Created_tmp_disk_tables` as a share of `Created_tmp_tables`, cross-checked against `tmp_table_size` and `max_heap_table_size` in Appendix A, and against the statement digests if Performance Schema is on |
| **Connection storms** | *Connected* climbing in the timeline while *Running* stays high, with *Refused* counting in the same rows, plus *Sessions by account* in section 5 for who held the connections and how many sat idle, *Refused at the limit* and `Aborted_connects` in section 4, and the error log's "Too many connections" and "Access denied" counts in section 2, with their first and last times. If `skip_name_resolve` is OFF, slow reverse DNS is a candidate cause |
| **Deadlocks** | The timeline's *Deadlocks* column for when, and the *Deadlocks* table in section 3: the statements and accounts in each, grouped, with their times. Two copies of one statement point to rows touched in different orders; a long `INSERT ... SELECT` or `REPLACE ... SELECT` among them points to shared locks on what it reads |
| **A cache too small for the data** | *InnoDB data on disk* against the buffer pool size, both in section 3, plus the read hit ratio and buffer pool reads in the charts. Use the on-disk size, not information_schema's: full-text and vector indexes are left out of the latter |
| **Checkpoint pressure** | The *InnoDB Checkpoint Age* chart against its maximum, and the window's peak and busiest-minute redo in section 3. Past 7/8 of the maximum InnoDB flushes as fast as it can; check whether the peak coincides with a write-heavy job or a spike in the IO charts |
| **A MariaDB feature rebuilt by hand** | *Triggers* in section 8 and the definitions in Appendix D: a trigger that copies old values into an audit or history table does what `WITH SYSTEM VERSIONING` does; a one-row counter table, what a `SEQUENCE` does; workers that fight over the first row of a queue table, what `SKIP LOCKED` avoids. Suggest it as an option, not as a fault |
| **Something restarted mid-window** | A counter series breaking into a gap — the report draws these as breaks rather than zeros |
| **An event the error log explains** | The *Error log* table in section 2, which counts every kind of message with its first and last time, against a spike in the charts. A start that followed a crash recovery means the server was not shut down cleanly before it |

When a correlation is suggestive but not proven, **say so and ask**. "InnoDB lock
waits peak every 30 minutes, which lines up with the `backup.sh` entry in cron — is
that job writing to these tables?" is a better contribution than a confident
misattribution.

## Writing the Next Steps

A numbered, ordered plan. Each step:

1. **The action**, in the imperative.
2. **The command or setting**, exactly, so it can be copied.
3. **The section** holding the evidence.
4. **The cost** — dynamic, restart, or rebuild.

Order by dependency first, then by impact. If step 3 must follow step 1, say why.

Close the plan with one line that names the report's smaller findings you are leaving for
later, such as a setting worth raising or a table to convert. Without it the reader cannot
tell "seen, and it can wait" from "missed".

Split what the user can do now from what needs a dedicated piece of work — a query
optimisation pass, a schema redesign, a version upgrade — and point at the relevant
skill rather than attempting it inline.

### Worked shape

> **The dominant problem is schema design, not configuration.** Two tables over
> 100 MB carry only a primary key, and the full-scan counters track their access
> pattern. Configuration changes will not fix that.
>
> 1. Add a secondary index to `app.events(created_at)` — section 6 shows 30,906 rows
>    with no secondary index, and section 5 shows `Select_scan` at 12/s during the
>    peak. Online DDL, no downtime; see `mariadb-query-optimization`.
> 2. **Then** raise `innodb_buffer_pool_size` to 4G (section 3: currently 128 MB
>    against 3.2 GB of data). Do this after step 1, or the pool will simply cache
>    scanned rows. Dynamic: `SET GLOBAL` first, then the configuration file.
> 3. Enable Performance Schema — `performance_schema=ON` plus restart — so the next
>    audit can say which queries are responsible rather than inferring it.
>
> **What is fine:** durability is fully ACID with `innodb_flush_log_at_trx_commit=1`
> and `sync_binlog=1`, the binary log is enabled, and no account is reachable from a
> non-local host. Leave these alone.

## A note on the source material

The consulting toolchain this project draws on encoded almost no thresholds. Its
report modules read a value, print a table, and select a pre-written paragraph by
exact match — `innodb_flush_log_at_trx_commit == 1` picks one text, `== 2` another.
The judgement about whether that value was *a problem on this server* was never in
the code. It lived in the consultant's head and appears only in the finished audits.

So there is no inherited rule set to copy here. The thresholds above come from the
collected data itself, from MariaDB's documented defaults, and from reasoning about
the specific server. Treat any number in this file as a starting point to be argued
with, not a constant.
