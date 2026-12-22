"""Tests for what the collector takes out before it writes. Standard library only:

    python3 -m unittest discover collector/tests
"""

import gzip
import sys
import tempfile
import types
import unittest
from pathlib import Path

from test_report import WithCollection, report, tsv

# The plugin runs inside MariaDB Shell, whose module it imports for one exception class.
if "mysqlsh" not in sys.modules:
    sys.modules["mysqlsh"] = types.ModuleType("mysqlsh")
    sys.modules["mysqlsh"].DBError = type("DBError", (Exception,), {})
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shell-plugin"))

from vibe_dba import common, environment, metrics, redact  # noqa: E402

SECRET = "s3cr3t"
HASH = "*" + "0123456789ABCDEF" * 2 + "01234567"
ON = "GRANT USAGE ON *.* TO `app`@`%`"

# SHOW GRANTS lines as the server prints them: with the secret, and as they are written.
GRANTS = [
    (f"{ON} IDENTIFIED BY PASSWORD '{HASH}'", f"{ON} IDENTIFIED BY PASSWORD '<removed>'"),
    (f"GRANT ALL PRIVILEGES ON *.* TO `adm`@`%` IDENTIFIED BY PASSWORD '{HASH}' WITH GRANT OPTION",
     "GRANT ALL PRIVILEGES ON *.* TO `adm`@`%` IDENTIFIED BY PASSWORD '<removed>' WITH GRANT OPTION"),
    (f"{ON} IDENTIFIED BY PASSWORD '{HASH}' REQUIRE SUBJECT '/CN=x' WITH MAX_USER_CONNECTIONS 5",
     f"{ON} IDENTIFIED BY PASSWORD '<removed>' REQUIRE SUBJECT '/CN=x' WITH MAX_USER_CONNECTIONS 5"),
    (f"{ON} IDENTIFIED VIA ed25519 USING '{SECRET}+/x' OR mysql_native_password USING '{HASH}' "
     "OR unix_socket",
     f"{ON} IDENTIFIED VIA ed25519 USING '<removed>' OR mysql_native_password USING '<removed>' "
     "OR unix_socket"),
    # The server does not escape a quote in the string, and SHA-2 salts are random bytes.
    (f"{ON} IDENTIFIED VIA caching_sha2_password USING '$A$005$a'b\\\\{SECRET}\\n' REQUIRE SSL",
     f"{ON} IDENTIFIED VIA caching_sha2_password USING '<removed>' REQUIRE SSL"),
    (f"{ON} IDENTIFIED VIA parsec USING 'P0:{SECRET}:{SECRET}'",
     f"{ON} IDENTIFIED VIA parsec USING '<removed>'"),
    # No secret: no password, a socket login, and a password nobody can use.
    (ON, ON),
    (f"{ON} IDENTIFIED VIA unix_socket", f"{ON} IDENTIFIED VIA unix_socket"),
    (f"{ON} IDENTIFIED VIA mysql_native_password USING 'invalid' OR unix_socket",) * 2,
]


class Grants(unittest.TestCase):
    def test_every_plugin_keeps_its_name_and_loses_its_string(self):
        for collected, written in GRANTS:
            self.assertEqual(redact.text(collected + "\n"), written + "\n")


