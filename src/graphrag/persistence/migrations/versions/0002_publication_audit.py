"""Bounded lifecycle audit. Only the inspection role can read journal tables."""

from alembic import op

revision = "0002_publication_audit"
down_revision = "0001_boundaries"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE audit.capacity (
            singleton boolean PRIMARY KEY CHECK (singleton),
            slots integer NOT NULL CHECK (slots > 0),
            claimed integer NOT NULL CHECK (claimed BETWEEN 0 AND slots),
            lost bigint NOT NULL CHECK (lost >= 0)
        )
    """)
    op.execute("INSERT INTO audit.capacity VALUES (true, 256, 0, 0)")
    op.execute("""
        CREATE TABLE audit.lifecycle (
            event_id uuid PRIMARY KEY CHECK (event_id <> '00000000-0000-0000-0000-000000000000'),
            started_at timestamptz NOT NULL,
            schema_version integer NOT NULL DEFAULT 1 CHECK (schema_version = 1),
            configuration_version bigint NOT NULL CHECK (configuration_version > 0),
            policy_version bigint NOT NULL CHECK (policy_version > 0),
            kind text NOT NULL CHECK (kind IN
                ('build','rebuild','replay','verify','activate','withdraw','reconcile')),
            publication_id uuid, previous_id uuid,
            expected_revision bigint CHECK (expected_revision >= 0),
            revision bigint CHECK (revision >= 0),
            completed boolean NOT NULL DEFAULT false,
            outcome text NOT NULL DEFAULT 'unknown' CHECK (outcome IN
                ('unknown','success','denied','failed','cancelled')),
            reason text CHECK (reason IN ('publication','database','schema','capacity',
                                         'confirmed','unchanged','conflict')),
            CHECK (previous_id IS NULL OR kind = 'rebuild'),
            CHECK (kind IN ('activate','withdraw','reconcile')
                   OR (expected_revision IS NULL AND revision IS NULL))
        )
    """)
    op.execute("GRANT SELECT ON audit.capacity, audit.lifecycle TO graphrag_audit_reader")
    # Keep admission independent of the later control transaction. Loss must commit on refusal.
    op.execute("""
        CREATE FUNCTION publication.reserve_event(
            eid uuid, started timestamptz, config bigint, policy bigint,
            category text, pub uuid, prior uuid, expected bigint
        ) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            UPDATE audit.capacity SET claimed = claimed + 1 WHERE claimed < slots;
            IF NOT FOUND THEN
                UPDATE audit.capacity SET lost = lost + 1 WHERE claimed = slots;
                IF NOT FOUND THEN RAISE EXCEPTION 'Missing audit capacity'; END IF;
                RETURN false;
            END IF;
            INSERT INTO audit.lifecycle(event_id, started_at, configuration_version,
                policy_version, kind, publication_id, previous_id, expected_revision)
            VALUES (eid, started, config, policy, category, pub, prior, expected);
            RETURN true;
        END $$
    """)
    op.execute("""
        CREATE FUNCTION publication.finish_event(
            eid uuid, category text, pub uuid, result text, cause text, rev bigint
        ) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            UPDATE audit.lifecycle SET completed = true, outcome = result, reason = cause,
                publication_id = pub, revision = rev
            WHERE event_id = eid AND kind = category AND NOT completed
              AND (publication_id IS NULL OR publication_id = pub);
            RETURN FOUND;
        END $$
    """)
    for name in ("reserve_event", "finish_event"):
        op.execute(f"REVOKE ALL ON FUNCTION publication.{name} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION publication.{name} TO graphrag_publisher")


def downgrade() -> None:
    raise RuntimeError("Preserve audit evidence during recovery.")
