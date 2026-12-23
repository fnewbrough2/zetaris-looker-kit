"""PostgreSQL-to-Zetaris/Spark SQL translator and read-only SQL guard."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any


class ReadOnlyViolationError(Exception):
    """Raised when a mutating SQL statement is rejected in read-only mode."""


@dataclass
class LocalResponse:
    """Result for PostgreSQL session/control commands handled locally by the proxy."""

    tag: str
    headers: list[str] = field(default_factory=list)
    types: list[str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)
    empty: bool = False


_BLOCKED_LEADING_KEYWORDS = frozenset(
    {
        "INSERT",
        "UPDATE",
        "DELETE",
        "DROP",
        "ALTER",
        "TRUNCATE",
        "CREATE",
        "GRANT",
        "REVOKE",
        "MERGE",
        "REPLACE",
        "COPY",
        "VACUUM",
        "ANALYZE",
        "CLUSTER",
        "LOCK",
        "CALL",
        "DO",
        "COMPILE",
    }
)

_PG_TYPE_MAP = {
    "text": "STRING",
    "varchar": "STRING",
    "character varying": "STRING",
    "char": "STRING",
    "character": "STRING",
    "bpchar": "STRING",
    "name": "STRING",
    "int": "INT",
    "int4": "INT",
    "integer": "INT",
    "int2": "SMALLINT",
    "smallint": "SMALLINT",
    "int8": "BIGINT",
    "bigint": "BIGINT",
    "float4": "FLOAT",
    "real": "FLOAT",
    "float8": "DOUBLE",
    "double precision": "DOUBLE",
    "double": "DOUBLE",
    "numeric": "DECIMAL(38, 10)",
    "decimal": "DECIMAL(38, 10)",
    "bool": "BOOLEAN",
    "boolean": "BOOLEAN",
    "date": "DATE",
    "timestamp": "TIMESTAMP",
    "timestamp without time zone": "TIMESTAMP",
    "timestamp with time zone": "TIMESTAMP",
    "timestamptz": "TIMESTAMP",
}


def strip_leading_comments(sql: str) -> str:
    """Remove leading whitespace, -- line comments, and /* ... */ block comments."""
    i = 0
    n = len(sql)
    while i < n:
        while i < n and sql[i].isspace():
            i += 1
        if i + 1 < n and sql[i : i + 2] == "--":
            nl = sql.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        if i + 1 < n and sql[i : i + 2] == "/*":
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        break
    return sql[i:]


def check_read_only(sql: str) -> None:
    """Reject any DDL or DML mutation statement."""
    cleaned = strip_leading_comments(sql).strip()
    if not cleaned:
        return
    m = re.match(r"^([A-Za-z_]+)", cleaned)
    if not m:
        return
    kw = m.group(1).upper()
    if kw in _BLOCKED_LEADING_KEYWORDS:
        raise ReadOnlyViolationError(
            f"Write or DDL statement '{kw}' is blocked: Zetaris pgwire proxy is read-only."
        )
    if kw == "WITH":
        code_only = _blank_literals_and_comments(cleaned)
        if re.search(
            r"\b(INSERT\s+INTO|UPDATE\s+\S+\s+SET|DELETE\s+FROM|DROP\s+TABLE)\b",
            code_only,
            re.IGNORECASE,
        ):
            raise ReadOnlyViolationError(
                "Mutating CTE statement is blocked: Zetaris pgwire proxy is read-only."
            )


def _blank_literals_and_comments(sql: str) -> str:
    return "".join(text if kind == "code" else " " for kind, text in _tokenize_sql(sql))


def _tokenize_sql(sql: str) -> list[tuple[str, str]]:
    """Split SQL into ('code' | 'string' | 'ident' | 'comment', text) tokens."""
    tokens: list[tuple[str, str]] = []
    buf: list[str] = []
    i = 0
    n = len(sql)

    def flush() -> None:
        if buf:
            tokens.append(("code", "".join(buf)))
            buf.clear()

    while i < n:
        ch = sql[i]
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            flush()
            nl = sql.find("\n", i + 2)
            end = n if nl == -1 else nl + 1
            tokens.append(("comment", sql[i:end]))
            i = end
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            flush()
            end = sql.find("*/", i + 2)
            end = n if end == -1 else end + 2
            tokens.append(("comment", sql[i:end]))
            i = end
            continue
        if ch == "'":
            flush()
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            tokens.append(("string", sql[i:j]))
            i = j
            continue
        if ch == '"':
            flush()
            j = i + 1
            while j < n:
                if sql[j] == '"':
                    if j + 1 < n and sql[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            tokens.append(("ident", sql[i:j]))
            i = j
            continue
        if ch == "$" and i + 1 < n and sql[i + 1] == "$":
            flush()
            end = sql.find("$$", i + 2)
            end = n if end == -1 else end + 2
            tokens.append(("string", sql[i:end]))
            i = end
            continue
        buf.append(ch)
        i += 1
    flush()
    return tokens


def handle_session_command(sql: str, session_state: dict[str, str]) -> LocalResponse | None:
    """Intercept PostgreSQL / JDBC startup & session commands locally."""
    cleaned = strip_leading_comments(sql).strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].strip()
    if not cleaned:
        return LocalResponse(tag="", empty=True)

    upper = re.sub(r"\s+", " ", cleaned).upper()

    if upper.startswith("SET "):
        m_tz = re.match(
            r"^SET\s+(?:SESSION\s+)?TIME\s*ZONE\s+(?:(?:TO|=)\s*)?['\" ]?([^'\";]+)['\" ]?$",
            cleaned,
            re.IGNORECASE,
        )
        if m_tz:
            session_state["TimeZone"] = m_tz.group(1).strip()
        return LocalResponse(tag="SET")
    if upper.startswith("RESET "):
        return LocalResponse(tag="RESET")
    if upper in ("BEGIN", "BEGIN TRANSACTION", "BEGIN WORK", "START TRANSACTION") or upper.startswith(
        ("BEGIN ", "START TRANSACTION ")
    ):
        return LocalResponse(tag="BEGIN")
    if upper in ("COMMIT", "COMMIT TRANSACTION", "COMMIT WORK", "END", "END TRANSACTION"):
        return LocalResponse(tag="COMMIT")
    if upper in ("ROLLBACK", "ROLLBACK TRANSACTION", "ROLLBACK WORK") or upper.startswith("ROLLBACK "):
        return LocalResponse(tag="ROLLBACK")
    if upper.startswith(("DISCARD ", "DEALLOCATE ", "UNLISTEN ", "LISTEN ")):
        return LocalResponse(tag=upper.split()[0])

    if upper == "SHOW TRANSACTION ISOLATION LEVEL":
        return LocalResponse(
            tag="SHOW",
            headers=["transaction_isolation"],
            types=["string"],
            rows=[["read committed"]],
        )
    if upper == "SHOW STANDARD_CONFORMING_STRINGS":
        return LocalResponse(
            tag="SHOW",
            headers=["standard_conforming_strings"],
            types=["string"],
            rows=[["on"]],
        )
    if upper == "SHOW SERVER_VERSION":
        return LocalResponse(
            tag="SHOW",
            headers=["server_version"],
            types=["string"],
            rows=[["15.0 (Zetaris pgwire proxy)"]],
        )
    if upper in ("SHOW SERVER_ENCODING", "SHOW CLIENT_ENCODING"):
        col = "server_encoding" if "SERVER" in upper else "client_encoding"
        return LocalResponse(tag="SHOW", headers=[col], types=["string"], rows=[["UTF8"]])
    if upper in ("SHOW TIMEZONE", "SHOW TIME ZONE"):
        return LocalResponse(
            tag="SHOW",
            headers=["TimeZone"],
            types=["string"],
            rows=[[session_state.get("TimeZone", "UTC")]],
        )
    if upper == "SHOW MAX_IDENTIFIER_LENGTH":
        return LocalResponse(
            tag="SHOW",
            headers=["max_identifier_length"],
            types=["string"],
            rows=[["63"]],
        )
    if upper == "SHOW SEARCH_PATH":
        return LocalResponse(
            tag="SHOW",
            headers=["search_path"],
            types=["string"],
            rows=[["public"]],
        )

    if re.match(r"^SELECT\s+VERSION\s*\(\s*\)(?:\s+AS\s+\w+)?$", cleaned, re.IGNORECASE):
        return LocalResponse(
            tag="SELECT 1",
            headers=["version"],
            types=["string"],
            rows=[["PostgreSQL 15.0 (Zetaris pgwire proxy)"]],
        )
    if re.match(r"^SELECT\s+CURRENT_DATABASE\s*\(\s*\)(?:\s+AS\s+\w+)?$", cleaned, re.IGNORECASE):
        return LocalResponse(
            tag="SELECT 1",
            headers=["current_database"],
            types=["string"],
            rows=[[session_state.get("database", "zetaris")]],
        )
    if re.match(r"^SELECT\s+CURRENT_SCHEMA\s*\(\s*\)(?:\s+AS\s+\w+)?$", cleaned, re.IGNORECASE):
        return LocalResponse(
            tag="SELECT 1",
            headers=["current_schema"],
            types=["string"],
            rows=[["public"]],
        )
    if re.match(r"^SELECT\s+CURRENT_SCHEMAS\s*\(\s*(?:TRUE|FALSE)?\s*\)(?:\s+AS\s+\w+)?$", cleaned, re.IGNORECASE):
        return LocalResponse(
            tag="SELECT 1",
            headers=["current_schemas"],
            types=["string"],
            rows=[["{public}"]],
        )
    if re.match(r"^SELECT\s+(?:CURRENT_USER|SESSION_USER)(?:\s+AS\s+\w+)?$", cleaned, re.IGNORECASE):
        return LocalResponse(
            tag="SELECT 1",
            headers=["current_user"],
            types=["string"],
            rows=[[session_state.get("user", "zetaris")]],
        )
    m_ping = re.match(r'^SELECT\s+1(?:\s+AS\s+["\x60]?([A-Za-z_][A-Za-z0-9_]*)["\x60]?)?$', cleaned, re.IGNORECASE)
    if m_ping:
        alias = m_ping.group(1) or "?column?"
        return LocalResponse(
            tag="SELECT 1",
            headers=[alias],
            types=["int"],
            rows=[[1]],
        )

    return None


def _map_pg_type(raw_type: str) -> str:
    cleaned = re.sub(r"\s+", " ", raw_type.strip())
    lower = cleaned.lower()
    if lower in _PG_TYPE_MAP:
        return _PG_TYPE_MAP[lower]
    m = re.match(r"^([a-z ]+?)\s*\(([^)]+)\)$", lower)
    if m:
        base, params = m.group(1).strip(), m.group(2).strip()
        if base in ("numeric", "decimal"):
            return f"DECIMAL({params})"
        if base in ("varchar", "character varying", "char", "character", "bpchar"):
            return "STRING"
    return cleaned.upper()


def _rewrite_casts(sql: str) -> str:
    """Rewrite PostgreSQL ::type casts into CAST(expr AS spark_type), preserving string literals."""
    placeholders: list[str] = []
    protected_parts: list[str] = []
    for kind, text in _tokenize_sql(sql):
        if kind in ("string", "comment"):
            idx = len(placeholders)
            placeholders.append(text)
            protected_parts.append(f"__ZPG_LIT_{idx}__")
        else:
            protected_parts.append(text)
    work = "".join(protected_parts)

    type_pat = re.compile(
        r"::\s*("
        r"timestamp\s+(?:with|without)\s+time\s+zone"
        r"|double\s+precision"
        r"|character\s+varying(?:\s*\([^)]+\))?"
        r"|(?:numeric|decimal|varchar|char|character)\s*\([^)]+\)"
        r"|[A-Za-z_][A-Za-z0-9_]*"
        r")",
        re.IGNORECASE,
    )

    while True:
        m = type_pat.search(work)
        if not m:
            break
        cast_pos = m.start()
        pg_type = m.group(1)
        spark_type = _map_pg_type(pg_type)

        end = cast_pos
        while end > 0 and work[end - 1].isspace():
            end -= 1
        if end == 0:
            break

        if work[end - 1] == ")":
            depth = 0
            start = end - 1
            while start >= 0:
                if work[start] == ")":
                    depth += 1
                elif work[start] == "(":
                    depth -= 1
                    if depth == 0:
                        break
                start -= 1
            fn_start = start
            while fn_start > 0 and (work[fn_start - 1].isalnum() or work[fn_start - 1] in "_\x60"):
                fn_start -= 1
            start = fn_start
        else:
            start = end
            while start > 0 and (work[start - 1].isalnum() or work[start - 1] in "_.\x60"):
                start -= 1

        expr = work[start:end]
        replacement = f"CAST({expr} AS {spark_type})"
        work = work[:start] + replacement + work[m.end() :]

    for idx, orig in enumerate(placeholders):
        work = work.replace(f"__ZPG_LIT_{idx}__", orig)
    return work


def _rewrite_extract_epoch(sql: str) -> str:
    """Rewrite EXTRACT(EPOCH FROM <expr>) -> UNIX_TIMESTAMP(<expr>)."""
    pat = re.compile(r"\bEXTRACT\s*\(\s*EPOCH\s+FROM\s+", re.IGNORECASE)
    out = sql
    while True:
        m = pat.search(out)
        if not m:
            break
        depth = 1
        i = m.end()
        n = len(out)
        in_str = False
        while i < n and depth > 0:
            ch = out[i]
            if ch == "'":
                in_str = not in_str
            elif not in_str:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        break
            i += 1
        if depth != 0:
            break
        inner = out[m.end() : i].strip()
        out = out[: m.start()] + f"UNIX_TIMESTAMP({inner})" + out[i + 1 :]
    return out


def _rewrite_at_time_zone(sql: str) -> str:
    """Rewrite <expr> AT TIME ZONE '<tz>' -> FROM_UTC_TIMESTAMP(<expr>, '<tz>')."""
    pat = re.compile(
        r"((?:\x60[^\x60]+\x60(?:\.\x60[^\x60]+\x60)*|[A-Za-z_][A-Za-z0-9_.]*(?:\([^()]*\))?))\s+AT\s+TIME\s+ZONE\s+('[^']+')",
        re.IGNORECASE,
    )
    return pat.sub(r"FROM_UTC_TIMESTAMP(\1, \2)", sql)


def _rewrite_ilike(sql: str) -> str:
    """Rewrite lhs [NOT] ILIKE rhs -> LOWER(lhs) [NOT] LIKE LOWER(rhs) outside literals."""
    placeholders: list[str] = []
    parts: list[str] = []
    for kind, text in _tokenize_sql(sql):
        if kind in ("string", "comment"):
            idx = len(placeholders)
            placeholders.append(text)
            parts.append(f"__ZPG_STR_{idx}__")
        else:
            parts.append(text)
    work = "".join(parts)

    pat = re.compile(
        r"((?:\x60[^\x60]+\x60(?:\.\x60[^\x60]+\x60)*|[A-Za-z_][A-Za-z0-9_.]*))\s+(NOT\s+)?ILIKE\s+(__ZPG_STR_\d+__|(?:\x60[^\x60]+\x60|[A-Za-z_][A-Za-z0-9_.]*))",
        re.IGNORECASE,
    )

    def _repl(m: re.Match[str]) -> str:
        lhs = m.group(1)
        neg = "NOT " if m.group(2) else ""
        rhs = m.group(3)
        return f"LOWER({lhs}) {neg}LIKE LOWER({rhs})"

    work = pat.sub(_repl, work)
    for idx, orig in enumerate(placeholders):
        work = work.replace(f"__ZPG_STR_{idx}__", orig)
    return work


def translate_pg_to_zetaris(sql: str) -> str:
    """Translate PostgreSQL-dialect SQL (as emitted by Looker) into Zetaris/Spark SQL."""
    bt = chr(96)
    tokens = _tokenize_sql(sql)
    converted: list[str] = []
    for idx, (kind, text) in enumerate(tokens):
        if kind == "ident":
            inner = text[1:-1].replace('""', '"').replace(bt, bt + bt)
            # Split double-quoted multi-part Zetaris namespaces (e.g.
            # "lightning.metastore.sales"."orders") into individually backticked
            # segments so Spark SQL resolves the catalog/namespace path.
            next_is_dot = (
                idx + 1 < len(tokens)
                and tokens[idx + 1][0] == "code"
                and tokens[idx + 1][1].lstrip().startswith(".")
            )
            if next_is_dot and "." in inner and all(
                re.match(r"^[A-Za-z0-9_]+$", seg) for seg in inner.split(".")
            ):
                converted.append(".".join(f"{bt}{seg}{bt}" for seg in inner.split(".")))
            else:
                converted.append(f"{bt}{inner}{bt}")
        elif kind == "code":
            c = re.sub(r"\bNOW\s*\(\s*\)", "CURRENT_TIMESTAMP()", text, flags=re.IGNORECASE)
            c = re.sub(
                r"\bFETCH\s+(?:FIRST|NEXT)\s+(\d+)\s+ROWS?\s+ONLY\b",
                r"LIMIT \1",
                c,
                flags=re.IGNORECASE,
            )
            converted.append(c)
        else:
            converted.append(text)

    out = "".join(converted).strip()
    if out.endswith(";"):
        out = out[:-1].strip()

    out = _rewrite_casts(out)
    out = _rewrite_extract_epoch(out)
    out = _rewrite_at_time_zone(out)
    out = _rewrite_ilike(out)
    return out