class Text(unittest.TestCase):
    def test_secrets_are_taken_out(self):
        for line in (
                # Statements
                f"CREATE USER a IDENTIFIED BY '{SECRET}'",
                f"ALTER USER a IDENTIFIED BY\n  '{SECRET}'",
                f"ALTER USER a IDENTIFIED VIA ed25519 USING PASSWORD('{SECRET}') OR unix_socket",
                f"CREATE USER a IDENTIFIED VIA unix_socket OR ed25519 USING PASSWORD('{SECRET}')",
                f"CREATE USER a IDENTIFIED WITH x AS '{SECRET}'",
                f"SET PASSWORD FOR a = PASSWORD(\"{SECRET}\")",
                f"SET PASSWORD FOR 'a'@'%' = '{SECRET}'",
                f"CHANGE MASTER TO MASTER_USER='r', MASTER_PASSWORD = '{SECRET}', MASTER_PORT=1",
                f"CREATE SERVER s FOREIGN DATA WRAPPER mysql OPTIONS (USER 'u', PASSWORD '{SECRET}')",
                f"UPDATE t SET `password`='{SECRET}' WHERE id=1",
                f"SELECT id FROM s WHERE session_token = '{SECRET}'",
                # Cut off by a length limit, at the end of a line and of a column
                f"ALTER USER a IDENTIFIED BY '{SECRET}",
                f"DO ALTER USER a IDENTIFIED BY '{SECRET}\t2026-12-21",
                # An escaped quote, as it is and with the backslash doubled in batch format
                f"ALTER USER a IDENTIFIED BY 'x\\'{SECRET}'",
                f"ALTER USER a IDENTIFIED BY 'x\\\\'{SECRET}'",
                f"ALTER USER a IDENTIFIED BY 'x''{SECRET}'",
                # Table options
                f"ENGINE=FEDERATED CONNECTION='mysql://u:{SECRET}@db.example/app/t'",
                f"ENGINE=FEDERATED CONNECTION='mysql://u:p@{SECRET}@db.example/app/t'",
                f"ENGINE=SPIDER COMMENT='wrapper \"mysql\", user \"u\", password \"{SECRET}\"'",
                f"ENGINE=CONNECT CONNECTION='DSN=x;UID=u;PWD={SECRET};'",
                f"ENGINE=CONNECT OPTION_LIST='user=u,password={SECRET},host=h'",
                # Command lines: cron jobs, /proc/cmdline
                f"0 1 * * * root mariadb-dump -u root -p{SECRET} app > /b.sql",
                f"0 1 * * * root /usr/bin/mysqldump --password='{SECRET}' app",
                f"0 1 * * * root mysqldump --password=a,{SECRET} app",
                f"0 1 * * * root MYSQL_PWD={SECRET} mysql -e 'CALL app.run()'",
                f"DB_PASS={SECRET}",
                f"0 1 * * * root sshpass -p {SECRET} scp a b:",
                f"0 1 * * * root mydumper -u root -p {SECRET} -o /b",
                f"0 1 * * * root pt-kill h=db,u=root,p={SECRET}",
                f"0 1 * * * root curl -s -u me:{SECRET} https://example.com/ping",
                f"0 1 * * * root curl -H 'Authorization: Bearer {SECRET}' https://example.com",
                f"0 1 * * * root AWS_SECRET_ACCESS_KEY={SECRET} aws s3 sync /b s3://b",
                f"root=/dev/sda1 netroot=iscsi://u:{SECRET}@10.0.0.1/x quiet",
                # Variables and logs
                f"report_password\t{SECRET}",
                f"ssl_passphrase\t{SECRET}",
                f"file_key_management_filekey\t{SECRET}",
                f"[Entrypoint]: GENERATED ROOT PASSWORD: {SECRET}",
                f"[ERROR] Slave SQL: Error on query 'GRANT SELECT ON a.* TO b IDENTIFIED BY '{SECRET}''",
        ):
            with self.subTest(line=line):
                written = redact.text(line)
                self.assertNotIn(SECRET, written)
                self.assertIn(redact.REMOVED, written)
                self.assertEqual(redact.text(written), written)
                if "\n" not in line:
                    self.assertEqual(redact.lines([line]), [written])
        self.assertNotIn(HASH, redact.text(f"a hash somewhere else: {HASH}."))

    def test_the_rest_of_the_line_stays(self):
        self.assertEqual(
            redact.text(f"30 3 * * * root mariadb-dump -h db -p{SECRET} app | gzip > /b.gz"),
            "30 3 * * * root mariadb-dump -h db -p<removed> app | gzip > /b.gz")
        self.assertEqual(
            redact.text(f"MASTER_PASSWORD = '{SECRET}', MASTER_PORT=3306"),
            "MASTER_PASSWORD = '<removed>', MASTER_PORT=3306")
        self.assertEqual(redact.text(f"mysql://u:{SECRET}@db:3306/app"),
                         "mysql://u:<removed>@db:3306/app")

    def test_what_is_no_secret_does_not_change(self):
        for line in (
                "`password` varchar(80) NOT NULL DEFAULT '' COMMENT 'password hash',",
                "  KEY `token` (`token`),",
                "`kind` enum('password','token','none') DEFAULT 'none'",
                "UPDATE t SET password='' WHERE id=1",
                # The shape of a statement, which the slow log and the digests must agree on
                "UPDATE t SET password=? WHERE id=?",
                "UPDATE t SET password=PASSWORD(?) WHERE id=?",
                "SELECT IF(plugin IN ('mysql_native_password','mysql_old_password'),'a','b')",
                "[Warning] Plugin 'caching_sha2_password' is of maturity level gamma while 'x'",
                "[Warning] Access denied for user 'app'@'10.0.0.1' (using password: YES)",
                "Com_set_password\t0",
                "disconnect_on_expired_password\tOFF",
                "report_password\t",
                "file_key_management_filekey\tFILE:/etc/mysql/key",
                "0 1 * * * root mariadb -h db -P3306 -e 'CALL app.run()'",
                "0 1 * * * root find /var/lib/mysql -print",
                "0 1 * * * root mysqldump --defaults-extra-file=/root/.backup.cnf app",
                "0 1 * * * root restic --password-file /root/restic backup /b",
                "wsrep_cluster_address\tgcomm://10.0.0.1:4567,10.0.0.2:4567",
        ):
            with self.subTest(line=line):
                self.assertEqual(redact.text(line), line)

    def test_a_statement_of_megabytes_on_one_line(self):
        row = "(1,'mysql password token pt-x curl -u'),"
        self.assertEqual(len(redact.text("INSERT INTO t VALUES " + row * 20000)),
                         len("INSERT INTO t VALUES " + row * 20000))


