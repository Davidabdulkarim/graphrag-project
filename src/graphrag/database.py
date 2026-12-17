"""Database resource ownership and service credential boundaries."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
import logging
from threading import Lock

from neo4j import GraphDatabase, READ_ACCESS, Session

from graphrag.config import (
    DatabasePurpose, GovernedDatabaseSettings, LocalDatabaseSettings, load_governed_database,
)
from graphrag.constraints import initialize_constraints, verify_identity_constraints


_NEO4J_LOG_ORIGINS = (
    "neo4j",
    "neo4j.auth_management",
    "neo4j.io",
    "neo4j.notifications",
    "neo4j.pool",
    "neo4j.session",
)
_database_logging_lock = Lock()
_database_logging_scopes = 0
_database_logging_cleanup = ExitStack()


@contextmanager
def _database_logging() -> Iterator[None]:
    """Mute verified driver origins before handler dispatch during managed database work."""
    global _database_logging_scopes

    with _database_logging_lock:
        if _database_logging_scopes == 0:
            def drop_driver_record(_record: logging.LogRecord) -> bool:
                return False

            with ExitStack() as setup:
                for name in _NEO4J_LOG_ORIGINS:
                    logger = logging.getLogger(name)
                    setup.callback(logger.removeFilter, drop_driver_record)
                    logger.addFilter(drop_driver_record)

                # Keep the default CLI diagnostic without a separate lastResort
                # message. Configured handlers still receive ingestion records.
                ingestion = logging.getLogger("graphrag.ingestion")
                handler = logging.NullHandler()
                setup.callback(ingestion.removeHandler, handler)
                ingestion.addHandler(handler)
                _database_logging_cleanup.enter_context(setup.pop_all())
        _database_logging_scopes += 1

    try:
        yield
    finally:
        with _database_logging_lock:
            _database_logging_scopes -= 1
            if _database_logging_scopes == 0:
                _database_logging_cleanup.close()


@contextmanager
def _sessions(
    settings: LocalDatabaseSettings | GovernedDatabaseSettings, *, chat: bool = False,
) -> Iterator[Callable[[], Session]]:
    """Keep the driver and log filters alive until all caller-owned sessions close."""
    options = dict(connection_timeout=2.0, connection_acquisition_timeout=3.0,
                   max_transaction_retry_time=0.0) if chat else {}
    read = isinstance(settings, GovernedDatabaseSettings) and settings.purpose is DatabasePurpose.RETRIEVAL
    with _database_logging(), GraphDatabase.driver(
        settings.neo4j_uri,
        auth=(settings.neo4j_username, settings.neo4j_password.get_secret_value()),
        **options,
    ) as driver:
        def session() -> Session:
            if read:
                return driver.session(database=settings.neo4j_database, default_access_mode=READ_ACCESS)
            return driver.session(database=settings.neo4j_database)

        yield session


@contextmanager
def local_session(settings: LocalDatabaseSettings) -> Iterator[Session]:
    with _sessions(settings) as session, session() as opened:
        yield opened


def local_chat_sessions(settings: LocalDatabaseSettings) -> AbstractContextManager[Callable[[], Session]]:
    return _sessions(settings, chat=True)


class DatabaseAccessError(RuntimeError):
    """Sanitized failure at a governed resource boundary."""


class DatabaseCleanupError(DatabaseAccessError):
    """The operation returned normally before resource cleanup failed."""


@contextmanager
def _governed_session(purpose: DatabasePurpose) -> Iterator[Session]:
    settings = load_governed_database(purpose)
    caller_error = None
    completed = False
    session_closed = False
    try:
        with _sessions(settings) as session:
            with session() as opened:
                if purpose is DatabasePurpose.INGESTION:
                    opened.execute_read(verify_identity_constraints)
                elif purpose is DatabasePurpose.SCHEMA:
                    initialize_constraints(opened)
                try:
                    yield opened
                    completed = True
                except BaseException as exc:
                    # Preserve the caller's ingestion progress or retrieval diagnostic.
                    caller_error = exc
                    raise
            session_closed = True
    except Exception as exc:
        if exc is caller_error:
            raise
    else:
        # A suppressing driver or session can exit normally after a failed inner step.
        if completed and session_closed:
            return
    if caller_error is not None:
        raise caller_error
    if completed:
        raise DatabaseCleanupError("Database operation completed but cleanup failed.")
    raise DatabaseAccessError("Database setup or schema check failed.")


def initialize_governed_constraints() -> None:
    """Restrict the schema credential to the identity setup operation."""
    with _governed_session(DatabasePurpose.SCHEMA):
        pass


def ingestion_session() -> AbstractContextManager[Session]:
    """Expose the candidate writer only after read-only schema verification."""
    return _governed_session(DatabasePurpose.INGESTION)


def retrieval_session() -> AbstractContextManager[Session]:
    """Read routing is additional to database grants and application authorization."""
    return _governed_session(DatabasePurpose.RETRIEVAL)
