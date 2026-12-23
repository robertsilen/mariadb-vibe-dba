#!/usr/bin/env python3
"""Run the collector and the report on a real MariaDB server, and check what comes out.

    python3 collector/tests/server/run.py 12.3
    python3 collector/tests/server/run.py 10.6 11.8 --keep out/

For each version: builds a container with the server and MariaDB Shell, copies the plugin
from this checkout into it, collects metrics under a small load and then the environment,
once as the account the README describes and once as one that may see very little, once
more with its connection killed and its queries stopped, and builds the reports with this
machine's Python. Needs Docker; takes about two minutes a version, plus the first build.

The unit tests answer the collector's queries themselves, so a query that a server refuses
still passes there. This is what catches those.
"""

import argparse
import gzip
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
COLLECTOR = HERE.parent.parent
REPORT = COLLECTOR / "scripts" / "mariadb-report.py"
PLUGIN = COLLECTOR / "shell-plugin" / "vibe_dba"
SECONDS = 75
HASH = re.compile(rb"\*[0-9A-F]{40}")
# Tools a container does not have or may not use. Their files say so, and nothing else may.
HOST_FILES = {"hostnamectl", "lspci", "dmidecode", "lvs_segments", "netstat", "pvdisplay",
              "numastat", "dmesg", "numa", "lvdisplay", "blkid", "vgdisplay", "lsblk",
              "tmpdir_lsof_deleted", "sysctl"}


class Failed(Exception):
    pass


def run(*args, check=True, quiet=True, timeout=600, **kw):
    done = subprocess.run([str(a) for a in args], text=True, timeout=timeout,
                          stdout=subprocess.PIPE if quiet else None,
                          stderr=subprocess.STDOUT if quiet else None, **kw)
    if check and done.returncode:
        raise Failed(f"{' '.join(str(a) for a in args[:6])} … exited {done.returncode}:\n"
                     + (done.stdout or "")[-3000:])
    return done


class Server:
    def __init__(self, version, build):
        self.version = version
        self.build = build
        self.image = f"vibe-dba-test:{version}"
        self.name = f"vibe-dba-test-{version}-{os.getpid()}"

    def __enter__(self):
        if self.build:
            run("docker", "build", "--build-arg", f"MARIADB_VERSION={self.version}",
                "-t", self.image, HERE, timeout=1800)
        run("docker", "run", "-d", "--name", self.name, "--hostname", "test-db",
            "-e", "MARIADB_ROOT_PASSWORD=ZZPLANT-root", self.image)
        self.wait()
        return self

    def __exit__(self, *_):
        run("docker", "rm", "-f", "-v", self.name, check=False)

    def sh(self, command, **kw):
        return run("docker", "exec", self.name, "bash", "-c", command, **kw)

    def wait(self):
        # The image starts the server twice: once to set it up, without a network.
        for _ in range(90):
            time.sleep(1)
            if self.sh("mariadb -h127.0.0.1 -uroot -pZZPLANT-root -e 'SELECT 1'",
                       check=False).returncode == 0:
                return
        raise Failed("the server did not start:\n"
                     + run("docker", "logs", "--tail", "30", self.name, check=False).stdout)

    def shell(self, user, command):
        # MariaDB 10.11 and older have no TLS until it is set up, as the README says.
        tls = "--ssl-mode=DISABLED" if self.version.startswith("10.") else ""
        return self.sh("mariadb-shell --no-defaults --socket=/run/mysqld/mysqld.sock "
                       f"--user={user} --password=ZZPLANT-{user} {tls} -- vibeDba {command}")


class Checks:
    def __init__(self):
        self.failed = 0

    def __call__(self, what, ok, detail=""):
        self.failed += not ok
        print(f"  {'ok  ' if ok else 'FAIL'} {what}" + (f"\n       {detail}" if detail and not ok else ""),
              flush=True)


def contents(folder):
    """(path, bytes) of every collected file, with the streams unpacked."""
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        data = path.read_bytes()
        yield path, gzip.decompress(data) if path.suffix == ".gz" else data