class Config(unittest.TestCase):
    def test_password_options_lose_their_value(self):
        for option in ("password", "pass", "report-password", "loose-report_password",
                       "wsrep_sst_auth", "ssl_passphrase", "file_key_management_filekey",
                       "hashicorp-key-management-token", "s3_secret_key", "# password", ";password"):
            for assign in ("=", " = "):
                with self.subTest(option=option):
                    self.assertEqual(
                        redact.config(f"[client]\n{option}{assign}{SECRET} '#x'\nport=3306\n"),
                        f"[client]\n{option}{assign}<removed>\nport=3306\n")

    def test_the_rest_does_not_change(self):
        text = ("[client]\npassword\nport = 3306\npassword=\n\n# set the password below\n"
                "[mariadbd]\nold_passwords=0\ndisconnect-on-expired-password=ON\n"
                "simple_password_check_digits=1\nssl-key=/etc/mysql/key.pem\n"
                "file_key_management_filekey=FILE:/etc/mysql/key\nskip-name-resolve\n")
        self.assertEqual(redact.config(text), text)


class Session:
    """Answers the statements the collectors under test run."""

    def __init__(self, answers):
        self.answers = answers

    def run_sql(self, sql):
        columns, rows = self.answers.get(sql, (["x"], []))
        labels = [types.SimpleNamespace(column_label=c) for c in columns]
        return types.SimpleNamespace(get_columns=lambda: labels, fetch_all=lambda: rows)


ACCOUNTS = ("SELECT IF(is_role='Y', QUOTE(user), CONCAT(QUOTE(user),'@',QUOTE(host))) "
            "FROM mysql.user ORDER BY user, host")


