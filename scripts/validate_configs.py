"""Validate JSON, YAML, and Dockerfiles shipped in this repository."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {
    ".git",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "__pycache__",
    "venv",
}


def _iter_files() -> list[Path]:
    files: list[Path] = []
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.relative_to(ROOT).parts):
            continue
        files.append(path)
    return files


def _check_dockerfile(path: Path) -> None:
    lines = [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if not lines or not lines[0].startswith("FROM "):
        raise SystemExit(f"{path.relative_to(ROOT)}: first instruction must be FROM")
    body = "\n".join(lines)
    if "ENTRYPOINT " not in body and "CMD " not in body:
        raise SystemExit(f"{path.relative_to(ROOT)}: missing ENTRYPOINT or CMD")
    print(f"dockerfile ok {path.relative_to(ROOT)}")


def main() -> int:
    found_json = False
    found_yaml = False
    found_docker = False
    for path in _iter_files():
        name = path.name
        if name.endswith(".json"):
            json.loads(path.read_text(encoding="utf-8"))
            print(f"json ok {path.relative_to(ROOT)}")
            found_json = True
        elif name.endswith((".yml", ".yaml")):
            yaml.safe_load(path.read_text(encoding="utf-8"))
            print(f"yaml ok {path.relative_to(ROOT)}")
            found_yaml = True
        elif name == "Dockerfile":
            _check_dockerfile(path)
            found_docker = True
    if not (found_json and found_yaml and found_docker):
        missing = []
        if not found_json:
            missing.append("JSON")
        if not found_yaml:
            missing.append("YAML")
        if not found_docker:
            missing.append("Dockerfile")
        raise SystemExit(f"Expected config files were not found: {', '.join(missing)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