def collect(server, user, folder, metrics):
    """Collect as `user` and copy the result to `folder`."""
    there = f"/collect-{user}"
    if metrics:
        run("docker", "exec", "-d", server.name, "bash", "/load.sh", SECONDS - 5)
        server.shell(user, f"collect-metrics {there} --duration={SECONDS}s")
    out = server.shell(user, f"collect-environment {there}").stdout
    modes = server.sh(f"find {there} -mindepth 1 -printf '%m %y %P\\n'").stdout
    run("docker", "cp", f"{server.name}:{there}", folder)
    return out, modes


def build_report(folder):
    html = folder / "report.html"
    done = run(sys.executable, REPORT, folder, "--text", "-o", html, check=False)
    text = html.with_suffix(".txt")
    return done, text.read_text(encoding="utf-8") if text.exists() else ""


def check_collection(check, folder, may_fail):
    secrets, hashes, errors = [], [], []
    for path, data in contents(folder):
        name = path.relative_to(folder)
        if b"ZZPLANT" in data:
            secrets.append(str(name))
        if HASH.search(data):
            hashes.append(str(name))
        if path.name not in HOST_FILES and re.search(rb"(?m)^(-- )?ERROR\b", data):
            line = re.search(rb"(?m)^(-- )?ERROR\b.*", data).group(0).decode()[:150]
            errors.append(f"{name}: {line}")
    check("no planted password in the files", not secrets, ", ".join(secrets))
    check("no password hash in the files", not hashes, ", ".join(hashes))
    if may_fail:
        check("the refused queries say so", errors)
    else:
        check("every query worked", not errors, "\n       ".join(errors))


def full_account(server, check, folder):
    out, modes = collect(server, "collector", folder, metrics=True)
    check("no collector failed", "Some collectors failed" not in out, out[-500:])
    others = [line for line in modes.splitlines() if not re.match(r"700 d |600 f ", line)]
    check("only their owner can read the files", modes and not others, "; ".join(others[:5]))
    check_collection(check, folder, may_fail=False)

    done, text = build_report(folder)
    check("the report was built", done.returncode == 0 and text, (done.stdout or "")[-2000:])
    for what, pattern in (
        ("its version", rf"(?m)^Version \| {re.escape(server.version)}\."),
        ("the tables, versioned ones too", r"(?m)^Tables \| 10 tables"),
        ("the table without a primary key", r"(?m)^shop \| event_log \|"),
        ("the index another one covers", r"(?m)^shop \| customer \| city \| city_name"),
        ("the index on a part of a column", r"(?m)^shop \| customer \| email10 \| email \|"),
        ("the replica's connection", r"Connection_name: primary1"),
        ("the counter that is running out", r"Running out: shop\.ticket\.id"),
        ("the account with no password", r"CRITICAL \| Account nopass@% has no password"),
        ("the shared password", r"accounts share the same password hash: app@%,web@%"),
        ("the slow statement", r"(?m)^shop \| SELECT SLEEP\(\?\) \| \d"),
        ("the denied logins", r"Access denied for user web@\?"),
        ("the system-versioned table", r"System-versioned tables \| 1 \| shop\.stock"),
        ("the triggers", r"(?m)^Triggers \| 2 \| köp år\.rad_bi \(on rad\), shop\.orders_ai"),
        ("the role's grants", r"reporting"),
    ):
        check(f"the report has {what}", re.search(pattern, text), pattern)
    check("the index on the whole column is not called redundant",
          not re.search(r"(?m)^shop \| customer \| email \|", text))
    check("nothing is listed as not collected", "Not collected" not in text)
    check("no planted password in the report", "ZZPLANT" not in text)


