# Changelog

## Unreleased

- The busy/quiet verdict on the metrics window leaves out the collector's own sampling,
  about 2 statements a second. An idle server was reported as an active window, with
  "real work to measure". The note now gives the collector's rate, which still shows
  in the charts.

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
