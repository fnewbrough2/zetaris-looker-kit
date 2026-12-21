"""CLI entry point for zetaris_pgwire."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os

from .server import PgWireServer


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="zetaris_pgwire",
        description="Read-only PostgreSQL v3 wire-protocol proxy for Zetaris 2.4.x (Google Looker & Looker Studio).",
    )
    p.add_argument(
        "--host",
        default=os.environ.get("PGWIRE_HOST", "127.0.0.1"),
        help="Bind host (default: 127.0.0.1 or PGWIRE_HOST)",
    )
    p.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PGWIRE_PORT", "5432")),
        help="Bind TCP port (default: 5432 or PGWIRE_PORT)",
    )
    p.add_argument(
        "--zetaris-url",
        default=os.environ.get("ZETARIS_URL", "http://localhost:3000"),
        help="Zetaris 2.4.x base URL (default: http://localhost:3000 or ZETARIS_URL)",
    )
    p.add_argument(
        "--org-id",
        default=os.environ.get("ZETARIS_ORG_ID") or None,
        help="Optional X-Org-ID override (auto-detected from /api/auth/login if omitted)",
    )
    p.add_argument(
        "--catalog-root",
        default=os.environ.get("ZETARIS_CATALOG_ROOT", "lightning.metastore"),
        help="Zetaris catalog root for Unified Semantic Layer discovery (default: lightning.metastore)",
    )
    p.add_argument(
        "--ssl-cert",
        default=os.environ.get("PGWIRE_SSL_CERT") or None,
        help="Path to PEM TLS certificate file (enables PostgreSQL SSLRequest upgrade)",
    )
    p.add_argument(
        "--ssl-key",
        default=os.environ.get("PGWIRE_SSL_KEY") or None,
        help="Path to PEM TLS private key file",
    )
    p.add_argument(
        "--allow-insecure-tls",
        action="store_true",
        default=os.environ.get("PGWIRE_ALLOW_INSECURE_TLS", "").lower() in ("1", "true", "yes"),
        help="Skip TLS certificate verification when calling Zetaris over HTTPS (dev only)",
    )
    p.add_argument(
        "--log-level",
        default=os.environ.get("PGWIRE_LOG_LEVEL", "INFO"),
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Logging verbosity (default: INFO)",
    )
    return p


def main() -> None:
    args = build_parser().parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    server = PgWireServer(
        zetaris_url=args.zetaris_url,
        host=args.host,
        port=args.port,
        org_id=args.org_id,
        catalog_root=args.catalog_root,
        ssl_cert=args.ssl_cert,
        ssl_key=args.ssl_key,
        allow_insecure_tls=args.allow_insecure_tls,
    )
    try:
        asyncio.run(server.serve_forever())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
