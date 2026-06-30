#!/usr/bin/env python3

import argparse
import getpass
import os
import re
from pathlib import Path

import psycopg2
from psycopg2 import sql


ALLOWED_TYPES = {
    "numeric": "NUMERIC(10,2)",
    "numeric_pct": "NUMERIC(5,2)",
    "integer": "INTEGER",
    "bigint": "BIGINT",
    "text": "TEXT",
    "boolean": "BOOLEAN",
}


def validate_metric_name(metric_name: str) -> str:
    metric_name = metric_name.strip().lower()

    if not re.fullmatch(r"[a-z][a-z0-9_]*", metric_name):
        raise ValueError(
            "Invalid metric name. Use lowercase letters, numbers, and underscores only. "
            "It must start with a letter. Example: cpu_temp"
        )

    return metric_name


def column_already_exists_in_file(schema_text: str, metric_name: str) -> bool:
    pattern = rf"\b{re.escape(metric_name)}\b\s+"
    return re.search(pattern, schema_text, re.IGNORECASE) is not None


def update_schema_file(schema_path: str, metric_name: str, pg_type: str, description: str | None):
    schema_path = Path(schema_path)

    if not schema_path.exists():
        raise FileNotFoundError(f"Schema file not found: {schema_path}")

    schema_text = schema_path.read_text()

    if "CREATE TABLE metric_samples" not in schema_text:
        raise ValueError("Could not find CREATE TABLE metric_samples in the schema file.")

    if column_already_exists_in_file(schema_text, metric_name):
        print(f"[schema file] Column '{metric_name}' already appears in {schema_path}.")
        return

    comment_line = f"-- {description}" if description else f"-- Added metric column: {metric_name}"

    new_block = f"""

-- -----------------------------------------------------------------------
-- AUTO-ADDED METRIC: {metric_name}
-- -----------------------------------------------------------------------
{comment_line}
ALTER TABLE metric_samples
ADD COLUMN IF NOT EXISTS {metric_name} {pg_type};
"""

    backup_path = schema_path.with_suffix(schema_path.suffix + ".bak")
    backup_path.write_text(schema_text)

    schema_path.write_text(schema_text.rstrip() + new_block + "\n")

    print(f"[schema file] Added '{metric_name}' as {pg_type} to {schema_path}.")
    print(f"[schema file] Backup saved to {backup_path}.")


def connect_to_database(args):
    return psycopg2.connect(
        dbname=args.dbname,
        user=args.dbuser,
        password=args.dbpassword,
        host=args.dbhost,
        port=args.dbport,
    )


def update_live_database(conn, metric_name: str, pg_type: str):
    query = sql.SQL("""
        ALTER TABLE metric_samples
        ADD COLUMN IF NOT EXISTS {metric_column} {metric_type};
    """).format(
        metric_column=sql.Identifier(metric_name),
        metric_type=sql.SQL(pg_type),
    )

    with conn.cursor() as cur:
        cur.execute(query)

    conn.commit()

    print(f"[database] Added '{metric_name}' as {pg_type} to live metric_samples table.")


def main():
    parser = argparse.ArgumentParser(
        description="Add a new metric column to schema_updated.sql and PostgreSQL."
    )

    parser.add_argument(
        "--schema",
        default="schema_updated.sql",
        help="Path to schema SQL file. Default: schema_updated.sql",
    )

    parser.add_argument(
        "--metric",
        required=True,
        help="New metric column name, e.g. cpu_temp",
    )

    parser.add_argument(
        "--type",
        choices=ALLOWED_TYPES.keys(),
        default="numeric",
        help="Metric data type: numeric, numeric_pct, integer, bigint, text, boolean",
    )

    parser.add_argument(
        "--description",
        default=None,
        help="Optional description comment for the metric.",
    )

    parser.add_argument("--dbname", default=os.getenv("PGDATABASE", "monitoring_demo"))
    parser.add_argument("--dbuser", default=os.getenv("PGUSER", getpass.getuser()))
    parser.add_argument("--dbpassword", default=os.getenv("PGPASSWORD", ""))
    parser.add_argument("--dbhost", default=os.getenv("PGHOST", "localhost"))
    parser.add_argument("--dbport", default=os.getenv("PGPORT", "5432"))

    args = parser.parse_args()

    metric_name = validate_metric_name(args.metric)
    pg_type = ALLOWED_TYPES[args.type]

    update_schema_file(
        schema_path=args.schema,
        metric_name=metric_name,
        pg_type=pg_type,
        description=args.description,
    )

    conn = connect_to_database(args)
    try:
    	update_live_database(conn, metric_name, pg_type)
    finally:
    	conn.close()

    print("[done] Metric column setup complete.")


if __name__ == "__main__":
    main()