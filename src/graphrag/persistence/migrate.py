"""Single-purpose migration entry point. No runtime auto-upgrade."""

import os
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.exc import DBAPIError

from .database import PersistenceError, Role, _engine


def _config() -> Config:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).with_name("migrations")).replace("%", "%%"))
    return config


def head() -> str:
    revision = ScriptDirectory.from_config(_config()).get_current_head()
    if not revision:
        raise PersistenceError("Missing migration head.")
    return revision


def upgrade(password: str, *, revision: str = "head") -> None:
    config = _config()
    engine = _engine(Role.MIGRATOR, password)
    try:
        with engine.begin() as connection:
            # Serialize even the first creation of the version table.
            connection.exec_driver_sql("SELECT pg_advisory_xact_lock(71002)")
            config.attributes["connection"] = connection
            command.upgrade(config, revision)
    finally:
        engine.dispose()


if __name__ == "__main__":
    try:
        upgrade(os.environ["MIGRATOR_PASSWORD"])
    except DBAPIError as exc:
        code = getattr(exc.orig, "sqlstate", None)
        if isinstance(code, str) and len(code) == 5 and code.isascii() and code.isalnum():
            raise SystemExit(f"Local database migration failed (SQLSTATE {code}).") from None
        raise SystemExit("Local database migration failed.") from None
    except Exception:
        raise SystemExit("Local database migration failed.") from None
