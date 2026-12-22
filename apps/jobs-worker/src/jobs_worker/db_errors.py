"""Classify PostgreSQL failures that permit a later, independently fenced poll."""

from __future__ import annotations

import psycopg
from sqlalchemy.exc import DBAPIError, OperationalError, SQLAlchemyError

_RECOVERABLE_SQLSTATES = frozenset(
    {
        "40001",  # serialization_failure
        "40P01",  # deadlock_detected
        "55P03",  # lock_not_available
        "57P01",  # admin_shutdown
        "57P02",  # crash_shutdown
        "57P03",  # cannot_connect_now
        "08000",  # connection_exception
        "08001",  # sqlclient_unable_to_establish_sqlconnection
        "08003",  # connection_does_not_exist
        "08004",  # sqlserver_rejected_establishment_of_sqlconnection
        "08006",  # connection_failure
        "08007",  # transaction_resolution_unknown
    }
)


def extract_sqlstate(exc: BaseException) -> str | None:
    """Walk SQLAlchemy/DBAPI exception chains without logging SQL or parameters."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for candidate in (current, getattr(current, "orig", None)):
            if candidate is None:
                continue
            code = getattr(candidate, "sqlstate", None) or getattr(candidate, "pgcode", None)
            if isinstance(code, str) and code:
                return code
        current = current.__cause__ or current.__context__
    return None


def is_recoverable_db_error(exc: BaseException) -> bool:
    """Exclude permission, schema and integrity failures from retry decisions."""
    if not isinstance(exc, (SQLAlchemyError, psycopg.Error)):
        return False
    sqlstate = extract_sqlstate(exc)
    if sqlstate == "55000":
        # PostgreSQL can reject new connections during database maintenance.
        # The same code during a SQL statement can describe a permanent error.
        return isinstance(exc, DBAPIError) and exc.statement is None
    if sqlstate is not None:
        return sqlstate in _RECOVERABLE_SQLSTATES
    return isinstance(exc, (OperationalError, psycopg.OperationalError)) or bool(
        getattr(exc, "connection_invalidated", False)
    )
