"""Tests for the report generator. Standard library only:

    python3 -m unittest discover collector/tests
"""

import gzip
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "mariadb-report.py"
spec = importlib.util.spec_from_file_location("mariadb_report", SCRIPT)
report = importlib.util.module_from_spec(spec)
sys.modules["mariadb_report"] = report
spec.loader.exec_module(report)

START = datetime(2026, 12, 14, 15, 20, 0)
RECENT = ("SELECT e.page_id, w.title, e.user FROM edit_log e JOIN wiki_page w "
          "ON w.page_id = e.page_id ORDER BY e.id DESC LIMIT ?")
RECENT_DIGEST = ("SELECT `e` . `page_id` , `w` . `title` , `e` . SYSTEM_USER FROM `edit_log` `e` "
                 "JOIN `wiki_page` `w` ON `w` . `page_id` = `e` . `page_id` ORDER BY `e` . `id` "
                 "DESC LIMIT ? ")


def stamp(moment):
    return moment.strftime("#TS %Y-%m-%d_%H-%M-%S\n")


def tsv(columns, rows):
    return "-----query=====\n" + "\n".join("\t".join(map(str, r)) for r in [columns, *rows]) + "\n"


class Collection:
    """A small collection on disk: ten minutes of samples and a few environment files."""

    def __init__(self, root, minutes=10):
        self.root = Path(root)
        self.minutes = minutes
        self.metrics = self.root / "db_metrics_2026-12-14_15-20-00"
        self.env = self.root / "db_environment_2026-12-14"
        self.metrics.mkdir(parents=True)
        self.env.mkdir()
        stop = START + timedelta(minutes=minutes)
        for folder in (self.metrics, self.env):
            (folder / "collection_start").write_text(START.strftime("%Y-%m-%d_%H-%M-%S"))
            (folder / "collection_stop").write_text(stop.strftime("%Y-%m-%d_%H-%M-%S"))
        (self.env / "mariadb_variables").write_text(tsv(
            ["Variable_name", "Value"],
            [["version", "11.8.10-MariaDB"], ["performance_schema", "ON"],
             ["long_query_time", "0.500000"], ["max_connections", "80"]]))
        (self.env / "mariadb_global_status").write_text(tsv(
            ["Variable_name", "Value"], [["Uptime", "700"], ["Questions", "60000"]]))
        (self.env / "mariadb_collect_start").write_text(stop.strftime("%Y-%m-%d_%H-%M-%S"))

    def status(self, sample):
        """`sample(second)` gives the counters; None leaves the second out."""
        with gzip.open(self.metrics / "global_status.out.gz", "wt") as f:
            for second in range(0, self.minutes * 60 + 1, 5):
                values = sample(second)
                if values is not None:
                    f.write(stamp(START + timedelta(seconds=second)))
                    f.write("".join(f"{k}\t{v}\n" for k, v in values.items()))

    def processlist(self, sessions):
        """`sessions(minute)` gives (id, user, host, command, time, state, info) rows."""
        with gzip.open(self.metrics / "processlist.out.gz", "wt") as f:
            for minute in range(self.minutes):
                f.write(stamp(START + timedelta(minutes=minute, seconds=1)))
                for i, row in enumerate(sessions(minute), 1):
                    f.write(f"*************************** {i}. row ***************************\n")
                    for name, value in zip(("Id", "User", "Host", "Command", "Time", "State",
                                            "Info"), row):
                        f.write(f"{name:>8}: {value}\n")
                    f.write("Progress: 0.000\n")

    def statements(self, rows):
        """`rows(minute)` gives (digest, statement, calls, total ms, seconds since first call)."""
        with gzip.open(self.metrics / "statements.out.gz", "wt") as f:
            for minute in range(self.minutes + 1):
                f.write(stamp(START + timedelta(minutes=minute)))
                f.write("digest\tschema_name\tstatement\tcount_star\ttotal_ms\tage_s\n")
                for digest, statement, calls, ms, age in rows(minute):
                    f.write(f"{digest}\tapp\t{statement}\t{calls}\t{ms}\t{age}\n")

    def innodb_status(self, transactions):
        """`transactions(minute)` gives (thread id, seconds open, words after the query id)."""
        with gzip.open(self.metrics / "innodb_status.out.gz", "wt") as f:
            for minute in range(self.minutes):
                f.write(stamp(START + timedelta(minutes=minute, seconds=1)))
                f.write("------------\nTRANSACTIONS\n------------\n")
                for thread, seconds, words in transactions(minute):
                    f.write(f"---TRANSACTION 42{thread}, ACTIVE {seconds} sec\n"
                            "2 lock struct(s), heap size 1128, 1 row lock(s), undo log entries 1\n"
                            f"MariaDB thread id {thread}, OS thread handle 1, query id 9 {words}\n")

    def speeds(self, slow_calls=2000, slow_rows=1_800_000, first="2026-12-14 15:25:00",
               bytes_read=1000, digest_s=None, max_ms=20000):
        """The recent-changes statement: 2,000 slow calls of 10 s and 1,000 quick of 4 ms."""
        examined = slow_calls * slow_rows + 1000 * 100
        (self.env / "pfs_statements_by_time").write_text(tsv(
            ["schema_name", "statement", "count_star", "total_s", "avg_ms", "max_ms",
             "sum_rows_examined", "sum_rows_sent", "first_seen", "last_seen"],
            [["app", RECENT_DIGEST, slow_calls + 1000,
              slow_calls * 10 + 4 if digest_s is None else digest_s, 6668, max_ms, examined,
              50, "2026-12-14 15:20:01", "2026-12-14 15:29:59"]]))
        (self.env / "slow_log_summary").write_text(tsv(
            ["schema", "statement", "count", "total_s", "avg_s", "max_s", "avg_rows_examined",
             "max_rows_examined", "avg_rows_sent", "first_seen", "last_seen"],
            [["app", RECENT, slow_calls, slow_calls * 10, 10, 20, slow_rows, slow_rows, 50, first,
              "2026-12-14 15:29:00"]]))
        (self.env / "slow_log_meta").write_text(
            f"source\t/var/log/slow.log\nentries\t{slow_calls}\nbytes_read\t{bytes_read}\n"
            "file_size\t1000\n")

    def render(self, *options):
        out = self.root / "report.html"
        argv, sys.argv = sys.argv, [str(SCRIPT), str(self.root), "--text", "-o", str(out), *options]
        try:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                report.main()
        finally:
            sys.argv = argv
        return out.read_text(), out.with_suffix(".txt").read_text()

    def timeline(self):
        window = report.read_window(self.metrics)
        report.build_charts(self.metrics, window, 900)
        return window.timeline


