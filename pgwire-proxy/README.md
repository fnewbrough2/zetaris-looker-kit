# Zetaris PostgreSQL `pgwire` Proxy Sidecar

A zero-dependency Python 3.10+ read-only **PostgreSQL v3 wire-protocol (`pgwire`) proxy** that lets **Google Looker** (Looker-hosted, Looker Google Cloud core, customer-hosted), **Looker Studio's native PostgreSQL connector**, and standard PostgreSQL clients (`psql`, JDBC) query **Zetaris 2.4.x** in place across **88 connectors**.

## How It Works
- **Pass-through authentication:** Prompts for PostgreSQL cleartext credentials (over TLS in production) and authenticates directly against Zetaris `POST /api/auth/login`. Every query runs with that user's JWT and `X-Org-ID`, preserving Zetaris's deny-by-default governance, row filters, and column policies.
- **Simple + Extended Query protocol:** Implements both Simple Query (`Q`) and Extended Query (`P` Parse, `B` Bind, `D` Describe, `E` Execute, `S` Sync) required by Looker's bundled `postgresql-jdbc` driver.
- **Unified Semantic Layer catalog emulation:** Serves `information_schema.schemata`, `information_schema.tables`, `information_schema.columns`, and `pg_catalog` (`pg_namespace`, `pg_class`, `pg_attribute`, `pg_type`) directly from Zetaris metadata.
- **PostgreSQL-to-Zetaris SQL translation:** Rewrites double-quoted identifiers, `::type` casts, `EXTRACT(EPOCH FROM ...)`, `NOW()`, `AT TIME ZONE`, `ILIKE`, and `FETCH FIRST N ROWS ONLY` while keeping string literals untouched, so queries push down to sources and route through **Query Director**.
- **Read-only guard:** Rejects `INSERT`, `UPDATE`, `DELETE`, `DROP`, `ALTER`, `TRUNCATE`, `CREATE`, `GRANT`, and `REVOKE` with PostgreSQL SQLSTATE `25006` before reaching Zetaris.

## Running Locally (Zero Third-Party Dependencies)
```bash
cd pgwire-proxy
python3 -m zetaris_pgwire --zetaris-url http://localhost:3000 --port 5432
```

Test immediately with `psql`:
```bash
PGPASSWORD='<your-zetaris-password>' psql "host=127.0.0.1 port=5432 dbname=zetaris user=<your-zetaris-email> sslmode=disable" -c "SELECT VERSION();"
```

## Running with Docker Compose
```bash
cd pgwire-proxy
cp .env.example .env
# Edit .env to set ZETARIS_URL
docker compose up -d
```

## Enabling TLS (Recommended for Cloud Looker)
Generate or mount a valid PEM certificate and key, then pass `--ssl-cert` and `--ssl-key`:
```bash
python3 -m zetaris_pgwire \
  --host 0.0.0.0 \
  --port 5432 \
  --zetaris-url https://zetaris.internal:3000 \
  --ssl-cert /etc/certs/server.crt \
  --ssl-key /etc/certs/server.key
```

## Configuring Google Looker
1. In Google Looker, go to **Admin → Database → Connections → Add Connection**.
2. Choose **Dialect:** `PostgreSQL 9.5+`.
3. Enter **Remote Host:** your proxy host, **Port:** `5432`, **Database:** `zetaris`.
4. Enter your **Zetaris email** as Username and **Zetaris password** as Password.
5. Leave **Persistent Derived Tables (PDTs)** unchecked for read-only mode (if PDTs are needed later, configure a writable Apache Iceberg OTF namespace).
6. Click **Test** to verify connectivity.

## Network Connectivity Options
- **Looker (original, Looker-hosted):** Use Looker's built-in **SSH Tunnel** to a bastion host that can reach `zetaris_pgwire`, or allowlist Looker's static IPs with TLS enabled.
- **Looker (Google Cloud core):** SSH tunnels are not supported. Use **Private Service Connect (PSC)**, **Private IP / VPC Peering + Cloud VPN / Interconnect**, or allowlist the instance's **Egress Public IP** with TLS enabled.
- **Local dev / demo laptop to Cloud Looker:**
  - `ngrok tcp 5432` (exposes a public TCP endpoint pointing to local port `5432`), or
  - Reverse SSH tunnel: `ssh -N -R 5432:127.0.0.1:5432 user@cloud-bastion`.
