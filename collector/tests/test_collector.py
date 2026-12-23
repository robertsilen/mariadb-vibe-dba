"""The collector's own behaviour: its files, time limits, lost connections and what it makes
of odd answers. Run from the repository root:

    python3 -m unittest discover -s collector/tests
"""

import gzip
import os
import stat
import sys
import tarfile
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import test_redact  # noqa: F401  (puts a stand-in for the shell's module in place)
from vibe_dba import common, environment, metrics, slowlog

DBError = sys.modules["mysqlsh"].DBError


def db_error(code, text="no"):
    error = DBError(text)
    error.code, error.msg, error.sqlstate = code, text, ""
    return error


class Session:
    """Answers statements from a dict of rows, or raises the exception found there."""

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.sent = []
        self.closed = False

    def run_sql(self, sql):
        self.sent.append(sql)
        rows = self.answers.get(sql, [])
        if isinstance(rows, Exception):
            raise rows
        labels = [types.SimpleNamespace(column_label=f"c{n}") for n in range(len(rows[0]) if rows else 1)]
        return types.SimpleNamespace(get_columns=lambda: labels, fetch_all=lambda: rows,
                                     fetch_one=lambda: rows[0] if rows else None)

    def close(self):
        self.closed = True


class Folder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.out = self.root / "collect" / "db_environment_x"
        common.make_private_dir(str(self.out))

    def context(self, answers=None, **kwargs):
        return common.Context(Session(answers), str(self.out), False, False, **kwargs)

    def mode(self, path):
        return stat.S_IMODE(os.stat(path).st_mode)


class PrivateFiles(Folder):
    def test_only_the_owner_can_read_a_collection(self):
        old = os.umask(0)
        self.addCleanup(os.umask, old)
        ctx = self.context()
        ctx.write("a", "x")
        ctx.append("b", "x")
        (self.root / "source").write_text("x")
        ctx.capture_file("c", str(self.root / "source"))
        stream = metrics._Stream(ctx, "d.out.gz", 1, lambda _: "x")
        stream.write_sample(ctx)
        stream.close()
        with mock.patch("builtins.print"):
            package = common.finalize(str(self.out), True, False)
        self.assertEqual(self.mode(self.out), 0o700)
        self.assertEqual({p.name: self.mode(p) for p in self.out.iterdir()},
                         dict.fromkeys(("a", "b", "c", "d.out.gz"), 0o600))
        self.assertEqual(self.mode(package), 0o600)
        with tarfile.open(package) as tar:
            self.assertEqual(len(tar.getnames()), 5)

    def test_a_directory_or_link_that_is_there_already_is_refused(self):
        link = self.root / "link"
        link.symlink_to(self.root)
        for path in (self.out, link):
            with self.assertRaises(FileExistsError):
                common.make_private_dir(str(path))
        Path(str(self.out) + ".tgz").symlink_to(self.root / "victim")
        with self.assertRaises(FileExistsError):
            common.finalize(str(self.out), True, False)
        self.assertFalse((self.root / "victim").exists())

    def test_a_name_stays_one_part_of_the_path(self):
        for name, safe in (("db1.example.com", "db1.example.com"), ("../../etc/x", "_.._etc_x"),
                           ("a/b", "a_b"), ("..", "server"), ("", "server"), ("köp", "köp")):
            self.assertEqual(common.safe_name(name), safe)


class Limits(unittest.TestCase):
    ASK = "SELECT @@SESSION.max_statement_time", "SELECT @@SESSION.lock_wait_timeout"

    def limits(self, statement, lock, seconds=60.0):
        session = Session({self.ASK[0]: statement, self.ASK[1]: lock})
        before = common.set_limits(session, seconds)
        common.restore_limits(session, before)
        return [s for s in session.sent if s.startswith("SET")]

    def test_set_and_put_back(self):
        self.assertEqual(self.limits([("0.000000",)], [("86400",)]), [
            "SET SESSION max_statement_time = 60", "SET SESSION lock_wait_timeout = 5",
            "SET SESSION max_statement_time = 0", "SET SESSION lock_wait_timeout = 86400"])

    def test_a_shorter_limit_of_the_server_stays(self):
        self.assertEqual(self.limits([("2.5",)], [("1",)]), [])
        self.assertEqual(self.limits([("2.5",)], [("1",)], 0.0), [
            "SET SESSION max_statement_time = 0", "SET SESSION max_statement_time = 2.5"])

    def test_a_server_without_the_variable(self):
        self.assertEqual(self.limits(db_error(1193), [("31536000",)]), [
            "SET SESSION lock_wait_timeout = 5", "SET SESSION lock_wait_timeout = 31536000"])


