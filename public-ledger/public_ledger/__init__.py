"""Public ledger backend.

The package intentionally exposes only two surfaces:

* :class:`Ledger` for validated SQLite writes.
* :func:`public_snapshot` for the read-only public projection.
"""

from .api import public_snapshot
from .db import (
    COMMISSION_RATE,
    LOT_SIZE,
    Ledger,
    LedgerNotInitializedError,
    connect_readonly,
)

__all__ = [
    "COMMISSION_RATE",
    "LOT_SIZE",
    "Ledger",
    "LedgerNotInitializedError",
    "connect_readonly",
    "public_snapshot",
]
