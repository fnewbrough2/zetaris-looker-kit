# Zetaris Looker Studio Community Connector

A ready-to-deploy **Google Apps Script Community Connector** for Looker Studio that queries **Zetaris 2.4.x** in place through the Zetaris REST API (`/api/auth/login` and `/api/proxy/sql-editor/sqls/run-query`).

## Features
- **Pass-through authentication (`PATH_USER_PASS`):** Each user signs in with their Zetaris HTTPS URL, email, and password so Zetaris's deny-by-default governance, row filters, and column policies apply per user.
- **JWT caching & automatic refresh:** Caches the `idToken` and `X-Org-ID` in `CacheService.getUserCache()` and re-authenticates once automatically on HTTP `401`.
- **Two query modes:**
  1. **Unified Semantic Layer View / Table** (schema discovered via `DESCRIBE` with `LIMIT 0` fallback).
  2. **Custom Governed SQL** (read-only `SELECT` with optional `{{START_DATE}}` / `{{END_DATE}}` date-range pushdown).
- **Type mapping:** Maps Zetaris/Spark SQL types (`BIGINT`, `INT`, `DOUBLE`, `DECIMAL`, `BOOLEAN`, `DATE`, `TIMESTAMP`, `STRING`) to Looker Studio `FieldType`s and formats dates/timestamps cleanly.

## Option 1: Deploy via Browser (`script.google.com`)
1. Go to [script.google.com](https://script.google.com) and click **New project**.
2. Open **Project Settings** (gear icon) and check **Show "appsscript.json" manifest file in editor**.
3. Open `appsscript.json` in the editor and replace its contents with [`appsscript.json`](appsscript.json).
4. Open `Code.gs` in the editor and replace its contents with [`Code.gs`](Code.gs).
5. Click **Save** (Ctrl/Cmd + S).
6. Click **Deploy → Test deployments → Copy** next to **Head Deployment ID**.
7. Open the direct test link in your browser:
   ```
   https://lookerstudio.google.com/datasources/create?connectorId=<HEAD_DEPLOYMENT_ID>
   ```
8. Authorize the Apps Script connector, then enter:
   - **Path:** Your Zetaris HTTPS base URL (e.g. `https://zetaris.example.com`)
   - **Username:** Your Zetaris email
   - **Password:** Your Zetaris password
9. Choose a Unified Semantic Layer view/table (e.g. `lightning.metastore.sales.quarterly_metrics`) or enter a read-only `SELECT` query and click **Connect**.

## Option 2: Deploy via `clasp` CLI
```bash
npm install -g @google/clasp
clasp login
cd looker-studio-connector
clasp create --title "Zetaris Looker Studio Connector" --type standalone
clasp push
clasp deploy --description "Zetaris 2.4.x Community Connector"
```

## Connecting to a Local Zetaris Instance (Dev / Demo)
Google Apps Script `UrlFetchApp.fetch()` requires a **public HTTPS endpoint** — it cannot reach `http://localhost:3000` or private RFC-1918 IPs directly. Expose your local Zetaris instance over a temporary HTTPS tunnel:

- **Cloudflare Quick Tunnel (zero account required):**
  ```bash
  cloudflared tunnel --url http://localhost:3000
  ```
- **ngrok:**
  ```bash
  ngrok http 3000
  ```
- **Tailscale Funnel:**
  ```bash
  tailscale funnel 3000
  ```

Paste the generated `https://...` URL into the connector's **Path** field.

## Apps Script Platform Quotas
- 6-minute maximum execution time per call
- 50 MB maximum HTTP response size per `UrlFetchApp.fetch()` call
- 1,000,000 rows maximum per `getData()` response
- For large analytical workloads or LookML modeling, use the PostgreSQL `pgwire` proxy in `../pgwire-proxy/`.
