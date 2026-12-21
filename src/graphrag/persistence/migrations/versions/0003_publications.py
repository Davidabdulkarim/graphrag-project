"""One selection stream per trusted namespace and one permanent owner per generation."""

from alembic import op

revision = "0003_publications"
down_revision = "0002_publication_audit"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE publication.stream (
            namespace text PRIMARY KEY, schema_version text NOT NULL,
            seed bigint NOT NULL, lineage text NOT NULL,
            revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
            last_event uuid REFERENCES audit.lifecycle
        )
    """)
    op.execute("""
        CREATE TABLE publication.build (
            publication_id uuid PRIMARY KEY,
            namespace text NOT NULL REFERENCES publication.stream,
            target_id text NOT NULL UNIQUE, generation uuid NOT NULL UNIQUE,
            schema_version text NOT NULL,
            input_sha256 text NOT NULL CHECK (input_sha256 ~ '^[0-9a-f]{64}$'),
            reference_date date NOT NULL, observed_at timestamptz NOT NULL,
            valid_until timestamptz NOT NULL CHECK (valid_until > observed_at),
            state text NOT NULL CHECK (state IN
                ('building','verifying','verified','published','retired','failed')),
            verified_at timestamptz, published_at timestamptz,
            nodes bigint CHECK (nodes >= 0), relationships bigint CHECK (relationships >= 0),
            retryable boolean NOT NULL DEFAULT false, writes_started boolean NOT NULL DEFAULT false,
            owner_event uuid NOT NULL REFERENCES audit.lifecycle,
            CHECK ((state IN ('verified','published','retired')) = (verified_at IS NOT NULL)),
            CHECK ((state IN ('published','retired')) = (published_at IS NOT NULL)),
            CHECK (verified_at IS NULL OR (verified_at >= observed_at AND nodes IS NOT NULL
                                            AND relationships IS NOT NULL)),
            CHECK (published_at IS NULL OR (published_at >= verified_at AND published_at < valid_until)),
            CHECK (NOT retryable OR state = 'failed')
        )
    """)
    op.execute("CREATE UNIQUE INDEX one_active ON publication.build(namespace) WHERE state='published'")
    op.execute("""CREATE UNIQUE INDEX one_builder ON publication.build(namespace)
                  WHERE state IN ('building','verifying')""")
    op.execute("""
        CREATE TABLE ingestion.attempt (
            sequence bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            event_id uuid UNIQUE NOT NULL REFERENCES audit.lifecycle,
            verify_event uuid UNIQUE NOT NULL REFERENCES audit.lifecycle,
            publication_id uuid NOT NULL REFERENCES publication.build,
            stage text NOT NULL DEFAULT 'reserved',
            nodes_processed bigint, nodes_created bigint,
            relationships_processed bigint, relationships_created bigint,
            commit_outcome text, batch_number integer, record_type text
        )
    """)
    op.execute("CREATE INDEX attempts_by_build ON ingestion.attempt(publication_id,sequence)")
    op.execute("GRANT SELECT ON publication.stream, publication.build, ingestion.attempt TO graphrag_publisher")
    op.execute("GRANT INSERT(namespace,schema_version,seed,lineage), UPDATE(revision,last_event) "
               "ON publication.stream TO graphrag_publisher")
    op.execute("GRANT INSERT, UPDATE(state,verified_at,published_at,nodes,relationships,"
               "retryable,writes_started,owner_event) ON publication.build TO graphrag_publisher")
    op.execute("GRANT INSERT, UPDATE(stage,nodes_processed,nodes_created,relationships_processed,"
               "relationships_created,commit_outcome,batch_number,record_type) "
               "ON ingestion.attempt TO graphrag_publisher")
    # Only current, verified metadata is visible to the retrieval process.
    op.execute("""
        CREATE VIEW publication.active AS
        SELECT b.publication_id, b.namespace, b.target_id, b.generation, b.schema_version,
               b.input_sha256, b.reference_date, b.observed_at, b.valid_until,
               b.state, b.verified_at, b.published_at, s.revision, s.seed, s.lineage
        FROM publication.build b JOIN publication.stream s USING(namespace)
        WHERE b.state='published'
    """)
    op.execute("GRANT SELECT ON publication.active TO graphrag_reader, graphrag_publisher")


def downgrade() -> None:
    raise RuntimeError("Preserve publication and attempt history during recovery.")
