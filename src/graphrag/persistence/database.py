"""Explicit, bounded connections for the isolated Phase 7 Compose network."""

from contextlib import contextmanager
from enum import StrEnum
from typing import Iterator

from sqlalchemy import URL, create_engine
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError, SQLAlchemyError


class Role(StrEnum):
    MIGRATOR = "graphrag_migrator"
    PUBLISHER = "graphrag_publisher"
    INGESTION = "graphrag_ingestion"
    READER = "graphrag_reader"
    AUDIT_WRITER = "graphrag_audit_writer"
    AUDIT_READER = "graphrag_audit_reader"
    DELIVERY = "graphrag_delivery"


class PersistenceError(RuntimeError):
    """Public startup refusal. Never include a connection string or driver error."""


class RevisionUnavailable(PersistenceError):
    """The verified runtime account cannot find or read the revision table."""


def _engine(role: Role, password: str) -> Engine:
    if type(role) is not Role or type(password) is not str or not password.strip() or "\0" in password:
        raise PersistenceError("Invalid local database configuration.")
    url = URL.create("postgresql+psycopg", username=role.value, password=password,
                     host="postgres", port=5432, database="graphrag")
    return create_engine(
        url, hide_parameters=True, pool_size=2, max_overflow=0, pool_timeout=3,
        pool_pre_ping=True, connect_args={
            "connect_timeout": 3,
            "options": "-c search_path=pg_catalog -c statement_timeout=5000 "
                       "-c lock_timeout=2000 -c idle_in_transaction_session_timeout=10000",
        },
    )


def _check(connection: Connection, role: Role) -> None:
    from .migrate import head

    identity = connection.exec_driver_sql("SELECT current_user, current_database()").one()
    if tuple(identity) != (role.value, "graphrag"):
        raise PersistenceError("Incompatible local database.")
    try:
        versions = connection.exec_driver_sql("SELECT version_num FROM control.alembic_version").scalars().all()
    except DBAPIError as exc:
        # Undefined schema, undefined table or insufficient privilege on this read only.
        if getattr(exc.orig, "sqlstate", None) in {"3F000", "42P01", "42501"}:
            raise RevisionUnavailable("Local database revision unavailable.") from None
        raise
    if versions != [head()]:
        raise PersistenceError("Incompatible local database.")


@contextmanager
def local_pool(role: Role, password: str) -> Iterator[Engine]:
    """One pool per service lifetime. Validate before handing out the engine."""
    if role is Role.MIGRATOR:
        raise PersistenceError("Migration credentials cannot run a service.")
    engine = _engine(role, password)
    try:
        try:
            with engine.connect() as connection:
                _check(connection, role)
        except SQLAlchemyError:
            raise PersistenceError("Local database unavailable.") from None
        yield engine
    finally:
        engine.dispose()
