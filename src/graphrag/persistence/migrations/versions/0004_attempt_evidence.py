"""Preserve verification independently of current activation eligibility."""

from alembic import op

revision = "0004_attempt_evidence"
down_revision = "0003_publications"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE ingestion.verification (
            event_id uuid PRIMARY KEY REFERENCES ingestion.attempt(event_id),
            generation uuid NOT NULL,
            input_sha256 text NOT NULL CHECK (input_sha256 ~ '^[0-9a-f]{64}$'),
            nodes bigint NOT NULL CHECK (nodes >= 0),
            relationships bigint NOT NULL CHECK (relationships >= 0),
            verified_at timestamptz NOT NULL,
            version integer NOT NULL CHECK (version = 1)
        )
    """)
    # A previously revoked candidate may already have lost its timestamp.
    # Never substitute a journal admission time or a different attempt's evidence.
    op.execute("""
        INSERT INTO ingestion.verification
            (event_id,generation,input_sha256,nodes,relationships,verified_at,version)
        SELECT a.event_id,b.generation,b.input_sha256,b.nodes,b.relationships,b.verified_at,1
        FROM ingestion.attempt a JOIN publication.build b USING (publication_id)
        WHERE a.stage='verified' AND a.event_id=b.owner_event AND b.verified_at IS NOT NULL
    """)
    op.execute("GRANT SELECT, INSERT ON ingestion.verification TO graphrag_publisher")


def downgrade() -> None:
    raise RuntimeError("Preserve historical verification evidence during recovery.")
