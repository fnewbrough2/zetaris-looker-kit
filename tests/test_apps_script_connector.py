"""Structural and syntax verification for the Looker Studio Apps Script Community Connector."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

CONNECTOR_DIR = Path(__file__).resolve().parents[1] / "looker-studio-connector"
MANIFEST_PATH = CONNECTOR_DIR / "appsscript.json"
CODE_PATH = CONNECTOR_DIR / "Code.gs"


def test_appsscript_manifest_is_valid() -> None:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert manifest["runtimeVersion"] == "V8"
    assert "https://www.googleapis.com/auth/script.external_request" in manifest["oauthScopes"]
    ds = manifest["dataStudio"]
    for req_key in ("name", "logoUrl", "company", "companyUrl", "addonUrl", "supportUrl", "description"):
        assert ds.get(req_key), f"Missing dataStudio.{req_key}"
    assert "Unified Semantic Layer" in ds["description"]
    assert "Query Director" in ds["description"]
    assert "88 connectors" in ds["description"]


def test_code_gs_has_required_looker_studio_functions_and_zetaris_endpoints() -> None:
    src = CODE_PATH.read_text(encoding="utf-8")
    required_fns = [
        "function getAuthType(",
        "function setCredentials(",
        "function isAuthValid(",
        "function resetAuth(",
        "function getConfig(",
        "function getSchema(",
        "function getData(",
        "function isAdminUser(",
    ]
    for fn in required_fns:
        assert fn in src, f"Missing required Apps Script entry point: {fn}"

    assert "PATH_USER_PASS" in src
    assert "/api/auth/login" in src
    assert "/api/proxy/sql-editor/sqls/run-query" in src
    assert "'X-Org-ID'" in src
    assert "CacheService.getUserCache()" in src
    assert "setDateRangeRequired(true)" in src
    assert "newUserError()" in src


def test_code_gs_passes_node_syntax_check() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    # Pass source via stdin with --check using a temporary js check via node -e vm.Script
    src = CODE_PATH.read_text(encoding="utf-8")
    proc = subprocess.run(
        [node, "-e", "const vm=require('vm'); const fs=require('fs'); new vm.Script(fs.readFileSync(process.argv[1],'utf8'));", str(CODE_PATH)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, f"JavaScript syntax error in Code.gs: {proc.stderr}"

def test_code_gs_handles_zetaris_msg_error_field() -> None:
    src = CODE_PATH.read_text(encoding="utf-8")
    assert "body.msg" in src
