"""Zetaris 2.4.x REST API client (100% Python stdlib)."""

from __future__ import annotations

import json
import re
import ssl
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .sql_translator import ReadOnlyViolationError, check_read_only


class ZetarisAuthError(Exception):
    """Raised when Zetaris /api/auth/login rejects credentials."""


class ZetarisQueryError(Exception):
    """Raised when Zetaris /api/proxy/sql-editor/sqls/run-query fails."""


class ZetarisReadOnlyError(ReadOnlyViolationError):
    """Raised when a mutating SQL statement is blocked in read-only mode."""


@dataclass
class QueryResult:
    headers: list[str] = field(default_factory=list)
    types: list[str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)


_JWT_RE = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")
_SECRET_RE = re.compile(r'''(?i)(password|secret\w*|token|accesskey\w*)(\W{1,4})[^\s'",)]+''')


def scrub_text(val: Any) -> str:
    s = val if isinstance(val, str) else json.dumps(val, default=str)
    s = _JWT_RE.sub("<redacted-jwt>", s)
    return _SECRET_RE.sub(r"\1\2<redacted>", s)


class ZetarisClient:
    """Per-session HTTP client for Zetaris 2.4.x REST endpoints."""

    def __init__(
        self,
        base_url: str,
        org_id: str | None = None,
        timeout: int = 300,
        allow_insecure_tls: bool = False,
        read_only: bool = True,
        default_limit: int = 50000,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.configured_org_id = str(org_id).strip() if org_id else None
        self.timeout = timeout
        self.read_only = read_only
        self.default_limit = default_limit
        self._ssl_ctx = ssl._create_unverified_context() if allow_insecure_tls else None

        self.username: str | None = None
        self._password: str | None = None
        self.token: str | None = None
        self.org_id: str = self.configured_org_id or "1"

    def _request(
        self,
        path: str,
        body: dict[str, Any] | None = None,
        auth: bool = True,
        timeout: int | None = None,
    ) -> tuple[int, Any]:
        headers = {"X-Request-ID": str(uuid.uuid4())}
        data: bytes | None = None
        method = "GET"
        if body is not None:
            method = "POST"
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        if auth:
            if not self.token:
                raise ZetarisAuthError("Not authenticated with Zetaris.")
            headers["Authorization"] = f"Bearer {self.token}"
            headers["X-Org-ID"] = str(self.org_id)

        req = Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=timeout or self.timeout, context=self._ssl_ctx) as resp:
                raw = resp.read().decode("utf-8", "replace") or "{}"
                parsed = json.loads(raw) if raw.lstrip()[:1] in "[{" else raw
                return resp.status, parsed
        except HTTPError as exc:
            raw = exc.read(4096).decode("utf-8", "replace")
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = raw
            return exc.code, parsed
        except URLError as exc:
            return 0, str(exc.reason)

    def login(self, username: str, password: str) -> tuple[str, str]:
        """Authenticate against POST /api/auth/login and cache JWT + org_id."""
        code, body = self._request(
            "/api/auth/login",
            body={"username": username, "password": password},
            auth=False,
            timeout=60,
        )
        if code != 200 or not isinstance(body, dict):
            raise ZetarisAuthError(f"Zetaris login failed (HTTP {code}): {scrub_text(body)[:300]}")

        data_obj = body.get("data") if isinstance(body.get("data"), dict) else {}
        token = (
            body.get("idToken")
            or body.get("token")
            or data_obj.get("token")
            or body.get("accessToken")
        )
        if not token:
            raise ZetarisAuthError("Zetaris login succeeded but no JWT token was returned.")

        user_obj = body.get("user") or data_obj.get("user") or body
        if not isinstance(user_obj, dict):
            user_obj = {}
        detected_org = (
            user_obj.get("orgId")
            or user_obj.get("organizationId")
            or body.get("orgId")
            or "1"
        )

        self.username = username
        self._password = password
        self.token = str(token)
        self.org_id = self.configured_org_id or str(detected_org)
        return self.token, self.org_id

    def run_query(self, sql: str, limit: int | None = None) -> QueryResult:
        """Execute a SQL query via POST /api/proxy/sql-editor/sqls/run-query."""
        if self.read_only:
            try:
                check_read_only(sql)
            except ReadOnlyViolationError as exc:
                raise ZetarisReadOnlyError(str(exc)) from exc

        eff_limit = limit if limit is not None else self.default_limit
        code, body = self._request(
            "/api/proxy/sql-editor/sqls/run-query",
            body={"sql": sql, "limit": eff_limit},
            auth=True,
        )

        if code == 401 and self.username and self._password is not None:
            # Refresh expired JWT once and retry
            self.login(self.username, self._password)
            code, body = self._request(
                "/api/proxy/sql-editor/sqls/run-query",
                body={"sql": sql, "limit": eff_limit},
                auth=True,
            )

        if code == 401:
            raise ZetarisAuthError("Zetaris session expired or unauthorized (HTTP 401).")
        if code != 200 or not isinstance(body, dict):
            msg = self._extract_error(body, code)
            raise ZetarisQueryError(f"Zetaris query failed (HTTP {code}): {msg}")

        raw_headers = body.get("headers") or []
        raw_types = body.get("types") or body.get("columnTypes") or []
        raw_rows = body.get("data") or []

        headers: list[str] = []
        types: list[str] = []
        for idx, h in enumerate(raw_headers):
            if isinstance(h, dict):
                headers.append(str(h.get("name") or h.get("columnName") or f"col_{idx}"))
                htype = h.get("type") or (raw_types[idx] if idx < len(raw_types) else "")
                types.append(str(htype or ""))
            else:
                headers.append(str(h))
                types.append(str(raw_types[idx]) if idx < len(raw_types) else "")

        rows = [list(r) if isinstance(r, (list, tuple)) else [r] for r in raw_rows]
        return QueryResult(headers=headers, types=types, rows=rows)

    @staticmethod
    def _extract_error(body: Any, code: int) -> str:
        if isinstance(body, dict):
            raw = body.get("message") or body.get("error") or body.get("detail") or body
            return scrub_text(raw)[:400]
        return scrub_text(body)[:400] if body else f"HTTP {code}"
