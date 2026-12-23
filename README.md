# Zetaris Looker Connector Kit

A self-contained, open-source community kit for connecting **Looker Studio** and **Google Looker** to **Zetaris 2.4.x** so analysts and BI teams can **query in place** across **88 connectors** through Zetaris's **Unified Semantic Layer** and **Query Director** — with pass-through authentication and deny-by-default governance preserved on every query.

## Why Two Paths?

Google Looker and Looker Studio use completely different connectivity models:

| Path | Target Tool | How It Works | Best For |
| --- | --- | --- | --- |
| **Path A: `looker-studio-connector/`** | **Looker Studio** | Google Apps Script Community Connector calling the Zetaris 2.4.x REST API over HTTPS | Fast 5-minute POC, Looker Studio dashboards, custom governed SQL with date-range pushdown |
| **Path B: `pgwire-proxy/`** | **Google Looker** (and Looker Studio's native PostgreSQL connector) | Zero-dependency Python 3.10+ read-only PostgreSQL v3 wire-protocol (`pgwire`) sidecar proxy in front of Zetaris's REST API | Full LookML semantic modeling, Looker-hosted, Looker (Google Cloud core), customer-hosted Looker, and any PostgreSQL client (`psql`, JDBC) |

## Architecture

```
Looker Studio (Cloud)
  └── Path A: Apps Script Community Connector (HTTPS)
        └── Zetaris 2.4.x REST API (/api/auth/login + /api/proxy/sql-editor/sqls/run-query)
              └── Unified Semantic Layer + Query Director (88 connectors, query in place)

Google Looker / Looker Studio PostgreSQL Connector / psql
  └── Path B: zetaris_pgwire (PostgreSQL v3 wire protocol, TCP 5432, optional TLS)
        ├── Pass-through auth (username + password -> Zetaris JWT per session)
        ├── pg_catalog & information_schema emulation -> Zetaris Unified Semantic Layer
        ├── Read-only SQL guard + PostgreSQL-to-Zetaris SQL translation
        └── Zetaris 2.4.x REST API (/api/auth/login + /api/proxy/sql-editor/sqls/run-query)
              └── Unified Semantic Layer + Query Director (push down to sources)
```

## Quick Start

### Path A — Looker Studio Community Connector
1. Open [script.google.com](https://script.google.com), create a new project, and enable **Show "appsscript.json" manifest file in editor** under Project Settings.
2. Paste `looker-studio-connector/appsscript.json` and `looker-studio-connector/Code.gs`.
3. Click **Deploy → Test deployments → Copy Head Deployment ID**, open `https://lookerstudio.google.com/datasources/create?connectorId=<DEPLOYMENT_ID>`, and sign in with your Zetaris HTTPS URL, email, and password.

See [`looker-studio-connector/README.md`](looker-studio-connector/README.md) for full setup and `clasp` deployment instructions.

### Path B — PostgreSQL `pgwire` Proxy for Google Looker
```bash
cd pgwire-proxy
python3 -m zetaris_pgwire --zetaris-url http://localhost:3000 --port 5432
```
Or with Docker Compose:
```bash
cd pgwire-proxy
cp .env.example .env
# Edit .env with your ZETARIS_URL (and optional TLS cert/key)
docker compose up -d
```
Then in Google Looker (**Admin → Database → Connections → Add Connection**), select **PostgreSQL**, enter the proxy host/port, and supply your Zetaris email and password.

See [`pgwire-proxy/README.md`](pgwire-proxy/README.md) for TLS, Looker-hosted, and Looker (Google Cloud core) setup.

## Connecting Cloud Looker / Looker Studio to a Local or Private Zetaris Instance

| Scenario | Recommended Tunnel / Network Path |
| --- | --- |
| **Looker Studio Community Connector → Local Zetaris** (needs public HTTPS) | `cloudflared tunnel --url http://localhost:3000`, `ngrok http 3000`, or `tailscale funnel 3000` |
| **Google Looker / Looker Studio PostgreSQL → Local `pgwire` Proxy** (needs raw TCP) | `ngrok tcp 5432` or reverse SSH tunnel (`ssh -R 5432:localhost:5432 user@bastion-host`) |
| **Looker (original, Looker-hosted) → Private VPC / On-Prem** | Looker SSH tunnel to a bastion host, or TLS + IP allowlist |
| **Looker (Google Cloud core) → Private VPC / On-Prem** | Private Service Connect (PSC), Private IP / VPC Peering + Cloud VPN / Interconnect, or Egress Public IP allowlist + TLS (SSH tunnels are not supported on Google Cloud core) |
| **Customer-hosted Looker → Local / Private Zetaris** | Direct LAN / VPC connection to `zetaris_pgwire` |

## Verification & Tests

Run the full automated test suite (no live Zetaris instance required — uses a real local mock Zetaris 2.4.x HTTP server and real TCP PostgreSQL v3 wire tests). Secret scanning, lint, and config checks are listed in [`AGENTS.md`](AGENTS.md).

```bash
python3 -m py_compile pgwire-proxy/zetaris_pgwire/*.py tests/*.py
pytest -v tests/
node --check looker-studio-connector/Code.gs
```

## License

Licensed under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE).
