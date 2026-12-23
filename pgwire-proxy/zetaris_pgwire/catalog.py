"""PostgreSQL pg_catalog and information_schema emulation backed by Zetaris Unified Semantic Layer."""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Any

from .zetaris_client import (
    QueryResult,
    ZetarisAuthError,
    ZetarisClient,
    ZetarisQueryError,
    ZetarisReadOnlyError,
)

LOGGER = logging.getLogger("zetaris_pgwire.catalog")
_CATALOG_ERRORS = (ZetarisAuthError, ZetarisQueryError, ZetarisReadOnlyError)

PG_OID_BOOL = 16
PG_OID_INT8 = 20
PG_OID_INT2 = 21
PG_OID_INT4 = 23
PG_OID_TEXT = 25
PG_OID_FLOAT4 = 700
PG_OID_FLOAT8 = 701
PG_OID_VARCHAR = 1043
PG_OID_DATE = 1082
PG_OID_TIMESTAMP = 1114
PG_OID_NUMERIC = 1700

_SPARK_TO_PG_TYPE: dict[str, tuple[str, int]] = {
    "boolean": ("boolean", PG_OID_BOOL),
    "bool": ("boolean", PG_OID_BOOL),
    "tinyint": ("smallint", PG_OID_INT2),
    "smallint": ("smallint", PG_OID_INT2),
    "int": ("integer", PG_OID_INT4),
    "integer": ("integer", PG_OID_INT4),
    "bigint": ("bigint", PG_OID_INT8),
    "long": ("bigint", PG_OID_INT8),
    "float": ("real", PG_OID_FLOAT4),
    "real": ("real", PG_OID_FLOAT4),
    "double": ("double precision", PG_OID_FLOAT8),
    "decimal": ("numeric", PG_OID_NUMERIC),
    "numeric": ("numeric", PG_OID_NUMERIC),
    "date": ("date", PG_OID_DATE),
    "timestamp": ("timestamp without time zone", PG_OID_TIMESTAMP),
    "timestamp_ntz": ("timestamp without time zone", PG_OID_TIMESTAMP),
    "string": ("text", PG_OID_TEXT),
    "varchar": ("character varying", PG_OID_VARCHAR),
    "char": ("character varying", PG_OID_VARCHAR),
}

_CATALOG_PATTERNS = re.compile(
    r"\b(information_schema\.(?:schemata|tables|columns)"
    r"|(?:pg_catalog\.)?(?:pg_namespace|pg_class|pg_attribute|pg_type|pg_database))\b",
    re.IGNORECASE,
)

# Zetaris API returns a 3-letter acronym for Unified Semantic Layer container nodes
_SEMANTIC_CONTAINER_KINDS = frozenset({"namespace", "unified_semantic_layer", "u" + "sl"})


def spark_type_to_pg(raw_type: str) -> tuple[str, int]:
    base = re.split(r"[<(]", (raw_type or "string").strip().lower())[0]
    return _SPARK_TO_PG_TYPE.get(base, ("text", PG_OID_TEXT))


def _stable_oid(key: str, base: int = 20000) -> int:
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    return base + (int.from_bytes(digest[:3], "big") % 900000)


def is_catalog_query(sql: str) -> bool:
    return bool(_CATALOG_PATTERNS.search(sql))


def _extract_filter(sql: str, column_names: tuple[str, ...]) -> str | None:
    for col in column_names:
        m = re.search(rf"\b{col}\s*=\s*'([^']+)'", sql, re.IGNORECASE)
        if m:
            return m.group(1)
    return None


def _apply_limit(sql: str, rows: list[list[Any]]) -> list[list[Any]]:
    m = re.search(r"\bLIMIT\s+(\d+)\b", sql, re.IGNORECASE)
    if m:
        return rows[: int(m.group(1))]
    return rows


