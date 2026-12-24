# Vibe DBA

[![Tests](https://github.com/robertsilen/mariadb-vibe-dba/actions/workflows/tests.yml/badge.svg)](https://github.com/robertsilen/mariadb-vibe-dba/actions/workflows/tests.yml)

*Last updated: 2026-12-24*

**Audit a running MariaDB server.** Collect data from it, turn that into a report you
can read, and have an AI agent add analysis on top.

The MariaDB skills in [MariaDB/skills](https://github.com/MariaDB/skills) and
[MariaDB's ai-plugins](https://github.com/mariadb/ai-plugins) are *briefings* — short
documents that correct what AI agents get wrong about MariaDB. They are knowledge, and
they never touch a database. Vibe DBA is a different kind: it points at a real server
and reports on what it finds. It started in MariaDB/skills and moved here, with its
history, in December 2026.

```
1. COLLECT  ──►  2. REPORT  ──►  3. ANALYSE
   shell plugin     Python           SKILL.md
   deterministic    deterministic    ~10% of the output
```

## What you get

A single HTML file: nine sections plus four appendices, charts drawn
as inline SVG, light by default with a dark toggle, and print rules so it exports to
PDF cleanly: `--pdf` prints one with a Chrome, Chromium or Edge installed on the machine. The one thing it loads from the network is the MariaDB Foundation logo, from
GitHub; offline, its name shows instead.

| Section | Contents |
|---|---|
| 1. Executive summary | Overview, workload profile |
| 2. Server identity | Version, uptime, CPU, RAM, disk |
| 3. InnoDB | Buffer pool, durability, checkpoint health |
| 4. Connections and threading | Limits, peaks, aborted connections |
| 5. Query performance | Counters as rates, the stretches that stand out, a timeline of the window with the statements caught running, sessions by account, transactions held open, charts, slow log, digests, statements with two speeds |
| 6. Schema | Sizes, largest tables, missing primary and secondary indexes, auto-increment headroom |
| 7. Security | Findings ranked CRITICAL to LOW, accounts and grants |
| 8. MariaDB features | What the server uses, and what it could use and doesn't |
| 9. Replication | Replica status, binary log |
| Appendix A to D | Raw configuration · Methodology · Statements in full · Table definitions |

Section 8 is the part no generic MySQL tool produces: an inventory of MariaDB
capabilities — system-versioned tables, sequences, `VECTOR` columns, `INET6`, invisible
columns, `CHECK` constraints — split into *in use* and *available but not in use*.

## What a report looks like

These are from one hour of a test server under load, MariaDB 11.8 with problems planted on
purpose, after an AI agent added its analysis. The whole report, 31 pages, is attached to the
release as a PDF: [vibe-dba-sample-report.pdf](https://github.com/robertsilen/mariadb-vibe-dba/releases/download/v1.2.0/vibe-dba-sample-report.pdf).

![The top of a report: the server, the metrics window and the size of the samples, six summary tiles, and the AI agent's summary of the hour](docs/images/report-top.png)

*The top of the report. Everything in it is generated from the collected data, except the blue
AI ANALYSIS boxes. Here the agent opens with the dominant problem, then tells the hour in order
and says how sure it is of each step.*

![Four charts: CPU, MariaDB threads, InnoDB checkpoint age and the InnoDB history list over one hour](docs/images/report-charts.png)

*Four of the report's charts, sampled every second. The checkpoint age that stays near its
limit from 23:49, and the history list that climbs until 00:02, are a table rebuild.*

![The stretches when each figure stood well above its usual level, and a minute-by-minute timeline with the statements caught running](docs/images/report-timeline.png)

*How the report shows time: the stretches when a figure stood well above its usual level, then
a timeline, one row a minute, with the statements the process list caught running. S1, S2 and
so on are numbered statements, listed in full further down.*

![The AI agent's plan: fixes in order, each with its evidence and the SQL to run](docs/images/report-ai-plan.png)

*The agent's plan: fixes in order, each with the evidence it rests on and what to run.*

## Four design decisions

These are why this is not another tuning script.

**Time analysis, not snapshots.** A status counter read once is a lifetime total
divided by an unknown uptime, and it supports almost no conclusion. The collector
samples over a window, rates are computed from the real elapsed time between samples,
and charts are plotted against wall-clock time so a spike lines up with something you
remember happening. If the window was too short or too idle, the report says so rather
than quietly implying health.

**The collector runs where the AI is not.** It is a MariaDB Shell plugin, with no
network access and no AI involvement. It runs on the database server;
the collected files are then moved to wherever you want to analyse them. Production
database servers have no outbound internet and no API keys, and nobody grants an agent
a connection to one — so the agent never touches the server. It reads a file.

**Roughly 90% of the report is mechanical.** Everything is generated deterministically
from collected data unless it carries an `AI ANALYSIS` or `DBA NOTE` label. Marked
blocks are additions: remove every one and the report still stands as a complete
document. The agent may reorder sections and add commentary, but never changes a
number, a table or a chart.

**Nothing is stated more confidently than the data supports.** Lifetime counters are
labelled as lifetime. Data that could not be collected — Performance Schema switched
off, no metrics window, operating-system collectors unavailable — produces an explicit
note, never a silent gap.

## Using it with an AI agent

The skill is `SKILL.md` at the root of this repository. It runs the whole process: asks what you
need, chooses a collection window, runs the collectors, generates the report, writes
its analysis, and hands you the file.

### In Claude Code, with MariaDB's ai-plugins

This repository is also a Claude Code plugin. It works alongside the `dev` (or `sql`)
plugin of [MariaDB's ai-plugins](https://github.com/mariadb/ai-plugins): that
plugin's `mariadb` MCP server offers the collector as two tools, and nothing in
ai-plugins has to change for it.

```text
/plugin marketplace add mariadb/ai-plugins
/plugin install dev@mariadb
/plugin marketplace add robertsilen/mariadb-vibe-dba
/plugin install vibe-dba@mariadb-vibe-dba
/vibe-dba:setup ~/vibe-dba
```

`/vibe-dba:setup` copies the collector into MariaDB Shell's plugin directory, adds
`vibe_dba` to the extension groups the MCP server serves, and allows the directory
given for collections. It needs MariaDB Shell 26.12.0 or later, which the `mariadb`
server installs the first time it starts. Run `/mcp` and reconnect the `mariadb` server
afterwards, or start a new session, so the server picks up the tools.

From then on the agent collects through `vibe_dba.collect_environment` and
`vibe_dba.collect_metrics` (Claude Code lists them as
`mcp__plugin_dev_mariadb__vibe_dba_collect_environment` and so on). ai-plugins' guard
against the `mariadb` command-line client stays on: nothing here needs that client.
The briefings the analysis defers to, such as `mariadb-query-optimization` and
`mariadb-features`, come with the `dev` plugin.

### Other agents, or without the plugin

**The skill needs the collector alongside it**, so install the whole repository rather
than the single file. A symlink to a clone is easiest and means edits take effect
immediately:

```sh
git clone https://github.com/robertsilen/mariadb-vibe-dba.git
ln -s "$(pwd)/mariadb-vibe-dba" ~/.claude/skills/vibe-dba
```

Other agents read different locations — OpenAI Codex uses `~/.agents/skills/`. To give
an agent the MCP tools without the Claude Code plugin, run the same setup from the
checkout, for whatever MCP server runs `mariadb-shell -- mcp start-server` for you:

```sh
python3 mariadb-vibe-dba/collector/scripts/vibe-dba-setup.py ~/vibe-dba
```

Then ask for what you want:

```
claude "check the health of my mariadb"
claude "my site is slow every Monday at 5pm, I think it is the database"
```

Expect a couple of questions before it collects. **The collection window decides how
useful the report is**, and a badly timed run cannot be salvaged afterwards — so if
your problem happens on Monday afternoon, it should tell you to collect on Monday
afternoon, even if that means waiting.

It will not query your database directly, guess from the schema, or produce an
assessment without collected data. No collection, no audit.

## Running it yourself

No agent required. Needs a MariaDB user with read access,
[MariaDB Shell](https://github.com/mariadb-corporation/mariadb-shell) where the
collector runs, and Python 3.9+ to report (standard library only).

Install the plugin into the shell once (it needs MariaDB Shell 26.12.0 or later), then
collect through the shell's connection:

```sh
mariadb-shell --no-defaults --py -e "plugins.repositories.add('https://raw.githubusercontent.com/robertsilen/mariadb-vibe-dba/main/mariadb-shell-plugins-manifest.json')"
mariadb-shell --no-defaults --py -e "plugins.install('vibeDba')"

mariadb-shell collector@localhost -- vibeDba collect-environment /tmp/collect
mariadb-shell collector@localhost -- vibeDba collect-metrics /tmp/collect --duration=10m

python3 collector/scripts/mariadb-report.py /tmp/collect -o report.html
```

From a checkout, `python3 collector/scripts/vibe-dba-setup.py` copies the plugin into the
shell instead, or link `collector/shell-plugin/vibe_dba` into `~/.mariadb-shell/plugins/`
so edits take effect at the next shell start.

The metrics run blocks for its full duration. The report script takes the parent
directory and finds both collections underneath it. Add `--text` for a plain-text
version alongside the HTML. [`collector/README.md`](collector/README.md) lists every
option.

## Collecting from a remote server

The realistic case: the database is on a Linux server, and you want the report on your
own machine. The server needs MariaDB Shell, which brings its own Python; nothing else
is installed.

**1. Install the shell and the plugin on the server.** The shell installs per user into
`~/.local`, no root needed:

```sh
ssh server
curl -fsSL https://github.com/mariadb-corporation/mariadb-shell/raw/main/install.sh | bash
mariadb-shell --no-defaults --py -e "plugins.repositories.add('https://raw.githubusercontent.com/robertsilen/mariadb-vibe-dba/main/mariadb-shell-plugins-manifest.json')"
mariadb-shell --no-defaults --py -e "plugins.install('vibeDba')"
```

**2. Collect.** Environment first — it takes seconds — then metrics over your window:

```sh
mariadb-shell collector@localhost -- vibeDba collect-environment /tmp/collect
mariadb-shell collector@localhost -- vibeDba collect-metrics /tmp/collect --duration=10m
```

If the shell refuses to connect:

- **Access denied for `'collector'@'::1'` or `'collector'@'127.0.0.1'`** — the server has
  `skip_name_resolve` on, as the official Docker images do, and does not take a network
  connection for `localhost`. Use the socket:
  `mariadb-shell --socket=/run/mysqld/mysqld.sock --user=collector -- vibeDba …`
- **TLS is required but the server does not support it** — MariaDB 10.11 and older have no
  TLS until it is set up. On the server itself, add `--ssl-mode=DISABLED`. From another
  machine, that sends everything collected over the network unencrypted.

Run both. Metrics alone gives you charts with none of the schema, configuration,
security or feature sections — which is where most findings come from. Each writes a
`.tgz` beside its directory.

Output is plain text files plus gzipped sample streams. Its size grows with the
length of the window and with the size and activity of the server: on a small test
server a 70-second metrics run packs to about 30 KB and the environment to about
40 KB, but the per-second samples grow with every minute collected. The per-minute
processlist and InnoDB status grow with the number of connections, and the schema
definitions with the number of tables. It has not yet been measured on a large, busy
server.

What collecting costs the server, measured on MariaDB 12.3 in a container with 4 cores that
eight clients kept fully busy:

| | small server, 10 connections | 3,000 tables, 311 connections |
|---|---|---|
| Metrics, a 60-second window: CPU time in the server | 0.10 s | 0.17 s |
| The same: CPU time in the shell, `vmstat`, `mpstat` and `iostat` | 1.3 s | 1.4 s |
| Change in the load's statements per second | −0.7 % (± 1.1) | +1.6 % (± 1.2) |
| Environment, once: CPU time in the server | 0.2 s | 8 s |
| The same: how long it took | 2 s | 24 s |

So a metrics window used about 2.5 % of one core, and its effect on the load was too small to
tell from chance. The environment collection grows with the number of tables: with many
thousands of them, run it at a quiet time. `collector/tests/server/overhead.py` repeats the
measurement.

**3. Bring it back and report.** Only the user who collected can read the files:

```sh
scp 'server:/tmp/collect/*.tgz' collect/
python3 collector/scripts/mariadb-report.py collect -o report.html
```

**4. Clean up** — run `plugins.uninstall('vibeDba')` and remove `/tmp/collect` on the
server, and the shell too if it was installed only for this.

### The database user

The collector connects as whoever you tell it to and runs only `SELECT` and `SHOW`. A
dedicated read-only account is enough:

```sql
CREATE USER 'collector'@'localhost' IDENTIFIED BY '<password>';
GRANT SELECT, PROCESS, REPLICATION CLIENT, SLAVE MONITOR, SHOW VIEW, SHOW DATABASES
  ON *.* TO 'collector'@'localhost';
```

`PROCESS` is needed for `SHOW ENGINE INNODB STATUS` and the processlist,
`REPLICATION CLIENT` for `SHOW MASTER STATUS`, `SLAVE MONITOR` (10.5+) for
`SHOW ALL SLAVES STATUS`, and `SHOW VIEW` for view definitions. A missing privilege does not
fail the run: the report lists what could not be read, and why, under *Not collected* in
section 1.

### Versions

Tested on MariaDB 10.6, 10.11, 11.4, 11.8, 12.3 and 13.1, in the official Docker images: a
full hour of load on 11.8 and 12.3, a few minutes on the others. Not tested on a real
replica, on Galera or on MySQL.

10.5 can be collected from another machine only, without the operating-system files and the
logs, because MariaDB Shell does not run in its image (it needs glibc 2.34). On older
versions `SLAVE MONITOR` does not exist, so the `GRANT` above fails.

### What these grants cover

Verified on 11.8: with exactly these grants the report is complete — schema, security,
features, InnoDB status and replication all present. Triggers need the `TRIGGER`
privilege to be seen through SQL, so when the collector runs on the database server it
lists them from the data directory instead; otherwise the report says they could not be
checked rather than that there are none. Events are read from `mysql.event`, which
`SELECT` covers.

The plugin uses the shell's connection, so anything `mariadb-shell` accepts works:
URIs, sockets, TLS options, `-p` to prompt, and the shell's credential store, which
keeps passwords out of your shell history.

### No shell access on the server

A managed instance, for example. Run the collector from your own machine against the
server over the network. The plugin notices the server is not local and skips the
operating-system data, which it could only read from the machine it runs on:

```sh
mariadb-shell collector@db.example.com -- vibeDba collect-environment /tmp/collect
mariadb-shell collector@db.example.com -- vibeDba collect-metrics /tmp/collect --duration=10m
```

Everything MariaDB-side is still collected; the report states which sections are
missing and why. Sampling across a network adds a little latency to each sample, which
the report accounts for — rates are computed from real elapsed time, not an assumed
interval.


## What is collected

**Read-only throughout**: `SELECT` and `SHOW` statements, plus reads of configuration
and system files. Nothing is written to the database and no server setting is changed. The
collector limits its own session, so that a query of its own is stopped after a minute and
does not wait long for a locked table. The files it writes are readable only by the user who
runs it. Appendix B of every report states this, and the full query set is in the collector
source.

**Snapshot** — version and variables, global and InnoDB status, engines and plugins,
replication status, schema structure (`SHOW CREATE` for every object), configuration files,
sizes by database and table, including the InnoDB tablespace files, tables missing
primary or secondary indexes, auto-increment headroom, MariaDB feature usage including
vector index definitions and scheduled events, accounts and grants, statement digests
by total time and rows examined, a summary of the slow query log when it is readable
(statements grouped by shape, literals removed), and hardware identity (CPU, cores,
RAM, disk — Linux and macOS).

**Sampled over the window** — global status and InnoDB metrics every second, InnoDB
status and processlist every minute, plus `vmstat`, `mpstat`, `iostat` and
`/proc/diskstats` on Linux.

Output is plain text, one file per query, and gzipped streams with `#TS` timestamp
markers. Readable without this tool.

### Passwords are taken out, other sensitive data is not

Passwords, password hashes and keys are replaced by `<removed>` before anything is
written: in grants, option files, cron jobs, variables, statements and table options. The
report still tells an account with a password from one without.

What remains is sensitive all the same. Read through a collection or a report before you
give it to anybody:

- **Names** — host names, IP addresses, accounts, schemas, tables, columns and file paths,
  and the machine's serial numbers and network addresses in the operating-system files.
- **Values from your data** — statements caught running, in the process list and InnoDB
  status, carry their literal values. So can the last 1,000 lines of the error log, and the
  definitions of views, routines, triggers and events.
- **Passwords in a form the collector does not know** — in a comment, as a plain argument
  to a script in a cron job, or as the key in `AES_ENCRYPT()`.
- **The server's weak points** — which accounts have no password or share one, and what
  each may do.

There is no option yet that masks names.

## Who wrote what

Everything in the report is mechanically generated unless labelled `AI ANALYSIS` or
`DBA NOTE`.

Annotations are a separate JSON file merged at render time, never edited into the
HTML. So the agent contributes structured data rather than markup, regenerating the
report never loses the notes, and a human can add their own through the same path:

```sh
python3 collector/scripts/mariadb-report.py /tmp/collect --annotations notes.json -o report.html
```

```json
{"annotations": [
  {"section": "schema", "source": "human", "author": "Robert Silén",
   "timestamp": "2026-08-10", "body": "load_test is synthetic. Ignore it in sizing."}
]}
```

`section` is one of `summary`, `identity`, `innodb`, `connections`, `performance`,
`schema`, `security`, `features`, `replication`. `source` is `ai` or `human`.

## Status and known gaps

Working end to end. The collector and report are stable; the analysis is a first
version and is where the remaining work is.

- **The analysis is new.** It drives the process reliably and its findings have been
  useful in testing, but its depth is the next thing to improve.
- **macOS** — hardware identity is collected, but the sampled operating-system metrics
  (`vmstat`, `mpstat`, `iostat`, `/proc/diskstats`) are Linux-only. MariaDB collection
  is unaffected.
- **Distribution** — the collector installs through the shell's `plugins` repository
  mechanism or the Claude Code plugin, but both are prototypes in this repository. The
  next step is shipping it where MariaDB users already get their tools, such as a
  plugin in MariaDB's ai-plugins.
- **Remote MCP** — a multi-tenant MCP server serves no extension groups, so the tools
  reach agents only through a server for a single user.

## Credits

Developed by [@robertsilen](https://github.com/robertsilen) based on DBA skills by
[@lefred](https://github.com/lefred) and an idea by
[@kajarnocom](https://github.com/kajarnocom).

The collector was originally written in Go by Frédéric "lefred" Descamps, and ported to
a MariaDB Shell plugin. lefred also shaped the approach:
in particular that a database audit must be built on measurement over time rather than
on a single snapshot.

Install in Claude Code:

```sh
claude plugin marketplace add robertsilen/mariadb-vibe-dba
claude plugin install vibe-dba@mariadb-vibe-dba
```
