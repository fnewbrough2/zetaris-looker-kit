"""Unit tests for PostgreSQL-to-Zetaris/Spark SQL translation and read-only guard."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pgwire-proxy"))

from zetaris_pgwire.sql_translator import (
    ReadOnlyViolationError,
    check_read_only,
    handle_session_command,
    translate_pg_to_zetaris,
)


def test_double_quoted_identifiers_preserve_string_literals() -> None:
    sql = '''SELECT "region", 'literal "not_an_ident" ::int' AS note FROM "sales"."quarterly_metrics";'''
    out = translate_pg_to_zetaris(sql)
    assert "`region`" in out
    assert "`sales`.`quarterly_metrics`" in out
    sql = '''SELECT "region", 'literal "not_an_ident" ::int' AS note FROM "sales"."quarterly_metrics";'''
    assert not out.endswith(";")


def test_pg_casts_rewritten_cleanly() -> None:
    sql = (
        'SELECT "region", SUM("revenue"::numeric) AS rev, '
        '("order_ts"::timestamp without time zone)::date AS dt, '
        '("qty"::int8) AS q, "ratio"::double precision AS r '
        'FROM "sales"."quarterly_metrics" GROUP BY 1, 3, 4, 5'
    )
    out = translate_pg_to_zetaris(sql)
    assert "CAST(`revenue` AS DECIMAL(38, 10))" in out
    assert "CAST((CAST(`order_ts` AS TIMESTAMP)) AS DATE)" in out
    assert "CAST(`qty` AS BIGINT)" in out
    assert "CAST(`ratio` AS DOUBLE)" in out


def test_parameterized_numeric_and_varchar_casts() -> None:
    sql = 'SELECT "amount"::numeric(18, 2), "code"::character varying(64) FROM "sales"."orders"'
    out = translate_pg_to_zetaris(sql)
    assert "CAST(`amount` AS DECIMAL(18, 2))" in out
    assert "CAST(`code` AS STRING)" in out


def test_extract_epoch_now_at_timezone_ilike_fetch_first() -> None:
    sql = (
        '''SELECT EXTRACT(EPOCH FROM ("created_at" AT TIME ZONE 'UTC')) AS ts_epoch, '''
        '''NOW() AS current_ts, DATE_TRUNC('month', "created_at") AS m '''
        'FROM "sales"."events" '
        '''WHERE "region" ILIKE '%north%' AND "status" NOT ILIKE '%test%' '''
        "FETCH FIRST 25 ROWS ONLY"
    )
    out = translate_pg_to_zetaris(sql)
    assert "UNIX_TIMESTAMP(" in out
    assert "FROM_UTC_TIMESTAMP(`created_at`, 'UTC')" in out
    assert "CURRENT_TIMESTAMP()" in out
    assert "DATE_TRUNC('month', `created_at`)" in out
    assert "LOWER(`region`) LIKE LOWER('%north%')" in out
    assert "LOWER(`status`) NOT LIKE LOWER('%test%')" in out
    assert "LIMIT 25" in out


@pytest.mark.parametrize(
    "bad_sql",
    [
        "DROP TABLE sales.quarterly_metrics",
        "  -- comment\nDELETE FROM sales.quarterly_metrics WHERE id = 1",
        "/* block */ UPDATE sales.quarterly_metrics SET revenue = 0",
        "INSERT INTO sales.quarterly_metrics VALUES (1, 2)",
        "ALTER TABLE sales.quarterly_metrics ADD COLUMN x INT",
        "TRUNCATE TABLE sales.quarterly_metrics",
        "CREATE TABLE foo (id INT)",
        "GRANT SELECT ON foo TO bar",
        "WITH d AS (SELECT 1) DELETE FROM sales.quarterly_metrics",
    ],
)
def test_read_only_guard_blocks_mutations(bad_sql: str) -> None:
    with pytest.raises(ReadOnlyViolationError):
        check_read_only(bad_sql)


def test_read_only_guard_allows_select_and_describe() -> None:
    check_read_only("SELECT 'DROP TABLE' AS literal_text FROM sales.quarterly_metrics")
    check_read_only("WITH cte AS (SELECT 1 AS a) SELECT * FROM cte")
    check_read_only("DESCRIBE lightning.metastore.sales.quarterly_metrics")
    check_read_only("SHOW DATASOURCES")


def test_session_commands_handled_locally() -> None:
    state = {"user": "analyst@example.com", "database": "zetaris", "TimeZone": "UTC"}
    r_set = handle_session_command("SET extra_float_digits = 3", state)
    assert r_set is not None and r_set.tag == "SET"

    r_tz = handle_session_command("SET TimeZone = 'America/New_York'", state)
    assert r_tz is not None and state["TimeZone"] == "America/New_York"

    r_ver = handle_session_command("SELECT VERSION()", state)
    assert r_ver is not None and "PostgreSQL 15.0" in r_ver.rows[0][0]

    r_ping = handle_session_command("SELECT 1", state)
    assert r_ping is not None and r_ping.rows == [[1]]

    r_iso = handle_session_command("SHOW TRANSACTION ISOLATION LEVEL", state)
    assert r_iso is not None and r_iso.rows == [["read committed"]]

    assert handle_session_command("SELECT * FROM sales.quarterly_metrics", state) is None

def test_dotted_zetaris_namespace_split_into_backticked_segments() -> None:
    sql = 'SELECT "customer_id" FROM "lightning.metastore.training.customer_service"."customer" LIMIT 5'
    out = translate_pg_to_zetaris(sql)
    assert "`lightning`.`metastore`.`training`.`customer_service`.`customer`" in out
    # Standalone column alias containing a dot must stay a single identifier
    alias_out = translate_pg_to_zetaris('SELECT 1 AS "col.with.dot"')
    assert "`col.with.dot`" in alias_out