class Collected(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.out = self.root / "out"
        self.out.mkdir()

    def context(self, answers=None):
        return common.Context(Session(answers or {}), str(self.out), True, False)

    def test_grants(self):
        ctx = self.context({
            ACCOUNTS: (["account"], [("'app'@'%'",)]),
            "SHOW GRANTS FOR 'app'@'%'": (["g"], [(GRANTS[0][0],)]),
            "SHOW GRANTS": (["g"], [(GRANTS[1][0],)]),
            "SHOW GLOBAL VARIABLES": (["n", "v"], [("port", "3306"), ("report_password", SECRET)])})
        environment.collect_native_grants(ctx)
        environment.collect_mariadb_snapshots(ctx)
        self.assertEqual((self.out / "native-show-grants").read_text(),
                         f"##### SHOW GRANTS FOR 'app'@'%' #####\n{GRANTS[0][1]}\n\n")
        self.assertEqual((self.out / "mariadb_current_grants").read_text(), GRANTS[1][1] + "\n")
        self.assertEqual((self.out / "mariadb_variables").read_text(),
                         "port\t3306\nreport_password\t<removed>\n")

    def test_option_files_and_not_what_lies_beside_them(self):
        folder = self.root / "conf.d"
        folder.mkdir()
        (folder / "client.cnf").write_text(f"[client]\nuser=root\npassword={SECRET}\n")
        (folder / "keys.enc").write_text(f"1;{SECRET}\n")
        environment._copy_includes(self.context(), "/etc/my.cnf", f"!includedir {folder}\n")
        written = {p.name.rpartition("_")[2]: p.read_text() for p in self.out.iterdir()}
        self.assertEqual(written, {"client.cnf": "[client]\nuser=root\npassword=<removed>\n"})

    def test_a_statement_quoted_in_the_error_log(self):
        log = self.root / "error.log"
        log.write_text("2026-12-21 10:00:00 5 [ERROR] Slave SQL: Error 'x' on query. Query: "
                       f"'CREATE USER a IDENTIFIED BY '{SECRET}'', Internal error code: 1396\n"
                       "2026-12-21 10:00:01 6 [Warning] Access denied for user 'a'@'h' "
                       "(using password: YES)\n")
        environment.collect_error_log_summary(self.context(), str(log))
        for name in ("error_log_summary", "error_log_minutes"):
            written = (self.out / name).read_text()
            self.assertNotIn(SECRET, written)
            self.assertIn("Slave SQL: Error ? on query", written)
            self.assertIn("(using password: YES)", written)

    def test_copied_files_and_errors(self):
        source = self.root / "cmdline"
        source.write_bytes(b"quiet \xff token=" + SECRET.encode() + b"\n")
        ctx = self.context()
        ctx.capture_file("cmdline", str(source))
        ctx.record_error("connect", f"mysql://u:{SECRET}@db refused")
        self.assertEqual((self.out / "cmdline").read_bytes(), b"quiet \xff token=<removed>\n")
        self.assertNotIn(SECRET, (self.out / "collector-errors.log").read_text())

    def test_streams(self):
        ctx = self.context()
        stream = metrics._Stream(ctx, "processlist.out.gz", 60,
                                 lambda _: f"Info: SET PASSWORD = PASSWORD('{SECRET}')\n")
        stream.write_sample(ctx)
        stream.file.close()
        with gzip.open(self.out / "processlist.out.gz", "rt") as f:
            self.assertIn("Info: SET PASSWORD = PASSWORD('<removed>')\n", f.read())


class SameFindings(WithCollection):
    """The report says the same of a collection from before the change and of one after."""

    ROWS = [["app", "%", "mysql_native_password", "N", "N"], ["none", "%", "", "N", "N"],
            ["adm", "%", "mysql_native_password", "N", "N"], ["sock", "%", "unix_socket", "N", "N"]]
    LINES = {"app": GRANTS[0], "none": (ON, ON), "adm": GRANTS[1], "sock": GRANTS[7]}

    def findings(self, which, with_query):
        env = self.collection.env
        (env / "native-show-grants").write_text("".join(
            f"##### SHOW GRANTS FOR '{user}'@'%' #####\n{lines[which]}\n\n"
            for user, lines in self.LINES.items()))
        (env / "security_accounts").write_text(
            tsv(["User", "Host", "plugin", "password_expired", "is_role"], self.ROWS))
        (env / "security_admin_grants").write_text(tsv(
            ["User", "Host", "admin_privileges"], [["adm", "%", "SUPER,GRANT OPTION"]]))
        if with_query:
            (env / "security_empty_passwords").write_text(tsv(
                ["user", "host", "plugin"], [["none", "%", "mysql_native_password"]]))
        loaded = report.load_env(env)
        self.assertEqual(report.empty_password_accounts(loaded), [("none", "%")])
        return report.security_findings(loaded)

    def test_with_and_without_the_query_for_empty_passwords(self):
        for with_query in (False, True):
            before, after = self.findings(0, with_query), self.findings(1, with_query)
            self.assertEqual(before, after)
            self.assertTrue(any("ALL PRIVILEGES ON *.* WITH GRANT OPTION" in text
                                for _, text in after))


if __name__ == "__main__":
    unittest.main()
