"""Run only in the disposable Compose probe. No migration or admin credentials."""

import os
import sys

from sqlalchemy.exc import ProgrammingError

from graphrag.persistence.database import RevisionUnavailable, Role, local_pool


def verify_unmigrated(role: Role, password: str) -> None:
    try:
        with local_pool(role, password):
            raise AssertionError("admitted an unmigrated database")
    except RevisionUnavailable:
        return


def verify() -> None:
    for role in Role:
        if role is Role.MIGRATOR:
            continue
        password = os.environ[f"{role.name}_PASSWORD"]
        if sys.argv[1:] == ["unmigrated"]:
            verify_unmigrated(role, password)
            continue
        with local_pool(role, password) as pool:
            with pool.connect() as conn:
                for statement in (
                    "CREATE SCHEMA unexpected",
                    "CREATE TABLE public.unexpected(id int)",
                    "CREATE TABLE publication.unexpected(id int)",
                    "CREATE TABLE ingestion.unexpected(id int)",
                    "CREATE TABLE audit.unexpected(id int)",
                    "CREATE TABLE governance.unexpected(id int)",
                    "CREATE TABLE control.unexpected(id int)",
                    "UPDATE control.alembic_version SET version_num = 'wrong'",
                    "SET ROLE graphrag_migrator",
                    "SET ROLE postgres",
                ):
                    try:
                        conn.exec_driver_sql(statement)
                    except ProgrammingError as exc:
                        if exc.orig.sqlstate != "42501":
                            raise
                        conn.rollback()
                    else:
                        raise AssertionError(f"unexpected privilege for {role}")
                # PostgreSQL returns true if any listed privilege is effective.
                if conn.exec_driver_sql(
                    "SELECT has_table_privilege('control.alembic_version', "
                    "'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN') "
                    "OR has_any_column_privilege('control.alembic_version', "
                    "'INSERT,UPDATE,REFERENCES')"
                ).scalar_one():
                    raise AssertionError(f"unexpected revision table privilege for {role}")
                allowed = conn.exec_driver_sql(
                    "SELECT nspname FROM pg_namespace WHERE nspname IN "
                    "('publication','ingestion','audit','governance','control') "
                    "AND has_schema_privilege(oid, 'USAGE')"
                ).scalars()
                expected = {
                    Role.PUBLISHER: {"publication", "ingestion"},
                    Role.INGESTION: {"ingestion"},
                    Role.READER: {"publication"},
                    Role.AUDIT_WRITER: {"audit"},
                    Role.AUDIT_READER: {"audit"},
                    Role.DELIVERY: {"audit"},
                }
                if set(allowed) != expected[role] | {"control"}:
                    raise AssertionError(f"wrong namespace access for {role}")


if __name__ == "__main__":
    verify()
    print("Runtime schema checks passed.")
