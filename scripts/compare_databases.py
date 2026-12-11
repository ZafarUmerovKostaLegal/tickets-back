"""Row-for-row comparison of two PostgreSQL databases.

Proves that a copy holds exactly the same data as the source: for every table the exact row count and an
order-independent hash of all rows, plus every sequence value and the number of large objects. One changed,
missing or extra row anywhere shows up as a difference.

Only reads: both databases are opened in read-only transactions.

Use it when moving a database (e.g. to another PostgreSQL server), with writes to the source stopped,
otherwise the source keeps changing under the comparison:

    pip install psycopg2-binary==2.9.10
    python scripts/compare_databases.py postgresql://user:pass@old-host:5432/db postgresql://user:pass@new-host:5432/db

Exit code 0 = identical, 1 = different, 2 = could not compare.
"""

from __future__ import annotations

import sys
from typing import Any

import psycopg2
from psycopg2 import sql

# Fixed output formats, so that the same row renders as the same text in both databases.
_SESSION_SETTINGS = (
    "SET LOCAL TIME ZONE 'UTC'",
    "SET LOCAL DateStyle TO 'ISO, YMD'",
    "SET LOCAL IntervalStyle TO 'postgres'",
    "SET LOCAL extra_float_digits TO 1",
    "SET LOCAL bytea_output TO 'hex'",
)

_TABLES = """
SELECT n.nspname, c.relname
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = 'r'
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg_toast%'
  AND n.nspname NOT LIKE 'pg_temp%'
ORDER BY n.nspname, c.relname
"""

_SEQUENCES = """
SELECT schemaname, sequencename, last_value
FROM pg_sequences
ORDER BY schemaname, sequencename
"""

_TABLE_FINGERPRINT = sql.SQL(
    "SELECT count(*), coalesce(sum(('x' || substr(md5(t::text), 1, 15))::bit(60)::bigint), 0)::text "
    "FROM {}.{} AS t"
)


def libpq_url(database_url: str) -> str:
    """postgresql+asyncpg://… (SQLAlchemy style, as in docker-compose.yml) -> postgresql://…"""
    url = database_url.strip()
    scheme, sep, rest = url.partition("://")
    if not sep:
        return url
    base = scheme.split("+", 1)[0]
    if base == "postgres":
        base = "postgresql"
    return f"{base}://{rest}"


def fingerprint(database_url: str) -> dict[str, Any]:
    conn = psycopg2.connect(libpq_url(database_url), connect_timeout=30)
    try:
        conn.set_session(isolation_level="REPEATABLE READ", readonly=True)
        cursor = conn.cursor()
        for statement in _SESSION_SETTINGS:
            cursor.execute(statement)
        cursor.execute(_TABLES)
        tables: dict[str, dict[str, Any]] = {}
        for schema, name in cursor.fetchall():
            cursor.execute(_TABLE_FINGERPRINT.format(sql.Identifier(schema), sql.Identifier(name)))
            count, digest = cursor.fetchone()
            tables[f"{schema}.{name}"] = {"rows": int(count), "hash": str(digest)}
        cursor.execute(_SEQUENCES)
        sequences = {f"{s}.{n}": (None if v is None else int(v)) for s, n, v in cursor.fetchall()}
        cursor.execute("SELECT count(*) FROM pg_largeobject_metadata")
        large_objects = int(cursor.fetchone()[0])
        conn.rollback()
    finally:
        conn.close()
    return {
        "tables": tables,
        "sequences": sequences,
        "large_objects": large_objects,
        "total_rows": sum(t["rows"] for t in tables.values()),
    }


def compare(expected: dict[str, Any], actual: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    exp_tables, act_tables = expected["tables"], actual["tables"]
    for name in sorted(set(exp_tables) | set(act_tables)):
        exp, act = exp_tables.get(name), act_tables.get(name)
        if exp is None:
            problems.append(f"table {name}: only in target ({act['rows']} rows)")
        elif act is None:
            problems.append(f"table {name}: missing in target (source has {exp['rows']} rows)")
        elif exp["rows"] != act["rows"]:
            problems.append(f"table {name}: target has {act['rows']} rows, source {exp['rows']}")
        elif exp["hash"] != act["hash"]:
            problems.append(f"table {name}: same row count ({exp['rows']}) but contents differ")
    exp_seq, act_seq = expected["sequences"], actual["sequences"]
    for name in sorted(set(exp_seq) | set(act_seq)):
        if exp_seq.get(name, "<missing>") != act_seq.get(name, "<missing>"):
            problems.append(f"sequence {name}: target {act_seq.get(name, '<missing>')}, source {exp_seq.get(name, '<missing>')}")
    if expected["large_objects"] != actual["large_objects"]:
        problems.append(f"large objects: target {actual['large_objects']}, source {expected['large_objects']}")
    return problems


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        source = fingerprint(argv[0])
        target = fingerprint(argv[1])
    except psycopg2.Error as ex:
        print(f"Could not compare: {ex}", file=sys.stderr)
        return 2
    problems = compare(source, target)
    print(f"source: {len(source['tables'])} tables, {source['total_rows']} rows")
    print(f"target: {len(target['tables'])} tables, {target['total_rows']} rows")
    if problems:
        for problem in problems:
            print(f"- {problem}")
        print(f"DIFFERENT: {len(problems)} difference(s)")
        return 1
    print("IDENTICAL: every table, row and sequence matches")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
