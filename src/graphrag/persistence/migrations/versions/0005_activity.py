"""Closed operational events and shared durable delivery for both journals."""

from alembic import op

revision = "0005_activity"
down_revision = "0004_attempt_evidence"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE audit.activity (
            event_id uuid PRIMARY KEY CHECK (event_id <> '00000000-0000-0000-0000-000000000000'),
            started_at timestamptz NOT NULL,
            schema_version integer NOT NULL DEFAULT 1 CHECK (schema_version = 1),
            configuration_version bigint NOT NULL CHECK (configuration_version > 0),
            policy_version bigint NOT NULL CHECK (policy_version > 0),
            kind text NOT NULL CHECK (kind IN ('open','identity','question','release_blocked',
                'reset','close','bind','session','retrieval','disclosure','offline_step')),
            completed boolean NOT NULL DEFAULT false,
            outcome text NOT NULL DEFAULT 'unknown' CHECK (outcome IN
                ('unknown','success','denied','failed','cancelled','partial')),
            reason text CHECK (reason IN ('identity','authority','scope','publication','schema',
                'database','invalid','unclassified','restricted','no_approval','capacity',
                'resource_limit','confirmed','unchanged','conflict')),
            request_id uuid, conversation_id uuid, publication_id uuid,
            purpose text CHECK (purpose IN ('collaboration','delivery','personnel','hr')),
            operation text CHECK (operation IN ('resolve_entity','suggest_entities',
                'get_employee_projects','get_employee_skills','get_employee_technologies',
                'get_management_chain','get_direct_reports','get_employee_organization',
                'get_department_organization','get_project_staffing','get_project_dependencies',
                'get_project_context','get_recorded_skill_coverage')),
            classification text CHECK (classification IN ('C1','C2','C3','C4')),
            CHECK (publication_id IS NULL OR kind NOT IN ('open','identity','reset','close')),
            CHECK (operation IS NULL OR kind='retrieval'),
            CHECK (classification IS NULL OR kind IN ('retrieval','disclosure'))
        )
    """)
    op.execute("""
        CREATE FUNCTION audit.admit(eid uuid, started timestamptz, config bigint, policy bigint,
            category text, req uuid, conversation uuid, pub uuid, use_for text, op_name text)
        RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            UPDATE audit.capacity SET claimed=claimed+1 WHERE claimed < slots;
            IF NOT FOUND THEN
                UPDATE audit.capacity SET lost=lost+1 WHERE claimed=slots;
                IF NOT FOUND THEN RAISE EXCEPTION 'Missing audit capacity'; END IF;
                RETURN false;
            END IF;
            INSERT INTO audit.activity(event_id,started_at,configuration_version,policy_version,
                kind,request_id,conversation_id,publication_id,purpose,operation)
            VALUES (eid,started,config,policy,category,req,conversation,pub,use_for,op_name);
            RETURN true;
        END $$
    """)
    op.execute("""
        CREATE FUNCTION audit.finish(eid uuid, req uuid, pub uuid, result text, cause text, level_code text)
        RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            UPDATE audit.activity SET completed=true, request_id=req, publication_id=pub,
                outcome=result, reason=cause, classification=level_code
            WHERE event_id=eid AND NOT completed AND (request_id IS NULL OR request_id=req)
              AND (publication_id IS NULL OR publication_id=pub);
            RETURN FOUND;
        END $$
    """)
    op.execute("""
        CREATE TABLE audit.outbox (
            event_id uuid PRIMARY KEY,
            journal text NOT NULL CHECK (journal IN ('activity','lifecycle')),
            available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            token uuid, attempts bigint NOT NULL DEFAULT 0, failures bigint NOT NULL DEFAULT 0,
            delivered_at timestamptz
        )
    """)
    op.execute("CREATE INDEX due_events ON audit.outbox(available_at,event_id) WHERE delivered_at IS NULL")
    op.execute("""
        CREATE FUNCTION audit.enqueue() RETURNS trigger LANGUAGE plpgsql
        SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            INSERT INTO audit.outbox(event_id,journal) VALUES (NEW.event_id,TG_TABLE_NAME);
            RETURN NEW;
        END $$
    """)
    for journal in ("lifecycle", "activity"):
        op.execute(f"""
            CREATE TRIGGER enqueue AFTER UPDATE ON audit.{journal}
            FOR EACH ROW WHEN (NOT OLD.completed AND NEW.completed)
            EXECUTE FUNCTION audit.enqueue()
        """)
    op.execute("""
        INSERT INTO audit.outbox(event_id,journal)
        SELECT event_id,'lifecycle' FROM audit.lifecycle WHERE completed
    """)
    op.execute("""
        CREATE FUNCTION audit.claim() RETURNS TABLE (claim_id uuid, payload jsonb)
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
        WITH next_item AS (
            SELECT event_id FROM audit.outbox
            WHERE delivered_at IS NULL AND available_at <= clock_timestamp()
            ORDER BY available_at,event_id LIMIT 1 FOR UPDATE SKIP LOCKED
        ), claimed AS (
            UPDATE audit.outbox AS q SET attempts=attempts+1, token=gen_random_uuid(),
                available_at=clock_timestamp()+interval '30 seconds'
            FROM next_item n WHERE q.event_id=n.event_id
            RETURNING q.event_id,q.token,q.journal
        )
        SELECT c.token,to_jsonb(a)-'completed' FROM claimed c JOIN audit.activity a USING(event_id)
        WHERE c.journal='activity' AND a.completed
        UNION ALL
        SELECT c.token,to_jsonb(l)-'completed' FROM claimed c JOIN audit.lifecycle l USING(event_id)
        WHERE c.journal='lifecycle' AND l.completed
        $$
    """)
    op.execute("""
        CREATE FUNCTION audit.settle(eid uuid, claim_id uuid, accepted boolean)
        RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            UPDATE audit.outbox SET token=NULL,
                delivered_at=CASE WHEN accepted THEN clock_timestamp() END,
                failures=failures + CASE WHEN accepted THEN 0 ELSE 1 END,
                available_at=clock_timestamp()+interval '1 second'
            WHERE event_id=eid AND token=claim_id AND delivered_at IS NULL
              AND available_at > clock_timestamp();
            RETURN FOUND;
        END $$
    """)
    op.execute("""
        CREATE VIEW audit.metrics AS
        SELECT slots, claimed, lost,
            (SELECT count(*) FROM audit.activity WHERE NOT completed) +
            (SELECT count(*) FROM audit.lifecycle WHERE NOT completed) AS unfinished,
            (SELECT count(*) FROM audit.outbox WHERE delivered_at IS NULL) AS backlog,
            (SELECT count(*) FROM audit.outbox WHERE token IS NOT NULL AND
                available_at <= clock_timestamp()) AS expired_claims,
            (SELECT coalesce(sum(failures),0) FROM audit.outbox) AS failures
        FROM audit.capacity
    """)
    op.execute("GRANT SELECT ON audit.activity,audit.metrics TO graphrag_audit_reader")
    op.execute("GRANT USAGE ON SCHEMA audit TO graphrag_delivery")
    for name in ("admit", "finish", "claim", "settle", "enqueue"):
        op.execute(f"REVOKE ALL ON FUNCTION audit.{name} FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION audit.admit, audit.finish TO graphrag_audit_writer")
    op.execute("GRANT EXECUTE ON FUNCTION audit.claim, audit.settle TO graphrag_delivery")


def downgrade() -> None:
    raise RuntimeError("Preserve audit evidence and pending deliveries during recovery.")