class LostConnection(Folder):
    def test_a_new_session_takes_over_when_the_server_is_back(self):
        fresh = Session({"Q": [("1",)]})
        reconnect = mock.Mock(side_effect=[db_error(2002, "refused"), fresh])
        ctx = self.context({"Q": db_error(2006, "gone")}, reconnect=reconnect)
        old = ctx.session
        with mock.patch.object(time, "monotonic", side_effect=[100, 100, 100.5, 101.5, 101.5]):
            self.assertIn("ERROR 2006", ctx.query_text("Q"))
            self.assertIn("ERROR 2002", ctx.query_text("Q"))  # tried, and refused
            self.assertIn("ERROR 2002", ctx.query_text("Q"))  # not tried again so soon
            self.assertEqual(ctx.query_text("Q", "plain"), "1\n")
        self.assertEqual(reconnect.call_count, 2)
        self.assertTrue(old.closed)
        self.assertEqual(ctx.query_text("Q", "plain"), "1\n")

    def test_other_errors_and_other_peoples_sessions(self):
        reconnect = mock.Mock()
        ctx = self.context({"Q": db_error(1969, "too slow")}, reconnect=reconnect)
        ctx.query_text("Q")
        ctx.query_text("Q")
        ctx = self.context({"Q": db_error(2006, "gone")})
        ctx.query_text("Q")
        self.assertIn("ERROR 2006", ctx.query_text("Q"))
        reconnect.assert_not_called()


class Local(unittest.TestCase):
    def local(self, uri, hostname, datadir):
        shell = types.SimpleNamespace(parse_uri=lambda _: uri)
        session = Session({"SELECT @@hostname, @@datadir": [(hostname, datadir)]})
        session.uri = "x"
        with mock.patch("socket.gethostname", return_value="laptop.local"):
            return common.server_is_local(shell, session)

    def test_a_port_on_localhost_can_be_a_tunnel(self):
        here = tempfile.gettempdir()
        self.assertFalse(self.local({"host": "127.0.0.1"}, "db1", "/no/such/dir/"))
        self.assertFalse(self.local({"host": "db1"}, "db1", here))
        self.assertTrue(self.local({"host": "127.0.0.1"}, "laptop", "/no/such/dir/"))
        self.assertTrue(self.local({"host": "localhost"}, "name-on-another-network", here))
        self.assertTrue(self.local({"socket": "/run/x.sock"}, "db1", "/no/such/dir/"))


class Tools(Folder):
    def test_they_end_by_themselves_and_before_the_files_are_closed(self):
        ctx = self.context()
        with mock.patch.object(metrics, "OS_COMMANDS", (("tool.out.gz", ["echo", "1"]),)):
            for seconds, samples in ((90.5, 91 + metrics.OS_MARGIN), (None, metrics.OS_LONGEST)):
                procs = metrics._start_os_commands(ctx, seconds)
                procs[0][0].wait()
                full = mock.Mock()
                full.close.side_effect = OSError(28, "No space left on device")
                with mock.patch("builtins.print"):
                    metrics._finish_files(ctx, procs, [full])
                with gzip.open(self.out / "tool.out.gz", "rt") as f:
                    self.assertEqual(f.read(), f"1 {samples}\n")
        self.assertIn("No space left", (self.out / "collector-errors.log").read_text())