def limited_account(server, check, folder):
    collect(server, "limited", folder, metrics=False)
    check_collection(check, folder, may_fail=True)
    done, text = build_report(folder)
    check("the report was built", done.returncode == 0 and text, (done.stdout or "")[-2000:])
    check("the report lists what was not collected", "### Not collected" in text)
    check("it does not call the accounts safe", "nopass" not in text
          and not re.search(r"(?i)no security findings|every account has a password", text))


def interrupted(server, check, folder):
    """The server ends the connection during the window, and later stops the queries."""
    there = "/collect-interrupted"
    server.sh("(sleep 6; mariadb -uroot -pZZPLANT-root -N -e \"SELECT CONCAT('KILL ', id, ';') FROM "
              "information_schema.processlist WHERE user = 'collector'\" | mariadb -uroot -pZZPLANT-root) "
              "> /dev/null 2>&1 &")
    server.shell("collector", f"collect-metrics {there} --duration=14s")
    left = server.sh("pgrep -l 'vmstat|mpstat|iostat'", check=False).stdout
    check("no tool is left running", not left, left)
    server.shell("collector", f"collect-environment {there} --queryTimeout=0.0001")
    run("docker", "cp", f"{server.name}:{there}", folder)

    status = next(folder.rglob("global_status.out.gz"))
    samples = gzip.decompress(status.read_bytes()).decode().split("#TS ")[1:]
    failed = [n for n, sample in enumerate(samples) if "\nERROR" in sample]
    check("a lost connection costs a sample or two", 1 <= len(failed) <= 3 and failed[-1] < len(samples) - 3,
          f"{len(samples)} samples, failed: {failed}")
    stopped = sum(b"1969" in data for path, data in contents(folder))
    check("the server stops queries at the limit", stopped, "no file has error 1969")
    done, text = build_report(folder)
    check("the report was built", done.returncode == 0 and text, (done.stdout or "")[-2000:])
    check("the report lists what was not collected", "### Not collected" in text)


def test(version, keep, build):
    print(f"MariaDB {version}", flush=True)
    check = Checks()
    folder = Path(tempfile.mkdtemp(prefix="vibe-dba-test-"))
    started = time.monotonic()
    try:
        with Server(version, build) as server:
            # Copied now and not into the image, so that --no-build tests what is in the checkout.
            for name in ("schema.sql", "load.sh"):
                run("docker", "cp", HERE / name, f"{server.name}:/{name}")
            # Fails on the first statement the server refuses.
            server.sh("mariadb -uroot -pZZPLANT-root < /schema.sql")
            server.sh("printf '[client]\\npassword=ZZPLANT-file\\n' > /etc/mysql/conf.d/client.cnf; "
                      "echo '1;ZZPLANT-key' > /etc/mysql/conf.d/keys.enc; "
                      "mkdir -p /root/.mariadb-shell/plugins")
            run("docker", "cp", PLUGIN, f"{server.name}:/root/.mariadb-shell/plugins/vibe_dba")
            print("  as the account in the README", flush=True)
            full_account(server, check, folder / "full")
            print("  as an account that may see one database", flush=True)
            limited_account(server, check, folder / "limited")
            print("  with its connection killed and its queries stopped", flush=True)
            interrupted(server, check, folder / "interrupted")
    except (Failed, subprocess.TimeoutExpired) as error:
        check("the test ran", False, str(error))
    if keep:
        kept = Path(keep) / version
        shutil.rmtree(kept, ignore_errors=True)
        shutil.copytree(folder, kept)
    shutil.rmtree(folder, ignore_errors=True)
    print(f"  {check.failed or 'nothing'} failed, {time.monotonic() - started:.0f} s\n", flush=True)
    return check.failed


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("versions", nargs="+", metavar="version",
                        help="a tag of the mariadb Docker image, such as 12.3")
    parser.add_argument("--keep", metavar="folder", help="copy the collections and reports here")
    parser.add_argument("--no-build", action="store_true",
                        help="use the images as the last run built them")
    args = parser.parse_args()
    return 1 if sum(test(version, args.keep, not args.no_build) for version in args.versions) else 0


if __name__ == "__main__":
    sys.exit(main())
