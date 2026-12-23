"""Reserve schema boundaries. Runtime objects require separate reviewed grants."""

from alembic import op

revision = "0001_boundaries"
down_revision = None


def upgrade() -> None:
    op.execute("CREATE SCHEMA publication")
    op.execute("CREATE SCHEMA ingestion")
    op.execute("CREATE SCHEMA audit")
    op.execute("CREATE SCHEMA governance")
    op.execute("ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC")
    op.execute("GRANT USAGE ON SCHEMA publication TO graphrag_publisher, graphrag_reader")
    op.execute("GRANT USAGE ON SCHEMA ingestion TO graphrag_ingestion, graphrag_publisher")
    op.execute("GRANT USAGE ON SCHEMA audit TO graphrag_audit_writer, graphrag_audit_reader")
    op.execute("GRANT USAGE ON SCHEMA control TO graphrag_runtime")
    op.execute("GRANT SELECT ON control.alembic_version TO graphrag_runtime")


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup instead of dropping operational schemas.")
