"""Takes passwords, password hashes and keys out of what the collector writes.

Pure Python with no shell imports, so it can be tested on its own. Everything the
collector writes goes through `text()`, so a new collector is covered too; option
files go through `config()` first. A secret becomes `<removed>` and what is around
it stays: the report still tells an account with a password from one without.

It knows where secrets are written, not what they look like. A password in a comment
or in a script's own syntax stays; collector/README.md lists what can remain. When in
doubt it takes out too much rather than too little.
"""

import re

REMOVED = "<removed>"

# A quoted string. Query results in batch format have their backslashes doubled, so a run
# of them always takes the next character along. A string cut off by a length limit ends
# with its line or its column.
_STRING = (r"""(?:'(?:[^'\\\n\t]|\\+.?|'')*(?:'|(?=[\n\t])|\Z)"""
           r"""|"(?:[^"\\\n\t]|\\+.?|"")*(?:"|(?=[\n\t])|\Z))""")
# An unquoted value on a command line or in a connection string.
_WORD = rf"""(?:{_STRING}|[^\s'"`;,|&()]|,(?!\w+=))+"""
# What the name of a password ends with: MASTER_PASSWORD, MYSQL_PWD, db_pass, api_key.
_NAME = (r"(?:password\d?|passwd|passphrase|pwd|(?<![a-z])pass|secret|token"
         r"|(?:api|access|secret)[-_]?key)")

# Account definitions as SHOW GRANTS prints them. The server does not escape quotes in the
# authentication string, so it ends where the rest of the definition can go on.
_GRANT = re.compile(r"^GRANT .* IDENTIFIED (?:BY|VIA) .*$", re.M)
_GRANT_SECRET = re.compile(
    r"( (?:BY PASSWORD|USING) )('.*?')"
    r"(?= OR \w+(?: USING '| OR | REQUIRE | WITH |$)| REQUIRE | WITH |$)")

_FLAGS = re.IGNORECASE | re.MULTILINE
# Each has two groups: what stays, and the secret. How far they look along a line has a
# limit: one statement in the process list can be many megabytes on a single line.
_SECRETS = [re.compile(pattern, _FLAGS) for pattern in (
    # Accounts, in statements: IDENTIFIED BY '...', IDENTIFIED VIA plugin USING PASSWORD('...')
    r"(\bIDENTIFIED\s+(?:BY(?:\s+PASSWORD)?|(?:VIA|WITH)\s+\S+\s+(?:USING|AS|BY))\s*"
    rf"(?:PASSWORD\s*\(\s*)?)({_STRING})",
    rf"(\bOR\s+\w+\s+(?:USING|AS)\s+(?:PASSWORD\s*\(\s*)?)({_STRING})",
    rf"(\bPASSWORD\s*\(\s*)({_STRING})",
    rf"(\bSET\s+PASSWORD\s+FOR\s+\S+\s*=\s*)({_STRING})",
    # MASTER_PASSWORD = '...', a Spider table's password "...", WHERE token = '...'
    rf"({_NAME}(?:_?hash)?(?:[`'\"]?\s*(?:[:<!]?=|<>|:)\s*|\s+))({_STRING})",
    # MYSQL_PWD=..., a connection string's PWD=...; not the ? of a statement's shape
    rf"({_NAME}=)(?!\?|\w+\()({_WORD})",
    # Command lines: --password ..., mariadb-dump -p..., mydumper -p ..., curl -u user:...
    rf"(--[\w-]{{0,40}}{_NAME}[ \t]+)(?!-)({_WORD})",
    r"(\b(?:mysql|mariadb|mariabackup|xtrabackup|innobackupex)[^\n]{0,400}?\s(?-i:-p))"
    rf"(?!(?:rint0|rintf?|erm|ath|rune)(?:\s|$))({_WORD})",
    rf"(\b(?:mytop|mydumper|myloader|sshpass|pt-[\w-]+)\b[^\n]{{0,400}}?\s(?-i:-p)[ \t]*)(?!-)({_WORD})",
    r"(\bpt-[\w-]+[^\n]{0,400}?[\s,]p=)([^\s,]+)",
    r"(\bcurl\b[^\n]{0,400}?\s(?:-u|--user)[\s=]*['\"]?[^\s:'\"]+:)([^\s'\"]+)",
    r"(\bAuthorization:\s*(?:Basic|Bearer)\s+)([^\s'\"]+)",
    # scheme://user:password@host
    r"((?<=://)[^\s:/@'\"`]*:)([^\s/'\"`]+)(?=@)",
    # Variables that hold a secret. The server hides some; report_password it does not.
    r"(^(?:report_password|ssl_passphrase|file_key_management_filekey|s3_access_key"
    r"|s3_secret_key|hashicorp_key_management_token|wsrep_sst_auth)\t)(?!FILE:)([^\t\n]+)",
    # The password a container's first start makes up
    r"(\b(?:GENERATED \w+ PASSWORD|temporary password is generated for \S+):\s*)(\S+)",
    # A mysql_native_password hash anywhere else
    r"()(\*[0-9A-F]{40}\b)",
)]


def _replace(match):
    kept, secret = match.groups()
    quote = secret[0] if secret[0] in "'\"" else ""
    # An empty string says there is no password; 'invalid' is what the server itself
    # stores for an account nobody can log in to with one.
    if quote and secret.strip(quote) in ("", "invalid"):
        return match.group(0)
    return kept + quote + REMOVED + quote


def text(value):
    """`value` with the secrets it is known where to look for taken out."""
    value = _GRANT.sub(lambda line: _GRANT_SECRET.sub(_replace, line.group(0)), value)
    for pattern in _SECRETS:
        value = pattern.sub(_replace, value)
    return value


# What a line has to contain for a pattern above to find anything in it, leaving out the
# server's own "(using password: YES)".
_HINT = re.compile(
    r"identified|pass(?!word: (?:yes|no)\))|pwd|secret|token|(?:api|access)[-_]?key|filekey"
    r"|sst_auth|://|\bor\s+\w+\s+(?:using|as)\b|\s-[pu]|[\s,]p=|--user|authorization"
    r"|\*[0-9a-f]{40}", re.I)


def lines(values):
    """`text()` for the lines of a log, quick enough for a large one."""
    return [text(line) if _HINT.search(line) else line for line in values]


# Options are matched as the server reads them: - and _ are the same, loose- is a prefix,
# and a client accepts password cut short (pass=).
_OPTION = re.compile(r"^([ \t]*[#;]*[ \t]*(?:loose[-_])?([\w.-]+)[ \t]*=[ \t]*)(\S.*)$", re.M)
_SECRET_OPTION = re.compile(
    r"pas(?:s(?:w(?:or?)?)?)?|(?:.*[_.])?(?:pass|password\d?|passwd|passphrase|pwd|secret|token"
    r"|(?:api|access|secret)_?key|filekey|sst_auth)", re.I)
_NOT_SECRET = ("disconnect_on_expired_password",)


def config(value):
    """An option file with the values of its password options taken out, in commented-out
    lines too."""
    def option(match):
        kept, name, secret = match.groups()
        name = name.replace("-", "_").lower()
        if (not _SECRET_OPTION.fullmatch(name) or name in _NOT_SECRET
                or secret.strip() in ("''", '""') or secret.startswith("FILE:")):
            return match.group(0)
        return kept + REMOVED
    return _OPTION.sub(option, value)
