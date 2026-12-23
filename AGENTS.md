# Agent guide

Instructions for people and coding agents working in this repository.

## Commit authorship

Every commit must be authored as:

`fnewbrough2 <fnewbrough2@users.noreply.github.com>`

Do not use a personal name or a personal email address in `user.name` or `user.email`.

## Zero PII and secrets

Do not commit real customer credentials, API keys, personal emails, phone numbers, or internal endpoints.

Docs, configs, fixtures, and tests use clearly synthetic placeholders only (`example.com`, `localhost`, `demo-pass`, mock tokens). `.env` is gitignored; copy `pgwire-proxy/.env.example` and keep real values local.

## Canonical checks

Python 3.12. Dev tools are pinned in `requirements-dev.txt` (`ruff==0.17.8`, `pytest==9.2.0`, `PyYAML==6.0.1`). Install once:

```bash
python3 -m pip install -r requirements-dev.txt
```

Secret scan (gitleaks 8.30.1). No allowlist: this repo has no committed secret-shaped fixtures that need one.

```bash
gitleaks detect --source . --redact --verbose --exit-code 1
```

Python lint, compile, and tests (no live Zetaris instance):

```bash
python3 -m ruff check pgwire-proxy tests scripts
python3 -m py_compile pgwire-proxy/zetaris_pgwire/*.py tests/*.py scripts/*.py
python3 -m pytest -v tests/
```

`tests/test_pgwire_e2e.py` includes a `psql` smoke test. It runs when `psql` is on `PATH` and skips otherwise. CI installs `postgresql-client` so that test runs in the `pytest` job.

JSON, YAML (including GitHub workflows and `docker-compose.yml`), and Dockerfile structure:

```bash
python3 scripts/validate_configs.py
```

Apps Script syntax (`looker-studio-connector/Code.gs`). Node rejects `--check` on a `.gs` extension, so the file is parsed with `vm.Script`:

```bash
node -e "const vm=require('vm'); const fs=require('fs'); new vm.Script(fs.readFileSync(process.argv[1],'utf8'));" looker-studio-connector/Code.gs
```

There are no `.sh` files. If one is added, `bash -n` (and `shellcheck` when installed) must pass before merge. CI runs `bash -n` on every `*.sh` outside `.git`.

## Zetaris terminology and repo invariants

Use these terms:

- `query in place`
- `data virtualization`
- `Unified Semantic Layer` (always written in full)
- `Query Director`
- `AgentFlow` (never `GenZ`)
- `88 connectors`

Do not use `zero copy` or `federated` as default labels. Never write `"nothing copied"`.

Published releases are immutable. Do not retag or republish `v0.1.0`. The release workflow refuses that tag and refuses to replace any release that already exists.