class WithCollection(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.collection = Collection(folder.name)


def steady(second, rate=100):
    return {"Uptime": 100 + second, "Questions": rate * second, "Com_select": rate * second // 2,
            "Threads_running": 3, "Threads_connected": 10, "Connections": second // 5,
            "Connection_errors_max_connections": 0, "Aborted_connects": 0}


class Timeline(WithCollection):
    def at(self, timeline, minute, second=0):
        return timeline.rows[START + timedelta(minutes=minute, seconds=second)]

    def test_rates_use_the_time_between_samples(self):
        # Every third sample is missing: the rate must not change.
        self.collection.status(lambda s: None if s % 15 == 5 else steady(s))
        timeline = self.collection.timeline()
        self.assertEqual(timeline.step, 30)
        self.assertAlmostEqual(report.step_value(self.at(timeline, 3), "statements"), 100, places=6)

    def test_restart_is_marked_and_not_counted(self):
        def sample(second):
            values = steady(second)
            if second >= 300:
                values.update(Uptime=second - 299, Questions=100 * (second - 300))
            return values
        self.collection.status(sample)
        timeline = self.collection.timeline()
        self.assertTrue(self.at(timeline, 5).restarted)
        self.assertAlmostEqual(report.step_value(self.at(timeline, 6), "statements"), 100, places=6)

    def test_refusals_are_taken_out_of_failed_connects(self):
        def sample(second):
            values = steady(second)
            refused = max(0, min(second, 360) - 300)
            values.update(Connection_errors_max_connections=refused, Aborted_connects=refused + 2)
            return values
        self.collection.status(sample)
        row = self.at(self.collection.timeline(), 5, 30)
        self.assertEqual(report.step_value(row, "refused"), 30)
        self.assertEqual(report.step_value(row, "aborted"), 0)

    def test_stretch_of_more_traffic_stands_out(self):
        def sample(second):
            extra = 200 * max(0, min(second, 420) - 300)
            values = steady(second)
            values["Questions"] += extra
            return values
        self.collection.status(sample)
        found = {label: stretches for label, _, _, stretches in
                 report.find_standouts(self.collection.timeline())}
        (first, last, most, times, peak), = found["Statements/s"]
        self.assertEqual((first, last), (START + timedelta(minutes=5),
                                         START + timedelta(minutes=6, seconds=30)))
        self.assertAlmostEqual(times, 3, places=1)

    def test_even_traffic_has_nothing_that_stands_out(self):
        self.collection.status(steady)
        self.assertEqual(report.find_standouts(self.collection.timeline()), [])


class ProcessList(WithCollection):
    def test_statement_over_several_lines_with_a_fake_field(self):
        self.collection.status(steady)
        self.collection.processlist(lambda minute: [
            (7, "app", "10.0.0.5:5123", "Query", 4, "Sending data",
             "SELECT *\nFROM t\n    Time: 99\nWHERE id = 5"),
            (8, "app", "10.0.0.5:5124", "Sleep", 60, "", "NULL")])
        timeline = self.collection.timeline()
        statement, = timeline.statements
        self.assertEqual(statement, "SELECT * FROM t Time: ? WHERE id = ?")
        self.assertEqual(timeline.statements[statement].longest, 4)
        _, sessions, idle = timeline.accounts["app@10.0.0.5"][0]
        self.assertEqual((sessions, idle), (2, 1))


class StatementsOverTime(WithCollection):
    OLD = 1_000_000

    def loads(self, rows):
        self.collection.status(steady)
        self.collection.statements(rows)
        return {q.statement: q for q in self.collection.timeline().loads}

    def test_rise_in_calls(self):
        def rows(minute):
            return [("a", "SELECT ?", 1000 + 60 * minute + 120 * max(0, min(minute, 7) - 5),
                     10 * minute, self.OLD)]
        calls = self.loads(rows)["SELECT ?"].calls
        self.assertEqual([round(calls[START + timedelta(minutes=m)]) for m in range(10)],
                         [60, 60, 60, 60, 60, 180, 180, 60, 60, 60])

    def test_entering_the_list_is_not_a_rise(self):
        def rows(minute):
            late = [("b", "SELECT late", 900_000 + minute, 9e6, self.OLD)] if minute > 4 else []
            return [("a", "SELECT ?", 60 * minute, minute, self.OLD), *late]
        calls = self.loads(rows)["SELECT late"].calls
        self.assertLessEqual(max(calls.values()), 1)
        # Before it was in the list nobody knows: not zero.
        self.assertNotIn(START + timedelta(minutes=2), calls)

    def test_new_statement_counts_from_zero(self):
        def rows(minute):
            new = [("c", "SELECT new", 20 * (minute - 4), 5, 30 + 60 * (minute - 5))]
            return [("a", "SELECT ?", 60 * minute, minute, self.OLD), *(new if minute > 4 else [])]
        calls = self.loads(rows)["SELECT new"].calls
        self.assertEqual(calls[START + timedelta(minutes=4)], 20)
        self.assertEqual(calls[START + timedelta(minutes=2)], 0)

    def test_falling_time_is_a_reset(self):
        def rows(minute):
            return [("a", "SELECT ?", 60 * minute, 100 * minute if minute < 5 else 1, self.OLD)]
        self.assertGreaterEqual(min(self.loads(rows)["SELECT ?"].ms.values()), 0)


class Gaps(WithCollection):
    def test_missing_samples_are_spread(self):
        def sample(second):
            values = steady(second)
            values["Slow_queries"] = second // 5
            return None if 120 < second < 300 else values
        self.collection.status(sample)
        timeline = self.collection.timeline()
        rates = {round(row.counters["slow"] / row.seconds, 6) for row in timeline.rows.values()
                 if row.seconds >= 10}
        self.assertEqual(rates, {0.2})
        self.assertTrue(any(row.spread for row in timeline.rows.values()))

    def test_last_sample_cut_before_uptime_is_no_restart(self):
        def sample(second):
            values = steady(second)
            if second == 600:
                del values["Uptime"]
            return values
        self.collection.status(sample)
        self.assertFalse(any(row.restarted for row in self.collection.timeline().rows.values()))

    def test_compressed_file_cut_short(self):
        path = self.collection.metrics / "cut.gz"
        with gzip.open(path, "wt") as f:
            f.write("line\n" * 50_000)
        path.write_bytes(path.read_bytes()[:200])
        with redirect_stderr(io.StringIO()):
            self.assertGreater(len(list(report.open_text(path))), 0)


class OpenTransactions(WithCollection):
    def test_account_comes_from_the_process_list(self):
        self.collection.status(steady)
        self.collection.processlist(lambda minute: [(7, "app", "10.0.0.5:5123", "Sleep", 60, "",
                                                     "NULL")])
        self.collection.innodb_status(lambda minute: [(7, 40 + 60 * minute, "localhost 127.0.0.1 root")])
        held, = self.collection.timeline().open_transactions
        self.assertEqual(held.account, "app")
        self.assertEqual(held.doing, {"idle": 10})

    def test_thread_line_read_without_the_process_list(self):
        self.assertEqual(report.thread_account("localhost 127.0.0.1 root Sending data".split()),
                         ("localhost", "root"))
        self.assertEqual(report.thread_account("172.18.0.1 wikiapp Updating".split()),
                         ("172.18.0.1", "wikiapp"))
        self.assertEqual(report.thread_account("system user".split()), ("", "system user"))


class Statements(unittest.TestCase):
    def test_comments_and_names_are_not_values(self):
        self.assertEqual(report.literal_free("/* don't cache */ SELECT * FROM t WHERE e='bob@x.org'"),
                         "SELECT * FROM t WHERE e=?")
        self.assertEqual(report.literal_free("SELECT `customer's` FROM t WHERE id = 5 -- it's\n"),
                         "SELECT `customer's` FROM t WHERE id = ?")
        self.assertEqual(report.literal_free("SELECT /*+ NO_ICP(t) */ a FROM t1 WHERE b = 'x'"),
                         "SELECT /*+ NO_ICP(t) */ a FROM t1 WHERE b = ?")

    def test_rows_of_an_insert_are_one_statement(self):
        two = report.literal_free("INSERT INTO t VALUES (1, 'a'), (2, 'b')")
        three = report.literal_free("INSERT INTO t VALUES (1, 'a'), (2, 'b'), (3, 'c')")
        self.assertEqual(two, three)
        self.assertEqual(report.statement_key(two),
                         report.statement_key("INSERT INTO `t` VALUES (...) /* , ... */"))

    def test_only_a_cut_statement_matches_a_longer_one(self):
        where = "SELECT * FROM orders WHERE customer_id = ? AND region = ? AND placed > ?"
        longer = where + " AND status = ? ORDER BY placed DESC LIMIT ?"
        self.assertFalse(report.same_statement(report.statement_key(where + " " * 10),
                                               report.statement_key(longer)))
        cut = (longer + " " * 300)[:300].rstrip() + "x" * (300 - len(longer))
        self.assertEqual(len(cut), 300)
        self.assertTrue(report.same_statement(report.statement_key(cut[:120]),
                                              report.statement_key(cut)))

    def test_the_collectors_own_statements_on_newer_servers(self):
        for statement in ("SHOW ENGINE `INNODB` STATUS",
                          "SELECT `digest` , SCHEMA_NAME , SUBSTRING ( `digest_text` , ? , ? )",
                          "SHOW GLOBAL STATUS"):
            self.assertTrue(report.is_collector_sample(statement), statement)
        self.assertFalse(report.is_collector_sample("SELECT * FROM `digest`"))

    def test_dates_stay_when_the_days_differ(self):
        self.assertEqual(report.seen_text("2026-11-06 01:00:00", "2026-12-14 08:00:00", "2026-12-14"),
                         "2026-11-06 01:00:00 – 2026-12-14 08:00:00")
        self.assertEqual(report.seen_text("2026-12-14 01:00:00.5", "2026-12-14 08:00:00", "2026-12-14"),
                         "01:00:00 – 08:00:00")


class TwoSpeeds(WithCollection):
    def found(self, **options):
        self.collection.speeds(**options)
        return report.two_speeds(report.load_env(self.collection.env))

    def test_digest_and_slow_log_are_one_statement(self):
        self.assertTrue(report.same_statement(report.statement_key(RECENT),
                                              report.statement_key(RECENT_DIGEST)))
        self.assertFalse(report.same_statement(report.statement_key(RECENT),
                                               report.statement_key("SELECT e.page_id")))

    def test_another_plan(self):
        speeds, = self.found()
        self.assertEqual((speeds.slow_calls, speeds.quick_calls), (2000, 1000))
        self.assertAlmostEqual(speeds.quick_ms, 4)
        self.assertAlmostEqual(speeds.quick_rows, 100)
        self.assertTrue(speeds.reads_more)

    def test_nothing_left_for_the_quick_calls(self):
        # Performance Schema's total a little below the slow log's: the quick calls' mean is
        # unknown, but each was under long_query_time, and 10 s is far above 0.5 s.
        speeds, = self.found(digest_s=19_990)
        self.assertIsNone(speeds.quick_ms)

    def test_wrapped_timer_is_not_a_duration(self):
        self.assertIsNone(report.pfs_max_ms({"max_ms": "18446744073.71"}))
        self.assertEqual(report.pfs_max_ms({"max_ms": "20000"}), 20000)
        self.collection.speeds(max_ms=18446744073.71)
        html_text, text = self.collection.render()
        self.assertIn("timer wrapped", text)
        self.assertNotIn("18,446,744", text.replace("recorded 18,446,744 s", ""))

    def test_calls_that_waited(self):
        speeds, = self.found(slow_rows=100)
        self.assertFalse(speeds.reads_more)

    def test_log_from_before_the_restart_is_not_compared(self):
        self.assertEqual(self.found(first="2026-12-13 10:00:00"), [])

    def test_log_read_in_part_is_not_compared(self):
        self.assertEqual(self.found(bytes_read=500), [])


class Charts(unittest.TestCase):
    def test_thinning_keeps_the_highest_and_lowest(self):
        values = [10.0] * 1000
        values[503], values[777] = 999.0, 1.0
        chart = report.Chart("t", "n", {"a": values},
                             [START + timedelta(seconds=i) for i in range(1000)])
        thin = report.downsample_chart(chart, 100)
        self.assertLessEqual(len(thin.series["a"]), 110)
        self.assertIn(999.0, thin.series["a"])
        self.assertIn(1.0, thin.series["a"])


    def test_thinning_keeps_a_break(self):
        values = [10.0] * 1000
        values[500] = None
        chart = report.Chart("t", "n", {"a": values},
                             [START + timedelta(seconds=i) for i in range(1000)])
        self.assertIn(None, report.downsample_chart(chart, 100).series["a"])


class Annotations(unittest.TestCase):
    def test_markup_is_escaped(self):
        out = report.annotation_html("<script>x</script> `<b>` **<i>**")
        self.assertNotIn("<script>", out)
        self.assertNotIn("<b>", out)
        self.assertNotIn("<i>", out)
        self.assertIn("<code>&lt;b&gt;</code>", out)

    def test_lists_and_code(self):
        out = report.annotation_html("Do this:\n1. First\n   more\n2. Second\n\n```sql\nSELECT 1;\n```")
        self.assertEqual(out, '<p>Do this:</p><p class="item">1. First<br>more</p>'
                              '<p class="item">2. Second</p><pre class="wrap">SELECT 1;</pre>')

    def test_code_on_one_line_and_inside_bold(self):
        self.assertEqual(report.annotation_html("Run\n```SET GLOBAL x=1;```\nthen wait"),
                         "<p>Run<br><code>SET GLOBAL x=1;</code><br>then wait</p>")
        self.assertEqual(report.annotation_html("**set `x`**"),
                         "<p><strong>set <code>x</code></strong></p>")

    def test_italics_but_not_stars(self):
        self.assertIn("<em>Stretches that stand out</em>",
                      report.annotation_html("See *Stretches that stand out* first."))
        for plain in ("2 * 3 * 4", "SELECT * FROM t", "COUNT(*) and a*b"):
            self.assertNotIn("<em>", report.annotation_html(plain))

    def test_arithmetic_is_not_bold(self):
        self.assertEqual(report.annotation_html("2 ** 3 ** 4"), "<p>2 ** 3 ** 4</p>")


class Notes(unittest.TestCase):
    def test_collector_failures_name_what_is_missing(self):
        window = report.Window(collector_errors=[
            'vmstat.out.gz: executable file not found in $PATH: "vmstat"'])
        note = report.collector_errors_note(window)
        self.assertIn("CPU column", note)
        self.assertIn("sysstat", note)
        self.assertEqual(report.collector_errors_note(report.Window()), "")

    def test_unencrypted_connections_on_loopback_only_are_low(self):
        def severity(bind):
            env = report.Env(variables={"bind_address": bind,
                                        "require_secure_transport": "OFF"})
            return [level for level, text in report.security_findings(env)
                    if "require_secure_transport" in text]
        self.assertEqual(severity("127.0.0.1"), ["LOW"])
        self.assertEqual(severity("0.0.0.0"), ["MEDIUM"])


class Triggers(unittest.TestCase):
    def test_trigger_is_found_under_its_table(self):
        env = report.Env()
        env.files = {"mariadb_schema": "--\n-- Current Database: `app`\n--\n\n"
                     "CREATE TABLE `ticket` (`id` smallint);\n\n"
                     "-- trigger audit on ticket, read from the data directory\n"
                     "CREATE DEFINER=`root`@`localhost` TRIGGER audit AFTER UPDATE ON ticket "
                     "FOR EACH ROW\n  INSERT INTO ticket_audit VALUES (OLD.id);\n"}
        found = report.schema_triggers(env)
        self.assertEqual(list(found), [("app", "ticket")])
        self.assertTrue(found[("app", "ticket")][0].startswith("CREATE DEFINER"))


class Space(unittest.TestCase):
    def test_the_deepest_mount_that_holds_the_datadir(self):
        env = report.Env(variables={"datadir": "/var/lib/mysql/"})
        env.files = {"df": "Filesystem Type Size Used Avail Use% Mounted on\n"
                           "overlay overlay 59G 4.6G 52G 9% /\n"
                           "/dev/vdb1 ext4 200G 150G 50G 75% /var/lib/mysql\n"
                           "/dev/vdc1 ext4 10G 1G 9G 10% /var/lib/mysql-files\n"}
        self.assertTrue(report.datadir_space(env).startswith("50G free of 200G (75% used) on "
                                                             "/var/lib/mysql"))


class WholeReport(WithCollection):
    def test_names_from_the_server_cannot_add_markup(self):
        evil = "<img src=x onerror=alert(1)>"
        self.collection.status(steady)
        self.collection.speeds()
        self.collection.processlist(lambda minute: [
            (7, evil, f"{evil}:1", "Query", 4, f"Waiting {evil}", f"SELECT `{evil}` FROM edit_log")])
        (self.collection.env / "mariadb_schema").write_text(
            "USE `app`;\n\nCREATE TABLE `edit_log` (\n"
            f"  `id` int(11) NOT NULL COMMENT '{evil}',\n  PRIMARY KEY (`id`)\n) ENGINE=InnoDB;\n")
        notes = self.collection.root / "notes.json"
        notes.write_text(json.dumps({"annotations": [
            {"section": "summary", "title": evil, "author": evil, "body": evil}]}))
        page, text = self.collection.render("--annotations", str(notes))
        self.assertNotIn("<img src=x", page)
        self.assertIn("### app.edit_log", text)
        self.assertIn("### Statements with two speeds", text)

    def test_metrics_alone(self):
        self.collection.status(steady)
        for path in self.collection.env.iterdir():
            path.unlink()
        self.collection.env.rmdir()
        _, text = self.collection.render()
        self.assertIn("### Timeline", text)

    def test_environment_alone(self):
        self.collection.speeds()
        for path in self.collection.metrics.iterdir():
            path.unlink()
        self.collection.metrics.rmdir()
        _, text = self.collection.render()
        self.assertIn("### Statements with two speeds", text)



class Tables(unittest.TestCase):
    def test_times_stay_whole_but_attributes_do_not_change(self):
        cell = report.keep_times_whole(
            '<strong>12-17 23:49–23:52</strong>; 2026-12-17 23:59:56 <a title="12-17 23:00">x</a>')
        self.assertIn('<span class="ts">12-17 23:49</span>', cell)
        self.assertIn('<span class="ts">2026-12-17 23:59:56</span>', cell)
        self.assertIn('title="12-17 23:00"', cell)



class Prepared(unittest.TestCase):
    class Status:
        def __init__(self, **values):
            self.values = values

        def num(self, name):
            return float(self.values.get(name, 0))

        def var(self, name, default=""):
            return self.values.get(name, default)

    def test_a_prepared_workload_is_named(self):
        note = report.prepared_note(self.Status(Com_stmt_execute=600, Questions=1000))
        self.assertIn("60% of the statements", note)
        self.assertIn("MDEV-38103", note)

    def test_a_few_prepared_statements_are_not(self):
        self.assertEqual(report.prepared_note(self.Status(Com_stmt_execute=10, Questions=1000)), "")
        self.assertEqual(report.prepared_note(None), "")

    def test_nothing_is_said_about_tables_that_are_off(self):
        self.assertEqual(report.prepared_note(self.Status(
            Com_stmt_execute=600, Questions=1000, performance_schema="OFF")), "")



class TableActivity(unittest.TestCase):
    """Rows read and written per table, sampled once a minute."""

    @staticmethod
    def samples(inserts_per_minute):
        start = report.parse_timestamp("2026-12-18_01-00-00")
        out, total = [], 0.0
        for i, rate in enumerate([0] + inserts_per_minute):
            total += rate
            out.append((start + report.timedelta_seconds(60 * i),
                        {"wikiload.wiki_page": [1000.0 * i, total, 0.0, 0.0]}))
        return out

    def test_a_burst_of_inserts_is_listed(self):
        loads = report.table_loads(self.samples([100, 100, 100, 900, 800, 100, 100, 100]), 60)
        self.assertEqual(loads[0].table, "wikiload.wiki_page")
        html = report.render_table_loads(report.Timeline(step=60, rows=[], tables=loads), "%H:%M")
        self.assertIn("Tables over time", html)
        self.assertIn("inserted", html)
        self.assertNotIn(">read<", html)  # steady at 1,000 a minute

    def test_a_rebuilt_table_is_not_a_drop(self):
        samples = self.samples([100] * 8)
        samples[4][1]["wikiload.wiki_page"] = [0.0, 0.0, 0.0, 0.0]  # the counters started again
        loads = report.table_loads(samples, 60)
        self.assertTrue(all(v >= 0 for v in loads[0].rows["inserted"].values()))



class WindowSize(unittest.TestCase):
    def test_the_window_says_how_much_was_collected(self):
        window = report.Window(start=report.parse_timestamp("2026-12-18_09-00-00"),
                               stop=report.parse_timestamp("2026-12-18_10-00-00"),
                               collected_bytes=5 * 1024 * 1024)
        self.assertIn("5.0 MB of samples on disk", report.format_window_data(window))
        window.collected_bytes = 0
        self.assertNotIn("on disk", report.format_window_data(window))



class CronMatch(unittest.TestCase):
    def test_a_statement_run_twice_by_hand_is_not_the_jobs(self):
        job = report.parse_crontabs("# /etc/cron.d/report\n*/15 * * * * root /usr/local/bin/report\n")[0]
        rows = [{"statement": "ALTER TABLE t FORCE", "count_star": "2",
                 "first_seen": "2026-12-17 23:46:30", "last_seen": "2026-12-18 09:46:40"},
                {"statement": "REPLACE INTO stats SELECT", "count_star": "30",
                 "first_seen": "2026-12-17 23:45:20", "last_seen": "2026-12-18 09:45:20"}]
        matched = report.statements_on_schedule(job, rows, "count_star", lambda r: 30.0)
        self.assertEqual([r["statement"] for r in matched], ["REPLACE INTO stats SELECT"])


ERRORLOG = Path(__file__).resolve().parent.parent / "shell-plugin" / "vibe_dba" / "errorlog.py"
spec = importlib.util.spec_from_file_location("vibe_dba_errorlog", ERRORLOG)
errorlog = importlib.util.module_from_spec(spec)
sys.modules["vibe_dba_errorlog"] = errorlog
spec.loader.exec_module(errorlog)


class StretchPeak(unittest.TestCase):
    def test_a_longer_stretch_says_when_its_peak_was(self):
        at = datetime(2026, 12, 18, 9, 38)
        values = {at + timedelta(minutes=i): v for i, v in enumerate([1500, 11400, 6000, 1500])}
        values[at + timedelta(minutes=10)] = 1600
        text = report.stretches_text(report.find_stretches(values, 763, 1.5, 10, 60), "%H:%M",
                                     report.format_number)
        self.assertIn("09:38–09:41</strong> (peak 11.4k at 09:39, 14.9×)", text)
        self.assertIn("09:48</strong> (1.6k, 2.1×)", text)


INNODB_WAITS = """------------------------
LATEST DETECTED DEADLOCK
------------------------
2026-12-18 10:05:01 0x1
*** (1) TRANSACTION:
TRANSACTION 1, ACTIVE 0 sec starting index read
LOCK WAIT 3 lock struct(s), heap size 1128, 2 row lock(s)
MariaDB thread id 5, OS thread handle 1, query id 2 172.18.0.1 wikiapp Updating
UPDATE page_stats SET views = views + 1 WHERE lang = 'fi' AND page_id = 7
*** WAITING FOR THIS LOCK TO BE GRANTED:
RECORD LOCKS space id 9 page no 3 n bits 80 index PRIMARY of table `wikiload`.`page_stats` trx id 1 lock_mode X waiting
------------
TRANSACTIONS
------------
---TRANSACTION 2181390, ACTIVE 1 sec starting index read
mysql tables in use 1, locked 1
LOCK WAIT 2 lock struct(s), heap size 1120, 1 row lock(s)
MariaDB thread id 6973, OS thread handle 2, query id 3 172.18.0.1 wikiapp Searching rows for update
UPDATE ticket SET status = 'closed' WHERE status = 'open' ORDER BY id LIMIT 1
------- TRX HAS BEEN WAITING 2145233 us FOR THIS LOCK TO BE GRANTED:
RECORD LOCKS space id 56 page no 4 n bits 320 index status of table `wikiload`.`ticket` trx id 2181390 lock_mode X waiting
Record lock, heap no 6 PHYSICAL RECORD: n_fields 2; compact format; info bits 0
------------------
---TRANSACTION 2181391, ACTIVE 12 sec
LOCK WAIT 1 lock struct(s), heap size 1120, 0 row lock(s)
MariaDB thread id 6980, OS thread handle 3, query id 4 localhost root Waiting
ALTER TABLE edit_log FORCE
------- TRX HAS BEEN WAITING 12 SEC FOR THIS LOCK TO BE GRANTED:
TABLE LOCK table `wikiload`.`edit_log` trx id 2181391 lock mode X waiting
---TRANSACTION 2181392, ACTIVE 200 sec
2 lock struct(s), heap size 1128, 2 row lock(s)
MariaDB thread id 7115, OS thread handle 4, query id 5 172.18.0.1 wikiapp
"""


class LockWaits(WithCollection):
    def test_waits_name_their_lock_and_the_likely_holder(self):
        self.collection.status(steady)
        with gzip.open(self.collection.metrics / "innodb_status.out.gz", "wt") as f:
            for minute in range(3):
                f.write(stamp(START + timedelta(minutes=minute, seconds=1)) + INNODB_WAITS)
        timeline = self.collection.timeline()
        waits = timeline.lock_waits
        self.assertEqual(len(waits), 6)
        ticket, alter = waits[:2]
        self.assertEqual((ticket.thread, ticket.account, ticket.lock),
                         ("6973", "wikiapp", "index status of `wikiload`.`ticket`"))
        self.assertAlmostEqual(ticket.seconds, 2.145233)
        self.assertEqual(ticket.statement,
                         "UPDATE ticket SET status = ? WHERE status = ? ORDER BY id LIMIT ?")
        self.assertEqual((alter.lock, alter.seconds), ("table lock on `wikiload`.`edit_log`", 12))
        html_ = report.render_lock_waits(timeline, {}, "%H:%M:%S", None)
        self.assertIn("thread 7115 (wikiapp, 2 row locks)", html_)
        self.assertNotIn("page_stats", html_)


    def test_10_5_says_mysql_thread_and_seconds(self):
        self.collection.status(steady)
        old = (INNODB_WAITS.replace("MariaDB thread id", "MySQL thread id")
               .replace("WAITING 2145233 us FOR", "WAITING 2 SEC FOR"))
        with gzip.open(self.collection.metrics / "innodb_status.out.gz", "wt") as f:
            for minute in range(3):
                f.write(stamp(START + timedelta(minutes=minute, seconds=1)) + old)
        waits = self.collection.timeline().lock_waits
        self.assertEqual([(w.thread, w.account, w.seconds) for w in waits[:1]],
                         [("6973", "wikiapp", 2)])
        opened = report.parse_open_transactions(self.collection.metrics / "innodb_status.out.gz")
        self.assertIn("7115", [row[0] for row in opened[0][1]])


class DeadlockMinutes(unittest.TestCase):
    def test_each_minute_once_with_its_count(self):
        times = [datetime(2026, 12, 17, 23, 59, 50), datetime(2026, 12, 18, 10, 5, 1),
                 datetime(2026, 12, 18, 10, 5, 40), datetime(2026, 12, 18, 10, 6, 2)]
        self.assertEqual(report.deadlock_minutes(times),
                         "2026-12-17 23:59, 2026-12-18 10:05 (2), 10:06")


# As MariaDB 10.5.29 printed it, without the record dumps.
DEADLOCK_10_5 = """
------------------------
LATEST DETECTED DEADLOCK
------------------------
2026-12-14 15:23:49 0xf0c525d1a100
*** (1) TRANSACTION:
TRANSACTION 59707, ACTIVE 0 sec starting index read
mysql tables in use 1, locked 1
LOCK WAIT 3 lock struct(s), heap size 1128, 2 row lock(s), undo log entries 2
MySQL thread id 24, OS thread handle 264729533411584, query id 299000 172.20.0.1 web Updating
UPDATE stock SET qty = qty + 1 WHERE id = 3
*** (1) WAITING FOR THIS LOCK TO BE GRANTED:
RECORD LOCKS space id 8 page no 95 n bits 152 index PRIMARY of table `shop`.`stock` trx id 59707 lock_mode X locks rec but not gap waiting
Record lock, heap no 4 PHYSICAL RECORD: n_fields 7; compact format; info bits 0

*** (2) TRANSACTION:
TRANSACTION 59708, ACTIVE 0 sec starting index read
mysql tables in use 1, locked 1
3 lock struct(s), heap size 1128, 2 row lock(s), undo log entries 2
MySQL thread id 25, OS thread handle 264729533718784, query id 299191 172.20.0.1 web Updating
UPDATE stock SET qty = qty + 1 WHERE id = 2
*** (2) HOLDS THE LOCK(S):
RECORD LOCKS space id 8 page no 95 n bits 152 index PRIMARY of table `shop`.`stock` trx id 59708 lock_mode X locks rec but not gap
Record lock, heap no 4 PHYSICAL RECORD: n_fields 7; compact format; info bits 0

*** (2) WAITING FOR THIS LOCK TO BE GRANTED:
RECORD LOCKS space id 8 page no 95 n bits 152 index PRIMARY of table `shop`.`stock` trx id 59708 lock_mode X locks rec but not gap waiting
Record lock, heap no 3 PHYSICAL RECORD: n_fields 7; compact format; info bits 0

*** WE ROLL BACK TRANSACTION (2)
------------
TRANSACTIONS
------------
"""


class DeadlockBefore10_6(WithCollection):
    def test_its_statements_accounts_and_locks_are_read(self):
        deadlock = report.parse_deadlock(DEADLOCK_10_5)
        lock = "lock_mode X locks rec but not gap on `shop`.`stock`, index PRIMARY"
        self.assertEqual([(t.account, t.statement, t.waits_for) for t in deadlock.transactions],
                         [("web@172.20.0.1", "UPDATE stock SET qty = qty + ? WHERE id = ?", lock)] * 2)
        self.assertEqual(deadlock.rolled_back, 2)

    def test_a_counter_that_stays_at_zero_is_not_believed(self):
        self.collection.status(lambda second: {**steady(second), "Innodb_deadlocks": 0})
        with gzip.open(self.collection.metrics / "innodb_status.out.gz", "wt") as f:
            f.write(stamp(START + timedelta(minutes=5)) + DEADLOCK_10_5)
        with open(self.collection.env / "mariadb_global_status", "a") as f:
            f.write("Innodb_deadlocks\t0\n")
        _, text = self.collection.render()
        self.assertIn("Innodb_deadlocks reads 0, but InnoDB printed at least 1", text)
        self.assertNotRegex(text, r"Stayed at zero, so not shown:[^.]*deadlocks")


class ErrorMinutes(unittest.TestCase):
    def test_counted_per_minute_and_shown_for_the_window(self):
        lines = (["2026-12-18  9:48:50 0 [Warning] Access denied for user 'app'@'10.0.0.5' "
                  "(using password: YES)"] * 5
                 + ["2026-12-18  9:49:01 0 [Warning] Aborted connection 0 to db: 'unconnected' "
                    "user: 'unauthenticated' host: 'connecting host' (Too many connections)"] * 3
                 + ["2026-12-18  9:49:02 0 [Note] Something ordinary",
                    "2026-12-18  8:00:00 0 [Warning] Before the window"])
        minutes = {}
        errorlog.summarize(lines, minutes=minutes)
        columns, rows = errorlog.minute_rows(minutes)
        self.assertEqual(columns, errorlog.MINUTE_COLUMNS)
        self.assertEqual([(r[0], r[3]) for r in rows],
                         [("2026-12-18 8:00", 1), ("2026-12-18 9:48", 5), ("2026-12-18 9:49", 3)])
        env = report.Env(tables={"error_log_minutes": [dict(zip(columns, map(str, r))) for r in rows]})
        window = report.Window(start=datetime(2026, 12, 18, 9, 20, 51),
                               stop=datetime(2026, 12, 18, 10, 22))
        text = report.html_to_text(report.render_error_minutes(env, window))
        self.assertRegex(text, r"\n09:48 \| 5\b")
        self.assertRegex(text, r"\n09:49 \|\s*\| 3\b")
        self.assertNotIn("08:00", text)


class WindowConnections(WithCollection):
    def test_peak_and_minutes_at_the_limit(self):
        def sample(second):
            values = steady(second)
            full = 180 <= second < 300
            values["Threads_connected"] = 80 if full else 10
            values["Connection_errors_max_connections"] = 5 * max(0, min(second, 300) - 180)
            return values
        self.collection.status(sample)
        window = report.read_window(self.collection.metrics)
        report.build_charts(self.collection.metrics, window, 900)
        most, at, refused, full = report.window_connections(window, 80)
        self.assertEqual((most, at), (80, START + timedelta(minutes=3)))
        # Ten minutes make a timeline of 30-second steps: four of them at the limit.
        self.assertEqual(window.timeline.step, 30)
        self.assertEqual(full, [START + timedelta(minutes=3, seconds=30 * i) for i in range(4)])
        self.assertEqual(refused, 600)
        env = report.Env(variables={"max_connections": "80"},
                         status={"Max_used_connections": "81", "Connection_errors_max_connections": "600"})
        text = report.html_to_text(report.render_connections(env, window))
        self.assertIn("80, first at 2026-12-14 15:23; at the limit in 2 minutes of the timeline, "
                      "from 15:23", text)
        self.assertIn("600 of them in the metrics window", text)

    def test_refusals_the_server_does_not_count_are_not_denied(self):
        # 40 clients got error 1040 one at a time; the counter for it stayed at 0.
        env = report.Env(variables={"max_connections": "30"},
                         status={"Max_used_connections": "31", "Aborted_connects": "47",
                                 "Connection_errors_max_connections": "0"})
        text = report.html_to_text(report.render_connections(env))
        self.assertIn("How many clients were refused is not known: 47 connection attempts failed", text)
        self.assertIn("Can be too low", text)
        env.status["Max_used_connections"] = "12"
        text = report.html_to_text(report.render_connections(env))
        self.assertNotIn("not known", text)
        self.assertNotIn("Can be too low", text)

    def test_less_than_a_minute_at_the_limit_is_not_none(self):
        self.assertEqual([report.span_text(s) for s in (30, 60, 90, 180)],
                         ["30 seconds", "1 minute", "1 minute", "3 minutes"])


class TriggerStatements(unittest.TestCase):
    def test_statements_run_by_triggers_are_explained(self):
        def note(questions):
            env = report.Env(status={"Com_select": "100", "Com_insert": "900", "Questions": questions})
            return report.html_to_text(report.render_workload_profile(env, report.Window()))
        self.assertIn("than statements received (550), because those that triggers", note("550"))
        self.assertNotIn("triggers", note("1200"))


class Container(unittest.TestCase):
    def test_an_overlay_root_is_a_container(self):
        env = report.Env(files={"mounts": "overlay / overlay rw,relatime,lowerdir=/a 0 0\n"
                                          "/dev/vdb1 /var/lib/mysql ext4 rw 0 0\n"})
        self.assertEqual(report.in_container(env), "its root file system is overlay")
        env.files["mounts"] = "/dev/sda1 / ext4 rw 0 0\n"
        self.assertEqual(report.in_container(env), "")


class FeaturesByVersion(unittest.TestCase):
    def features(self, version):
        env = report.Env(variables={"version": version},
                         tables={"mariadb_features_in_use": [], "mariadb_events": [],
                                 "mariadb_trigger_files": []},
                         files={"mariadb_schema": "-- none"})
        text = report.html_to_text(report.render_features(env))
        listed, _, newer = text.partition("Not in this server")
        return listed, newer

    def test_a_feature_the_server_lacks_is_not_called_available(self):
        listed, newer = self.features("10.6.28-MariaDB-ubu2204-log")
        self.assertNotIn("VECTOR columns", listed)
        self.assertNotIn("Vector indexes", listed)
        self.assertIn("System-versioned tables", listed)
        self.assertIn("which is MariaDB 10.6: VECTOR columns (11.7+), Vector indexes (11.7+).", newer)
        self.assertIn("INET4/INET6/UUID columns", listed)       # INET6 is in 10.6
        listed, newer = self.features("10.4.34-MariaDB")
        self.assertNotIn("INET4/INET6/UUID columns", listed)

    def test_a_new_server_has_them_all(self):
        for version in ("11.8.10-MariaDB", "12.3.4-MariaDB-ubu2404-log", ""):
            listed, newer = self.features(version)
            self.assertIn("VECTOR columns", listed)
            self.assertEqual(newer, "")


class FailedQueries(WithCollection):
    """A query the server refuses must not read as "nothing found"."""

    def refuse(self, *names):
        for name in names:
            (self.collection.env / name).write_text(
                "-----SELECT 1=====\nERROR 1054 (42S22): Unknown column 'x' in 'SELECT'\n")
        (self.collection.env / "native-duplicate-indexes").write_text(
            "----- duplicate or left-prefix covered indexes -----\n"
            "ERROR 1142 (42000): SELECT command denied\n")
        return self.collection.render()[1]

    def test_the_report_says_what_it_could_not_look_at(self):
        text = self.refuse("tables_without_primarykey", "mariadb_autoincrement_fill",
                           "tables_without_secondary_index", "mariadb_features_in_use")
        gaps = text.partition("### Not collected")[2].partition("### Workload profile")[0]
        for subject in ("Tables without a primary key", "Auto-increment headroom",
                        "Redundant indexes", "MariaDB features in use"):
            self.assertIn(subject + " | ERROR 1", gaps)
        for claim in ("No InnoDB tables are missing a primary key", "No auto-increment columns found",
                      "No index is covered by another", "Every large table has at least one",
                      "No MariaDB-specific features were detected", "Every tracked feature is in use",
                      "row history without triggers"):
            self.assertNotIn(claim, text)

    def test_a_failed_security_check_is_not_a_pass(self):
        text = self.refuse("non_local_root_accounts", "security_empty_passwords")
        self.assertIn("(2 checks failed, see Not collected)", text)
        self.assertIn("Not checked: root from other hosts, accounts with no password.", text)

    def test_nothing_is_said_when_all_queries_ran(self):
        text = self.collection.render()[1]
        self.assertNotIn("Not collected", text)
        self.assertNotIn("could not sample everything", text)

    def test_a_server_that_would_not_say_is_not_called_no_replica(self):
        (self.collection.env / "mariadb_replica_status").write_text(
            "ERROR 1227: Access denied; you need (at least one of) the SLAVE MONITOR privilege(s) "
            "for this operation\n")
        text = self.collection.render()[1]
        self.assertNotIn("Not configured as a replica", text)
        self.assertIn("Whether this server is a replica | ERROR 1227", text)

    def test_a_statement_that_fails_in_every_sample_is_reported(self):
        # The collector writes the server's refusal into the stream, not into collector-errors.log.
        self.collection.status(steady)
        with gzip.open(self.collection.metrics / "innodb_status.out.gz", "wt") as f:
            for minute in range(3):
                f.write(stamp(START + timedelta(minutes=minute))
                        + "ERROR 1227: Access denied; you need (at least one of) the PROCESS "
                          "privilege(s) for this operation\n")
        text = self.collection.render()[1]
        self.assertRegex(text, r"innodb_status\.out: ERROR 1227: .*\(3 of 3 samples\)")
        self.assertIn("shows only the collector's own sessions", text)

    def test_sizes_that_are_null_do_not_stop_the_report(self):
        # What an account that sees only its own database gets: the list of the ten largest
        # tables fills up with the server's own views, which have no row count.
        (self.collection.env / "top10_large_tables").write_text(tsv(
            ("tbl", "engine", "table_rows", "data_gb", "index_gb", "total_gb"),
            [("shop.orders", "InnoDB", 199800, "0.01", "0.01", "0.02"),
             ("shop.gone", "NULL", "NULL", "NULL", "NULL", "NULL"),
             ("information_schema.PARTITIONS", "Aria", "NULL", "0.00", "0.00", "0.00")]))
        largest = self.collection.render()[1].partition("### Largest tables")[2][:300]
        self.assertIn("shop.orders | InnoDB | 199,800", largest)
        self.assertNotIn("information_schema", largest)


class PerformanceSchemaOff(unittest.TestCase):
    def test_reads_nobody_counted_are_not_none(self):
        # With it off, the tables exist and are empty: the query runs and returns nothing.
        def row(state):
            env = report.Env(variables={"performance_schema": state},
                             tables={"pfs_index_reads": [], "tables_without_secondary_index": [
                                 {"table_schema": "shop", "table_name": "stock",
                                  "table_rows": "34856", "size_mb": "4.0"}]})
            return report.html_to_text(report.render_schema(env))
        self.assertIn("stock | 34,856 | 4.0 | – |", row("OFF"))
        self.assertIn("stock | 34,856 | 4.0 | none read |", row("ON"))


class RedoLogFiles(unittest.TestCase):
    def test_the_log_is_all_its_files(self):
        # MariaDB 10.4 has two log files by default.
        def text(files):
            env = report.Env(variables={"innodb_log_file_size": str(48 * 1024 ** 2), **files})
            window = report.Window(redo=report.RedoPressure(
                peak_age=1e6, max_age=8e7, peak_time=None, peak_minute_bytes=24 * 1024 ** 2))
            return report.html_to_text(report.render_innodb(env, window))
        two = text({"innodb_log_files_in_group": "2"})
        self.assertIn("48.0 MB in each of 2 files", two)
        self.assertIn("the log holds 4.0 minutes", two)
        self.assertIn("the log holds 2.0 minutes", text({}))


class Roles(unittest.TestCase):
    def test_a_role_has_grants_under_its_name(self):
        env = report.Env(files={"native-show-grants":
                                "##### SHOW GRANTS FOR 'reporting' #####\n"
                                "GRANT SELECT ON `shop`.* TO `reporting`\n\n"
                                "##### SHOW GRANTS FOR 'app'@'%' #####\n"
                                "GRANT USAGE ON *.* TO `app`@`%`\n"})
        self.assertEqual(report.account_grants(env),
                         {("reporting", ""): ["GRANT SELECT ON `shop`.* TO `reporting`"],
                          ("app", "%"): ["GRANT USAGE ON *.* TO `app`@`%`"]})


if __name__ == "__main__":
    unittest.main()
