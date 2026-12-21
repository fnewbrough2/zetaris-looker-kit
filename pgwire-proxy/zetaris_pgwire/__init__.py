"""Read-only PostgreSQL v3 wire-protocol proxy for Zetaris 2.4.x."""

__version__ = "0.1.0"

from .zetaris_client import (
    QueryResult,
    ZetarisAuthError,
    ZetarisClient,
    ZetarisQueryError,
    ZetarisReadOnlyError,
)
from .sql_translator import check_read_only, translate_pg_to_zetaris

__all__ = [
    "__version__",
    "QueryResult",
    "ZetarisAuthError",
    "ZetarisClient",
    "ZetarisQueryError",
    "ZetarisReadOnlyError",
    "check_read_only",
    "translate_pg_to_zetaris",
]