class Schema(Folder):
    def test_a_database_that_disappears_does_not_take_the_others_with_it(self):
        gone = db_error(1049, "Unknown database 'tmp'")
        tables = ("SELECT table_name, table_type FROM information_schema.tables "
                  "WHERE table_schema = '%s' ORDER BY table_type = 'VIEW', table_name")
        text = environment.schema_ddl(self.context({
            "SHOW DATABASES": [("tmp",), ("shop",)],
            "SHOW CREATE DATABASE `tmp`": gone, "SHOW TRIGGERS FROM `tmp`": gone,
            tables % "shop": [("orders", "BASE TABLE")],
            "SHOW CREATE TABLE `shop`.`orders`": [("orders", "CREATE TABLE `orders` (a int)")]}))
        self.assertIn("-- ERROR reading the triggers of tmp: Unknown database 'tmp'", text)
        self.assertIn("CREATE TABLE `orders` (a int);", text)

    def test_file_names(self):
        ctx = self.context({"SELECT CONVERT(_filename'k@1ip@0020@0lr' USING utf8mb4)": [("köp år",)]})
        for name, plain in (("shop", "shop"), ("k@1ip@0020@0lr", "köp år"), ("a@002db", "a-b"),
                            ("it's@0020", "it's ")):
            self.assertEqual(environment._decode_filename(ctx, name), plain)
        self.assertEqual(len(ctx.session.sent), 2)  # nothing with a quote in it is sent


class DuplicateIndexes(unittest.TestCase):
    def pairs(self, *indexes):
        rows = [("db", "t", name, kind, unique, column, order, prefix)
                for name, kind, unique, columns in indexes
                for column, order, prefix in columns]
        return [r[2:] for r in environment.duplicate_indexes(rows)]

    def test_the_first_columns_of_a_longer_index(self):
        a, b = ("a", "A", None), ("b", "A", None)
        self.assertEqual(self.pairs(("a", "BTREE", 1, [a]), ("ab", "BTREE", 1, [a, b]),
                                    ("b", "BTREE", 1, [b])), [("a", "ab", "a", "NO")])
        self.assertEqual(self.pairs(("x", "BTREE", "0", [a]), ("y", "BTREE", "1", [a])),
                         [("x", "y", "a", "YES"), ("y", "x", "a", "NO")])

    def test_a_shorter_prefix_covers_nothing_longer(self):
        whole, ten, five = ("a", "A", None), ("a", "A", "10"), ("a", "A", 5)
        self.assertEqual(self.pairs(("ten", "BTREE", 1, [ten]), ("whole", "BTREE", 1, [whole]),
                                    ("five", "BTREE", 1, [five])),
                         [("ten", "whole", "a", "NO"), ("five", "ten", "a", "NO"),
                          ("five", "whole", "a", "NO")])

    def test_order_and_kind(self):
        up, down, b = ("a", "A", None), ("a", "D", None), ("b", None, None)
        self.assertEqual(self.pairs(("up", "BTREE", 1, [up]), ("down", "BTREE", 1, [down])), [])
        text = ("a", None, None)
        self.assertEqual(self.pairs(("f", "FULLTEXT", 1, [text]), ("g", "FULLTEXT", 1, [text, b])), [])
        self.assertEqual(self.pairs(("f", "FULLTEXT", 1, [text]), ("t", "BTREE", 1, [text])), [])


class SlowLog(unittest.TestCase):
    def test_an_entry_without_a_statement_leaves_nothing_behind(self):
        log = """# Time: 261223 10:00:00
# User@Host: repl[repl] @ replica1 []
# Thread_id: 4  Schema:   QC_hit: No
# Query_time: 1.500000  Lock_time: 0.000000  Rows_sent: 0  Rows_examined: 7
# administrator command: Binlog Dump;
# User@Host: app[app] @ localhost []
# Thread_id: 5  Schema: shop  QC_hit: No
# Query_time: 9.000000  Lock_time: 0.000000  Rows_sent: 1  Rows_examined: 3000
SET timestamp=1798058006;
SELECT 1;""".splitlines()
        entries = list(slowlog.parse(log))
        self.assertEqual([(e["query_time"], e["rows_examined"], e["schema"]) for e in entries],
                         [("9.000000", "3000", "shop")])


if __name__ == "__main__":
    unittest.main()
