"""Asyncio PostgreSQL v3 wire-protocol server fronting Zetaris 2.4.x REST API."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import ssl
import struct
from dataclasses import dataclass, field
from typing import Any

from .catalog import (
    PG_OID_BOOL,
    PG_OID_DATE,
    PG_OID_FLOAT8,
    PG_OID_INT4,
    PG_OID_INT8,
    PG_OID_TEXT,
    PG_OID_TIMESTAMP,
    CatalogEmulator,
    is_catalog_query,
    spark_type_to_pg,
)
from .sql_translator import (
    ReadOnlyViolationError,
    check_read_only,
    handle_session_command,
    translate_pg_to_zetaris,
)
from .zetaris_client import (
    QueryResult,
    ZetarisAuthError,
    ZetarisClient,
    ZetarisQueryError,
    ZetarisReadOnlyError,
)

LOGGER = logging.getLogger("zetaris_pgwire")

# Concrete faults at the wire boundary. CancelledError and system exits stay uncaught.
_HANDLED_CLIENT_ERRORS = (
    AttributeError,
    IndexError,
    KeyError,
    OSError,
    RuntimeError,
    TypeError,
    UnicodeError,
    ValueError,
    struct.error,
)

SSL_REQUEST_CODE = 80877103
CANCEL_REQUEST_CODE = 80877102
PROTOCOL_V3_CODE = 196608

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}")


def _frame(msg_type: bytes, payload: bytes) -> bytes:
    return msg_type + struct.pack("!I", len(payload) + 4) + payload


def _msg_auth_cleartext() -> bytes:
    return _frame(b"R", struct.pack("!I", 3))


def _msg_auth_ok() -> bytes:
    return _frame(b"R", struct.pack("!I", 0))


def _msg_param_status(name: str, value: str) -> bytes:
    return _frame(b"S", name.encode("utf-8") + b"\x00" + value.encode("utf-8") + b"\x00")


def _msg_backend_key(pid: int, secret: int) -> bytes:
    return _frame(b"K", struct.pack("!II", pid, secret))


def _msg_ready(status: bytes = b"I") -> bytes:
    return _frame(b"Z", status)


def _msg_command_complete(tag: str) -> bytes:
    return _frame(b"C", tag.encode("utf-8") + b"\x00")


def _msg_empty_query() -> bytes:
    return _frame(b"I", b"")


def _msg_parse_complete() -> bytes:
    return _frame(b"1", b"")


def _msg_bind_complete() -> bytes:
    return _frame(b"2", b"")


def _msg_close_complete() -> bytes:
    return _frame(b"3", b"")


def _msg_no_data() -> bytes:
    return _frame(b"n", b"")


def _msg_param_description(param_oids: list[int]) -> bytes:
    payload = struct.pack("!H", len(param_oids)) + b"".join(struct.pack("!I", oid) for oid in param_oids)
    return _frame(b"t", payload)


def _msg_error(severity: str, sqlstate: str, message: str) -> bytes:
    payload = (
        b"S" + severity.encode("utf-8") + b"\x00"
        + b"V" + severity.encode("utf-8") + b"\x00"
        + b"C" + sqlstate.encode("utf-8") + b"\x00"
        + b"M" + message.encode("utf-8") + b"\x00"
        + b"\x00"
    )
    return _frame(b"E", payload)


def _infer_pg_oid(declared_type: str, rows: list[list[Any]], col_idx: int) -> int:
    if declared_type:
        _, oid = spark_type_to_pg(declared_type)
        return oid
    for row in rows:
        if col_idx >= len(row):
            continue
        v = row[col_idx]
        if v is None:
            continue
        if isinstance(v, bool):
            return PG_OID_BOOL
        if isinstance(v, int):
            return PG_OID_INT8 if abs(v) > 2_147_483_647 else PG_OID_INT4
        if isinstance(v, float):
            return PG_OID_FLOAT8
        s = str(v)
        if _ISO_TS_RE.match(s):
            return PG_OID_TIMESTAMP
        if _ISO_DATE_RE.match(s):
            return PG_OID_DATE
        return PG_OID_TEXT
    return PG_OID_TEXT


def _msg_row_description(headers: list[str], oids: list[int]) -> bytes:
    parts = [struct.pack("!H", len(headers))]
    for idx, (name, oid) in enumerate(zip(headers, oids), start=1):
        parts.append(name.encode("utf-8") + b"\x00")
        parts.append(struct.pack("!IHihih", 0, idx, oid, -1, -1, 0))
    return _frame(b"T", b"".join(parts))


def _encode_cell(val: Any) -> bytes:
    if val is None:
        return struct.pack("!i", -1)
    if isinstance(val, bool):
        raw = b"t" if val else b"f"
    else:
        raw = str(val).encode("utf-8")
    return struct.pack("!i", len(raw)) + raw


def _msg_data_row(row: list[Any], ncols: int) -> bytes:
    parts = [struct.pack("!H", ncols)]
    for i in range(ncols):
        val = row[i] if i < len(row) else None
        parts.append(_encode_cell(val))
    return _frame(b"D", b"".join(parts))


def _bind_sql_params(sql: str, params: list[str | None]) -> str:
    """Substitute PostgreSQL $1, $2, ... placeholders with SQL-escaped literals."""
    if not params:
        return sql

    def _repl(m: re.Match[str]) -> str:
        idx = int(m.group(1)) - 1
        if idx < 0 or idx >= len(params):
            return m.group(0)
        val = params[idx]
        if val is None:
            return "NULL"
        escaped = val.replace("'", "''")
        return f"'{escaped}'"

    return re.sub(r"\$(\d+)", _repl, sql)


@dataclass
class PreparedStmt:
    name: str
    sql: str
    param_oids: list[int] = field(default_factory=list)


@dataclass
class BoundPortal:
    name: str
    sql: str
    result: QueryResult | None = None
    tag: str | None = None
    oids: list[int] = field(default_factory=list)
    executed: bool = False
    empty: bool = False


class PgWireServer:
    """PostgreSQL v3 wire-protocol server fronting a Zetaris 2.4.x instance."""

    def __init__(
        self,
        zetaris_url: str,
        host: str = "127.0.0.1",
        port: int = 5432,
        org_id: str | None = None,
        catalog_root: str = "lightning.metastore",
        ssl_cert: str | None = None,
        ssl_key: str | None = None,
        allow_insecure_tls: bool = False,
        default_limit: int = 50000,
    ) -> None:
        self.zetaris_url = zetaris_url.rstrip("/")
        self.host = host
        self.port = port
        self.org_id = org_id
        self.catalog_root = catalog_root
        self.allow_insecure_tls = allow_insecure_tls
        self.default_limit = default_limit
        self.catalog = CatalogEmulator(catalog_root=catalog_root)
        self._server: asyncio.AbstractServer | None = None

        self.ssl_context: ssl.SSLContext | None = None
        if ssl_cert and ssl_key:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile=ssl_cert, keyfile=ssl_key)
            self.ssl_context = ctx

    async def start(self) -> tuple[str, int]:
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        sock = self._server.sockets[0]
        addr, actual_port = sock.getsockname()[:2]
        LOGGER.info("Zetaris pgwire proxy listening on %s:%s -> %s", addr, actual_port, self.zetaris_url)
        return addr, actual_port

    async def serve_forever(self) -> None:
        if not self._server:
            await self.start()
        assert self._server is not None
        async with self._server:
            await self._server.serve_forever()

    async def close(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        try:
            startup = await self._read_startup(reader, writer)
            if startup is None:
                return

            username = startup.get("user", "")
            database = startup.get("database", "zetaris")

            writer.write(_msg_auth_cleartext())
            await writer.drain()

            msg_type, payload = await self._read_message(reader)
            if msg_type != b"p":
                writer.write(_msg_error("FATAL", "28P01", "Expected password authentication message."))
                await writer.drain()
                return
            password = payload.rstrip(b"\x00").decode("utf-8", "replace")

            client = ZetarisClient(
                base_url=self.zetaris_url,
                org_id=self.org_id,
                allow_insecure_tls=self.allow_insecure_tls,
                read_only=True,
                default_limit=self.default_limit,
            )
            try:
                await asyncio.to_thread(client.login, username, password)
            except ZetarisAuthError as exc:
                writer.write(_msg_error("FATAL", "28P01", str(exc)))
                await writer.drain()
                return

            writer.write(_msg_auth_ok())
            for k, v in (
                ("server_version", "15.0 (Zetaris pgwire proxy)"),
                ("server_encoding", "UTF8"),
                ("client_encoding", "UTF8"),
                ("DateStyle", "ISO, MDY"),
                ("TimeZone", "UTC"),
                ("standard_conforming_strings", "on"),
                ("integer_datetimes", "on"),
                ("is_superuser", "off"),
            ):
                writer.write(_msg_param_status(k, v))
            writer.write(_msg_backend_key(os.getpid() & 0x7FFFFFFF, 12345))
            writer.write(_msg_ready(b"I"))
            await writer.drain()

            session_state = {"user": username, "database": database, "TimeZone": "UTC"}
            statements: dict[str, PreparedStmt] = {}
            portals: dict[str, BoundPortal] = {}

            while True:
                try:
                    mtype, body = await self._read_message(reader)
                except asyncio.IncompleteReadError:
                    break

                if mtype == b"X":
                    break
                elif mtype == b"Q":
                    sql = body.rstrip(b"\x00").decode("utf-8", "replace")
                    await self._run_simple_query(writer, client, session_state, sql)
                    writer.write(_msg_ready(b"I"))
                    await writer.drain()
                elif mtype == b"P":
                    stmt = self._parse_message(body)
                    statements[stmt.name] = stmt
                    writer.write(_msg_parse_complete())
                elif mtype == b"B":
                    portal = self._bind_message(body, statements)
                    portals[portal.name] = portal
                    writer.write(_msg_bind_complete())
                elif mtype == b"D":
                    kind = body[:1]
                    name = body[1:].rstrip(b"\x00").decode("utf-8", "replace")
                    if kind == b"S":
                        stmt = statements.get(name)
                        if not stmt:
                            writer.write(_msg_error("ERROR", "26000", f"Prepared statement '{name}' not found."))
                        else:
                            writer.write(_msg_param_description(stmt.param_oids))
                            writer.write(_msg_no_data())
                    elif kind == b"P":
                        portal = portals.get(name)
                        if not portal:
                            writer.write(_msg_error("ERROR", "34000", f"Portal '{name}' not found."))
                        else:
                            err = await self._ensure_portal_executed(client, session_state, portal)
                            if err:
                                writer.write(err)
                            elif portal.result and portal.result.headers:
                                writer.write(_msg_row_description(portal.result.headers, portal.oids))
                            else:
                                writer.write(_msg_no_data())
                elif mtype == b"E":
                    null_idx = body.find(b"\x00")
                    pname = body[:null_idx].decode("utf-8", "replace")
                    max_rows = struct.unpack("!I", body[null_idx + 1 : null_idx + 5])[0]
                    portal = portals.get(pname)
                    if not portal:
                        writer.write(_msg_error("ERROR", "34000", f"Portal '{pname}' not found."))
                    else:
                        err = await self._ensure_portal_executed(client, session_state, portal)
                        if err:
                            writer.write(err)
                        elif portal.empty:
                            writer.write(_msg_empty_query())
                        elif portal.result and portal.result.headers:
                            rows = portal.result.rows[:max_rows] if max_rows > 0 else portal.result.rows
                            ncols = len(portal.result.headers)
                            for r in rows:
                                writer.write(_msg_data_row(r, ncols))
                            writer.write(_msg_command_complete(portal.tag or f"SELECT {len(rows)}"))
                        else:
                            writer.write(_msg_command_complete(portal.tag or "OK"))
                elif mtype == b"C":
                    kind = body[:1]
                    name = body[1:].rstrip(b"\x00").decode("utf-8", "replace")
                    if kind == b"S":
                        statements.pop(name, None)
                    elif kind == b"P":
                        portals.pop(name, None)
                    writer.write(_msg_close_complete())
                elif mtype == b"H":
                    await writer.drain()
                elif mtype == b"S":
                    writer.write(_msg_ready(b"I"))
                    await writer.drain()
                else:
                    writer.write(_msg_error("ERROR", "0A000", f"Unsupported message type: {mtype!r}"))
                    await writer.drain()
        except _HANDLED_CLIENT_ERRORS as exc:
            LOGGER.debug("Client %s disconnected with error: %s", peer, exc)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (OSError, RuntimeError) as exc:
                LOGGER.debug("Error while closing client %s: %s", peer, exc)

    async def _read_startup(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> dict[str, str] | None:
        while True:
            header = await reader.readexactly(8)
            length, code = struct.unpack("!II", header)
            if code == SSL_REQUEST_CODE:
                if self.ssl_context is not None:
                    writer.write(b"S")
                    await writer.drain()
                    loop = asyncio.get_running_loop()
                    transport = writer.transport
                    protocol = transport.get_protocol()
                    new_transport = await loop.start_tls(
                        transport, protocol, self.ssl_context, server_side=True
                    )
                    writer._transport = new_transport  # type: ignore[attr-defined]
                else:
                    writer.write(b"N")
                    await writer.drain()
                continue
            if code == CANCEL_REQUEST_CODE:
                if length > 8:
                    await reader.readexactly(length - 8)
                return None
            if code != PROTOCOL_V3_CODE:
                writer.write(_msg_error("FATAL", "0A000", f"Unsupported protocol version: {code}"))
                await writer.drain()
                return None
            body = await reader.readexactly(length - 8)
            parts = body.split(b"\x00")
            params: dict[str, str] = {}
            for i in range(0, len(parts) - 1, 2):
                if not parts[i]:
                    break
                params[parts[i].decode("utf-8", "replace")] = parts[i + 1].decode("utf-8", "replace")
            return params

    @staticmethod
    async def _read_message(reader: asyncio.StreamReader) -> tuple[bytes, bytes]:
        hdr = await reader.readexactly(5)
        mtype = hdr[:1]
        length = struct.unpack("!I", hdr[1:])[0]
        body = await reader.readexactly(length - 4) if length > 4 else b""
        return mtype, body

    @staticmethod
    def _parse_message(body: bytes) -> PreparedStmt:
        idx1 = body.find(b"\x00")
        name = body[:idx1].decode("utf-8", "replace")
        idx2 = body.find(b"\x00", idx1 + 1)
        sql = body[idx1 + 1 : idx2].decode("utf-8", "replace")
        pos = idx2 + 1
        nparams = struct.unpack("!H", body[pos : pos + 2])[0]
        pos += 2
        oids = [struct.unpack("!I", body[pos + 4 * i : pos + 4 * (i + 1)])[0] for i in range(nparams)]
        return PreparedStmt(name=name, sql=sql, param_oids=oids)

    @staticmethod
    def _bind_message(body: bytes, statements: dict[str, PreparedStmt]) -> BoundPortal:
        idx1 = body.find(b"\x00")
        portal_name = body[:idx1].decode("utf-8", "replace")
        idx2 = body.find(b"\x00", idx1 + 1)
        stmt_name = body[idx1 + 1 : idx2].decode("utf-8", "replace")
        pos = idx2 + 1

        nfmt = struct.unpack("!H", body[pos : pos + 2])[0]
        pos += 2 + 2 * nfmt

        nvals = struct.unpack("!H", body[pos : pos + 2])[0]
        pos += 2
        params: list[str | None] = []
        for _ in range(nvals):
            plen = struct.unpack("!i", body[pos : pos + 4])[0]
            pos += 4
            if plen == -1:
                params.append(None)
            else:
                params.append(body[pos : pos + plen].decode("utf-8", "replace"))
                pos += plen

        stmt = statements.get(stmt_name)
        sql = _bind_sql_params(stmt.sql, params) if stmt else ""
        return BoundPortal(name=portal_name, sql=sql)

    async def _execute_sql(
        self, client: ZetarisClient, session_state: dict[str, str], sql: str
    ) -> tuple[QueryResult | None, str, bool]:
        local = handle_session_command(sql, session_state)
        if local is not None:
            if local.empty:
                return None, "", True
            res = QueryResult(headers=local.headers, types=local.types, rows=local.rows)
            return res, local.tag, False

        check_read_only(sql)

        if is_catalog_query(sql):
            res = await asyncio.to_thread(
                self.catalog.execute_catalog_query, sql, client, session_state.get("database", "zetaris")
            )
            return res, f"SELECT {len(res.rows)}", False

        translated = translate_pg_to_zetaris(sql)
        res = await asyncio.to_thread(client.run_query, translated)
        return res, f"SELECT {len(res.rows)}", False

    async def _ensure_portal_executed(
        self, client: ZetarisClient, session_state: dict[str, str], portal: BoundPortal
    ) -> bytes | None:
        if portal.executed:
            return None
        try:
            res, tag, empty = await self._execute_sql(client, session_state, portal.sql)
            portal.result = res
            portal.tag = tag
            portal.empty = empty
            if res and res.headers:
                portal.oids = [
                    _infer_pg_oid(res.types[i] if i < len(res.types) else "", res.rows, i)
                    for i in range(len(res.headers))
                ]
            portal.executed = True
            return None
        except (ReadOnlyViolationError, ZetarisReadOnlyError) as exc:
            return _msg_error("ERROR", "25006", str(exc))
        except ZetarisAuthError as exc:
            return _msg_error("ERROR", "28P01", str(exc))
        except ZetarisQueryError as exc:
            return _msg_error("ERROR", "42601", str(exc))
        except _HANDLED_CLIENT_ERRORS as exc:
            return _msg_error("ERROR", "08006", f"Proxy error: {exc}")

    async def _run_simple_query(
        self,
        writer: asyncio.StreamWriter,
        client: ZetarisClient,
        session_state: dict[str, str],
        sql: str,
    ) -> None:
        try:
            res, tag, empty = await self._execute_sql(client, session_state, sql)
            if empty:
                writer.write(_msg_empty_query())
                return
            if res and res.headers:
                oids = [
                    _infer_pg_oid(res.types[i] if i < len(res.types) else "", res.rows, i)
                    for i in range(len(res.headers))
                ]
                writer.write(_msg_row_description(res.headers, oids))
                ncols = len(res.headers)
                for row in res.rows:
                    writer.write(_msg_data_row(row, ncols))
            writer.write(_msg_command_complete(tag))
        except (ReadOnlyViolationError, ZetarisReadOnlyError) as exc:
            writer.write(_msg_error("ERROR", "25006", str(exc)))
        except ZetarisAuthError as exc:
            writer.write(_msg_error("ERROR", "28P01", str(exc)))
        except ZetarisQueryError as exc:
            writer.write(_msg_error("ERROR", "42601", str(exc)))
        except _HANDLED_CLIENT_ERRORS as exc:
            writer.write(_msg_error("ERROR", "08006", f"Proxy error: {exc}"))
