#!/usr/bin/env python3
"""Run one read-only statement and print its rows the way the gateway does.

One JSON object per row, encoded like lumid_gateway's ``/retrieve``
(``json.dumps(row, default=...)`` with ``isoformat()`` for dates and times).
Used on the Air against the temporary PostgreSQL: by the offline check to
stand in for the gateway, and after a run to produce the reference rows the
cluster's results are compared with. The connection comes from the libpq
conninfo in --dsn; the password is taken from PGPASSFILE, never an argument.

Usage: chain-sql-rows.py --dsn "host=127.0.0.1 port=... dbname=... user=..." < statement.sql
"""

import argparse
import json
import sys

import psycopg
from psycopg.rows import dict_row


def json_default(value):
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--statement-timeout-ms", type=int, default=15000)
    args = parser.parse_args()
    sql = sys.stdin.read()
    conninfo = psycopg.conninfo.make_conninfo(
        args.dsn,
        options=(
            "-c default_transaction_read_only=on -c timezone=UTC "
            f"-c statement_timeout={args.statement_timeout_ms}"
        ),
    )
    with psycopg.connect(conninfo, row_factory=dict_row) as connection:
        with connection.cursor() as cursor:
            cursor.execute(sql)
            for row in cursor:
                sys.stdout.write(json.dumps(row, default=json_default) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
