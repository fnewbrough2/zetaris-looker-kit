"""End-to-end TCP tests for zetaris_pgwire against a local mock Zetaris 2.4.x HTTP server."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pgwire-proxy"))

from zetaris_pgwire.catalog import PG_OID_FLOAT8, PG_OID_INT4, PG_OID_TEXT
from zetaris_pgwire.server import PgWireServer

VALID_USER = "analyst@example.com"
VALID_PASS = "demo-pass-123"
MOCK_JWT = "mock-jwt-token-zetaris-24x"
MOCK_ORG_ID = "42"


class MockZetarisState:
    def __init__(self) -> None:
        self.received_queries: list[str] = []
        self.auth_headers_seen: list[tuple[str | None, str | None]] = []


def start_mock_zetaris() -> tuple[ThreadingHTTPServer, MockZetarisState, str]:
    state = MockZetarisState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")

            if self.path == "/api/auth/login":
                if body.get("username") == VALID_USER and body.get("password") == VALID_PASS:
                    self._send_json(
                        200,
                        {
                            "idToken": MOCK_JWT,
                            "user": {"email": VALID_USER, "orgId": int(MOCK_ORG_ID)},
                        },
                    )
                else:
                    self._send_json(401, {"message": "Invalid username or password"})
                return

            if self.path == "/api/proxy/sql-editor/sqls/run-query":
                auth = self.headers.get("Authorization")
                org = self.headers.get("X-Org-ID")
                state.auth_headers_seen.append((auth, org))
                if auth != f"Bearer {MOCK_JWT}" or org != MOCK_ORG_ID:
                    self._send_json(401, {"message": "Unauthorized"})
                    return

                sql = str(body.get("sql", "")).strip()
                state.received_queries.append(sql)
                upper = sql.upper()

                if upper == "SHOW DATASOURCES":
                    self._send_json(200, {"headers": ["datasource"], "data": [["sales"]]})
                    return
                if upper == "SHOW LIGHTNING DATABASES":
                    self._send_json(200, {"headers": ["database"], "data": []})
                    return
                if upper == "SHOW NAMESPACES OR TABLES IN LIGHTNING.METASTORE":
                    self._send_json(
                        200,
                        {"headers": ["name", "type"], "data": [["analytics", "namespace"]]},
                    )
                    return
                if upper == "SHOW NAMESPACES OR TABLES IN LIGHTNING.METASTORE.ANALYTICS":
                    self._send_json(
                        200,
                        {"headers": ["name", "type"], "data": [["executive_kpis", "view"]]},
                    )
                    return
                if upper == "SHOW TABLES IN SALES":
                    self._send_json(
                        200,
                        {"headers": ["tableName"], "data": [["sales.quarterly_metrics"]]},
                    )
                    return
                if upper.startswith("DESCRIBE "):
                    self._send_json(
                        200,
                        {
                            "headers": ["col_name", "data_type", "comment"],
                            "data": [
                                ["region", "string", None],
                                ["revenue", "double", None],
                                ["order_count", "int", None],
                                ["# Partition Information", "", ""],
                            ],
                        },
                    )
                    return

                # Analytical query
                self._send_json(
                    200,
                    {
                        "headers": ["region", "total_revenue", "order_count"],
                        "types": ["string", "double", "int"],
                        "data": [
                            ["North America", 125000.5, 42],
                            ["APAC", 98400.25, 31],
                        ],
                    },
                )
                return

            self._send_json(404, {"message": "Not found"})

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, state, f"http://127.0.0.1:{port}"


class PgWireTestClient:
    """Minimal strict PostgreSQL v3 wire-protocol test client (Simple + Extended Query)."""

    def __init__(self, host: str, port: int) -> None:
        self.sock = socket.create_connection((host, port), timeout=5)

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.sock.sendall(b"X" + struct.pack("!I", 4))
        self.sock.close()

    def _recv_exact(self, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise EOFError("Connection closed")
            buf.extend(chunk)
        return bytes(buf)

    def read_msg(self) -> tuple[bytes, bytes]:
        hdr = self._recv_exact(5)
        mtype = hdr[:1]
        length = struct.unpack("!I", hdr[1:])[0]
        body = self._recv_exact(length - 4) if length > 4 else b""
        return mtype, body

    def negotiate_ssl_and_login(self, user: str, password: str, database: str = "zetaris") -> dict[str, Any]:
        # Send SSLRequest
        self.sock.sendall(struct.pack("!II", 8, 80877103))
        ssl_resp = self._recv_exact(1)
        assert ssl_resp == b"N"

        # Send StartupMessage v3.0
        kv = f"user\x00{user}\x00database\x00{database}\x00\x00".encode()
        self.sock.sendall(struct.pack("!II", 8 + len(kv), 196608) + kv)

        # Expect AuthenticationCleartextPassword (R, 3)
        mtype, body = self.read_msg()
        assert mtype == b"R" and struct.unpack("!I", body)[0] == 3

        # Send PasswordMessage
        pw_payload = password.encode("utf-8") + b"\x00"
        self.sock.sendall(b"p" + struct.pack("!I", 4 + len(pw_payload)) + pw_payload)

        params: dict[str, str] = {}
        while True:
            mtype, body = self.read_msg()
            if mtype == b"E":
                return {"ok": False, "error": self._parse_error(body)}
            if mtype == b"S":
                parts = body.split(b"\x00")
                params[parts[0].decode()] = parts[1].decode()
            elif mtype == b"Z":
                return {"ok": True, "params": params}

    def simple_query(self, sql: str) -> dict[str, Any]:
        payload = sql.encode("utf-8") + b"\x00"
        self.sock.sendall(b"Q" + struct.pack("!I", 4 + len(payload)) + payload)
        return self._collect_until_ready()

    def extended_query(self, sql: str, params: list[str] | None = None) -> dict[str, Any]:
        params = params or []
        # Parse (unnamed statement)
        p_body = b"\x00" + sql.encode("utf-8") + b"\x00" + struct.pack("!H", 0)
        self.sock.sendall(b"P" + struct.pack("!I", 4 + len(p_body)) + p_body)

        # Bind (unnamed portal -> unnamed statement)
        b_parts = [b"\x00\x00", struct.pack("!H", 0), struct.pack("!H", len(params))]
        for p in params:
            pb = p.encode("utf-8")
            b_parts.append(struct.pack("!i", len(pb)) + pb)
        b_parts.append(struct.pack("!H", 0))
        b_body = b"".join(b_parts)
        self.sock.sendall(b"B" + struct.pack("!I", 4 + len(b_body)) + b_body)

        # Describe Portal
        d_body = b"P\x00"
        self.sock.sendall(b"D" + struct.pack("!I", 4 + len(d_body)) + d_body)

        # Execute Portal (max_rows=0 -> unlimited)
        e_body = b"\x00" + struct.pack("!I", 0)
        self.sock.sendall(b"E" + struct.pack("!I", 4 + len(e_body)) + e_body)

        # Sync
        self.sock.sendall(b"S" + struct.pack("!I", 4))
        return self._collect_until_ready()

    def _collect_until_ready(self) -> dict[str, Any]:
        columns: list[tuple[str, int]] = []
        rows: list[list[str | None]] = []
        tag: str | None = None
        error: dict[str, str] | None = None
        while True:
            mtype, body = self.read_msg()
            if mtype == b"T":
                columns = self._parse_row_desc(body)
            elif mtype == b"D":
                rows.append(self._parse_data_row(body))
            elif mtype == b"C":
                tag = body.rstrip(b"\x00").decode("utf-8")
            elif mtype == b"E":
                error = self._parse_error(body)
            elif mtype == b"Z":
                return {"columns": columns, "rows": rows, "tag": tag, "error": error}

    @staticmethod
    def _parse_error(body: bytes) -> dict[str, str]:
        out: dict[str, str] = {}
        i = 0
        while i < len(body) and body[i] != 0:
            code = chr(body[i])
            end = body.index(0, i + 1)
            out[code] = body[i + 1 : end].decode("utf-8", "replace")
            i = end + 1
        return out

    @staticmethod
    def _parse_row_desc(body: bytes) -> list[tuple[str, int]]:
        ncols = struct.unpack("!H", body[:2])[0]
        pos = 2
        cols: list[tuple[str, int]] = []
        for _ in range(ncols):
            end = body.index(0, pos)
            name = body[pos:end].decode("utf-8")
            pos = end + 1
            _, _, type_oid, _, _, _ = struct.unpack("!IHihih", body[pos : pos + 18])
            pos += 18
            cols.append((name, type_oid))
        return cols

    @staticmethod
    def _parse_data_row(body: bytes) -> list[str | None]:
        ncols = struct.unpack("!H", body[:2])[0]
        pos = 2
        row: list[str | None] = []
        for _ in range(ncols):
            flen = struct.unpack("!i", body[pos : pos + 4])[0]
            pos += 4
            if flen == -1:
                row.append(None)
            else:
                row.append(body[pos : pos + flen].decode("utf-8"))
                pos += flen
        return row


@pytest.fixture(scope="module")
def running_proxy():
    httpd, state, mock_url = start_mock_zetaris()
    loop = asyncio.new_event_loop()
    server = PgWireServer(zetaris_url=mock_url, host="127.0.0.1", port=0)
    started = threading.Event()
    port_box: list[int] = []

    def _run() -> None:
        asyncio.set_event_loop(loop)
        _, actual_port = loop.run_until_complete(server.start())
        port_box.append(actual_port)
        started.set()
        loop.run_forever()

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    assert started.wait(timeout=5)
    yield "127.0.0.1", port_box[0], state

    asyncio.run_coroutine_threadsafe(server.close(), loop).result(timeout=3)
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=3)
    httpd.shutdown()


def test_bad_credentials_rejected_28p01(running_proxy) -> None:
    host, port, _ = running_proxy
    client = PgWireTestClient(host, port)
    try:
        res = client.negotiate_ssl_and_login(VALID_USER, "wrong-password")
        assert res["ok"] is False
        assert res["error"]["C"] == "28P01"
    finally:
        client.close()


def test_jdbc_startup_catalog_queries_and_simple_extended_sql(running_proxy) -> None:
    host, port, state = running_proxy
    client = PgWireTestClient(host, port)
    try:
        login = client.negotiate_ssl_and_login(VALID_USER, VALID_PASS)
        assert login["ok"] is True
        assert "15.0" in login["params"]["server_version"]

        # Looker JDBC startup checks
        r_set = client.simple_query("SET extra_float_digits = 3")
        assert r_set["error"] is None and r_set["tag"] == "SET"

        r_ver = client.simple_query("SELECT VERSION()")
        assert r_ver["error"] is None and "Zetaris pgwire proxy" in r_ver["rows"][0][0]

        r_ping = client.simple_query("SELECT 1")
        assert r_ping["error"] is None and r_ping["rows"] == [["1"]]

        # information_schema.tables & columns backed by mock Zetaris Unified Semantic Layer
        r_tables = client.simple_query(
            "SELECT table_catalog, table_schema, table_name, table_type FROM information_schema.tables"
        )
        assert r_tables["error"] is None
        table_pairs = {(r[1], r[2]) for r in r_tables["rows"]}
        assert ("sales", "quarterly_metrics") in table_pairs
        assert ("lightning.metastore.analytics", "executive_kpis") in table_pairs

        r_cols = client.simple_query(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'sales' AND table_name = 'quarterly_metrics'"
        )
        assert r_cols["error"] is None
        col_names = [r[3] for r in r_cols["rows"]]
        assert col_names == ["region", "revenue", "order_count"]

        # Looker-style PG SQL over Simple Query (Q)
        looker_sql = (
            'SELECT "region", SUM("revenue"::numeric) '
            'FROM "sales"."quarterly_metrics" GROUP BY 1 LIMIT 10'
        )
        r_simple = client.simple_query(looker_sql)
        assert r_simple["error"] is None
        assert r_simple["columns"] == [
            ("region", PG_OID_TEXT),
            ("total_revenue", PG_OID_FLOAT8),
            ("order_count", PG_OID_INT4),
        ]
        assert r_simple["rows"][0] == ["North America", "125000.5", "42"]

        # Verify translated SQL + Bearer + X-Org-ID reached mock Zetaris
        last_sql = state.received_queries[-1]
        assert "`region`" in last_sql
        assert "CAST(`revenue` AS DECIMAL(38, 10))" in last_sql
        assert "`sales`.`quarterly_metrics`" in last_sql
        assert (f"Bearer {MOCK_JWT}", MOCK_ORG_ID) in state.auth_headers_seen

        # Same Looker-style PG SQL over Extended Query (P/B/D/E/S) with bound parameter
        r_ext = client.extended_query(
            'SELECT "region", SUM("revenue"::numeric) FROM "sales"."quarterly_metrics" '
            'WHERE "region" = $1 GROUP BY 1 LIMIT 10',
            params=["North America"],
        )
        assert r_ext["error"] is None
        assert r_ext["columns"][0] == ("region", PG_OID_TEXT)
        assert len(r_ext["rows"]) == 2
        assert "'North America'" in state.received_queries[-1]

        # Read-only guard must block DROP TABLE with SQLSTATE 25006 BEFORE reaching mock Zetaris
        before_count = len(state.received_queries)
        r_drop = client.simple_query("DROP TABLE sales.quarterly_metrics")
        assert r_drop["error"] is not None
        assert r_drop["error"]["C"] == "25006"
        assert len(state.received_queries) == before_count
    finally:
        client.close()


def test_real_psql_client_smoke(running_proxy) -> None:
    if not shutil.which("psql"):
        pytest.skip("psql not installed")
    host, port, _ = running_proxy
    env = os.environ.copy()
    env["PGPASSWORD"] = VALID_PASS
    proc = subprocess.run(
        [
            "psql",
            f"host={host} port={port} dbname=zetaris user={VALID_USER} sslmode=disable",
            "-tA",
            "-c",
            'SELECT "region", SUM("revenue"::numeric) FROM "sales"."quarterly_metrics" GROUP BY 1 LIMIT 10',
        ],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    assert "North America|125000.5|42" in proc.stdout
