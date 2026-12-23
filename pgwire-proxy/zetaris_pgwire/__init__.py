"""Read-only PostgreSQL v3 wire-protocol proxy for Zetaris 2.4.x."""

__version__ = "0.1.0"

from .sql_translator import check_read_only, translate_pg_to_zetaris
from .zetaris_client import (
    QueryResult,
    ZetarisAuthError,
    ZetarisClient,
    ZetarisQueryError,
    ZetarisReadOnlyError,
)

__all__ = [
    "QueryResult",
    "ZetarisAuthError",
    "ZetarisClient",
    "ZetarisQueryError",
    "ZetarisReadOnlyError",
    "__version__",
    "check_read_only",
    "translate_pg_to_zetaris",
]