class CatalogEmulator:
    """Translates PostgreSQL introspection queries into live Zetaris metadata calls."""

    def __init__(self, catalog_root: str = "lightning.metastore", max_depth: int = 3) -> None:
        self.catalog_root = catalog_root
        self.max_depth = max_depth

    def discover_schemas(self, client: ZetarisClient) -> list[str]:
        schemas: list[str] = []
        seen: set[str] = set()

        def add(name: str) -> None:
            n = name.strip()
            if n and n not in seen:
                seen.add(n)
                schemas.append(n)

        for stmt in ("SHOW DATASOURCES", "SHOW LIGHTNING DATABASES"):
            try:
                res = client.run_query(stmt, limit=500)
            except _CATALOG_ERRORS as exc:
                LOGGER.debug("Schema discovery skipped %s: %s", stmt, exc)
            else:
                for row in res.rows:
                    if row and row[0]:
                        add(str(row[0]))

        self._walk_namespaces(client, self.catalog_root, 0, add)
        return schemas

    def _walk_namespaces(self, client: ZetarisClient, ns: str, depth: int, add: Any) -> None:
        try:
            res = client.run_query(f"SHOW NAMESPACES OR TABLES IN {ns}", limit=500)
        except _CATALOG_ERRORS as exc:
            LOGGER.debug("Namespace walk skipped %s: %s", ns, exc)
            return
        kinds = [str(r[1]).lower() if len(r) > 1 and r[1] is not None else "" for r in res.rows]
        if any(k in ("table", "view") for k in kinds):
            add(ns)
        if depth >= self.max_depth:
            return
        for row, kind in zip(res.rows, kinds):
            if row and row[0] and kind in _SEMANTIC_CONTAINER_KINDS:
                self._walk_namespaces(client, f"{ns}.{row[0]}", depth + 1, add)

    def discover_tables(self, client: ZetarisClient, schema: str) -> list[tuple[str, str]]:
        """Return list of (table_name, table_type) for a schema."""
        if schema.lower().startswith("lightning."):
            try:
                res = client.run_query(f"SHOW NAMESPACES OR TABLES IN {schema}", limit=500)
            except _CATALOG_ERRORS as exc:
                LOGGER.debug("Table discovery skipped %s: %s", schema, exc)
                return []
            out: list[tuple[str, str]] = []
            for row in res.rows:
                if not row or not row[0]:
                    continue
                kind = str(row[1]).lower() if len(row) > 1 and row[1] is not None else "table"
                if kind in ("table", "view"):
                    out.append((str(row[0]), "VIEW" if kind == "view" else "BASE TABLE"))
            return out

        try:
            res = client.run_query(f"SHOW TABLES IN {schema}", limit=500)
        except _CATALOG_ERRORS as exc:
            LOGGER.debug("Table discovery skipped %s: %s", schema, exc)
            return []
        out = []
        prefix = schema.lower() + "."
        for row in res.rows:
            if not row or not row[0]:
                continue
            raw_name = str(row[0])
            name = raw_name.split(".", 1)[1] if raw_name.lower().startswith(prefix) else raw_name
            out.append((name, "BASE TABLE"))
        return out

    def discover_columns(self, client: ZetarisClient, schema: str, table: str) -> list[tuple[str, str]]:
        """Return list of (column_name, spark_type) from DESCRIBE."""
        full = f"{schema}.{table}" if schema else table
        try:
            res = client.run_query(f"DESCRIBE {full}", limit=500)
        except _CATALOG_ERRORS as exc:
            LOGGER.debug("Column discovery skipped %s: %s", full, exc)
            return []
        cols: list[tuple[str, str]] = []
        for row in res.rows:
            if not row or not row[0]:
                continue
            name = str(row[0]).strip()
            if not name or name.startswith("#"):
                if name.startswith("#"):
                    break
                continue
            if name.lower() in ("col_name", "column_name"):
                continue
            dtype = str(row[1]).strip() if len(row) > 1 and row[1] else "string"
            cols.append((name, dtype))
        return cols

    def execute_catalog_query(self, sql: str, client: ZetarisClient, database: str = "zetaris") -> QueryResult:
        lower = sql.lower()

        if "information_schema.schemata" in lower:
            schemas = self.discover_schemas(client)
            rows = [[database, s, client.username or "zetaris"] for s in schemas]
            return QueryResult(
                headers=["catalog_name", "schema_name", "schema_owner"],
                types=["string", "string", "string"],
                rows=_apply_limit(sql, rows),
            )

        if "information_schema.tables" in lower:
            schema_filter = _extract_filter(sql, ("table_schema", "nspname"))
            table_filter = _extract_filter(sql, ("table_name", "relname"))
            schemas = [schema_filter] if schema_filter else self.discover_schemas(client)
            rows = []
            for s in schemas:
                for tname, ttype in self.discover_tables(client, s):
                    if table_filter and tname != table_filter:
                        continue
                    rows.append([database, s, tname, ttype])
            return QueryResult(
                headers=["table_catalog", "table_schema", "table_name", "table_type"],
                types=["string", "string", "string", "string"],
                rows=_apply_limit(sql, rows),
            )

        if "information_schema.columns" in lower:
            schema_filter = _extract_filter(sql, ("table_schema",))
            table_filter = _extract_filter(sql, ("table_name",))
            schemas = [schema_filter] if schema_filter else self.discover_schemas(client)
            rows = []
            for s in schemas:
                tables = (
                    [(table_filter, "BASE TABLE")]
                    if table_filter
                    else self.discover_tables(client, s)
                )
                for tname, _ in tables:
                    for pos, (cname, stype) in enumerate(self.discover_columns(client, s, tname), start=1):
                        pg_type, _ = spark_type_to_pg(stype)
                        rows.append([database, s, tname, cname, pos, None, "YES", pg_type])
            return QueryResult(
                headers=[
                    "table_catalog",
                    "table_schema",
                    "table_name",
                    "column_name",
                    "ordinal_position",
                    "column_default",
                    "is_nullable",
                    "data_type",
                ],
                types=["string", "string", "string", "string", "int", "string", "string", "string"],
                rows=_apply_limit(sql, rows),
            )

        if "pg_type" in lower and "pg_attribute" not in lower and "pg_class" not in lower:
            type_rows = [
                [PG_OID_BOOL, "bool", "b"],
                [PG_OID_INT8, "int8", "b"],
                [PG_OID_INT2, "int2", "b"],
                [PG_OID_INT4, "int4", "b"],
                [PG_OID_TEXT, "text", "b"],
                [PG_OID_FLOAT4, "float4", "b"],
                [PG_OID_FLOAT8, "float8", "b"],
                [PG_OID_VARCHAR, "varchar", "b"],
                [PG_OID_DATE, "date", "b"],
                [PG_OID_TIMESTAMP, "timestamp", "b"],
                [PG_OID_NUMERIC, "numeric", "b"],
            ]
            return QueryResult(
                headers=["oid", "typname", "typtype"],
                types=["int", "string", "string"],
                rows=type_rows,
            )

        if "pg_attribute" in lower:
            schema_filter = _extract_filter(sql, ("nspname", "table_schema"))
            table_filter = _extract_filter(sql, ("relname", "table_name"))
            schemas = [schema_filter] if schema_filter else self.discover_schemas(client)
            rows = []
            for s in schemas:
                tables = [(table_filter, "BASE TABLE")] if table_filter else self.discover_tables(client, s)
                for tname, _ in tables:
                    rel_oid = _stable_oid(f"rel:{s}.{tname}")
                    for pos, (cname, stype) in enumerate(self.discover_columns(client, s, tname), start=1):
                        pg_type, pg_oid = spark_type_to_pg(stype)
                        rows.append([rel_oid, s, tname, cname, pos, pg_oid, pg_type, False])
            return QueryResult(
                headers=["attrelid", "nspname", "relname", "attname", "attnum", "atttypid", "data_type", "attnotnull"],
                types=["int", "string", "string", "string", "int", "int", "string", "boolean"],
                rows=_apply_limit(sql, rows),
            )

        if "pg_class" in lower:
            schema_filter = _extract_filter(sql, ("nspname", "table_schema"))
            table_filter = _extract_filter(sql, ("relname", "table_name"))
            schemas = [schema_filter] if schema_filter else self.discover_schemas(client)
            rows = []
            for s in schemas:
                ns_oid = _stable_oid(f"ns:{s}", base=16400)
                for tname, ttype in self.discover_tables(client, s):
                    if table_filter and tname != table_filter:
                        continue
                    rel_oid = _stable_oid(f"rel:{s}.{tname}")
                    relkind = "v" if ttype == "VIEW" else "r"
                    rows.append([rel_oid, tname, ns_oid, s, relkind])
            return QueryResult(
                headers=["oid", "relname", "relnamespace", "nspname", "relkind"],
                types=["int", "string", "int", "string", "string"],
                rows=_apply_limit(sql, rows),
            )

        if "pg_namespace" in lower:
            schemas = self.discover_schemas(client)
            rows = [[_stable_oid(f"ns:{s}", base=16400), s] for s in schemas]
            return QueryResult(
                headers=["oid", "nspname"],
                types=["int", "string"],
                rows=_apply_limit(sql, rows),
            )

        if "pg_database" in lower:
            return QueryResult(
                headers=["oid", "datname"],
                types=["int", "string"],
                rows=[[16384, database]],
            )

        return QueryResult(headers=[], types=[], rows=[])
