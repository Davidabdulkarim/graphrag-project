"""Disposable two-volume test. Only the host runner may change the server mode."""

import os
from pathlib import Path
import sys
import time
from uuid import uuid4


def wait_for(name):
    deadline = time.monotonic() + 240
    while not Path("/tmp", name).exists():
        if time.monotonic() >= deadline or Path("/tmp/abort").exists() or Path("/tmp/finished").exists():
            raise RuntimeError(f"Graph transition incomplete: {name}")
        time.sleep(0.2)


def transition(step):
    Path("/tmp", "ready-" + step).touch()
    wait_for("resume-" + step)


def check():
    from contextlib import ExitStack
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta
    from unittest.mock import Mock

    import pytest
    from sqlalchemy import text

    from graph_target import CommunityTarget
    from test_governed_ingestion import CONFIG, COUNTS, NOW, SPEC, generate_initial_dataset
    from graphrag.audit import AuditRecorder, ConfigurationReference
    from graphrag.database import _database_logging
    from graphrag.authorization import (
        AccessDenied, AccessPurpose, AuthorizationFacts, AuthorizedGraphRetriever, PublishedGraph,
    )
    from graphrag.governed_ingestion import BuildError
    from graphrag.identity import AuthenticatedPrincipal, BusinessRole, ExecutionMode, PrincipalId, RequestContext
    from graphrag.persistence.activity import PostgresAuditJournal
    from graphrag.persistence.database import Role, local_pool
    from graphrag.persistence.lifecycle import LifecycleJournal
    from graphrag.persistence.publications import PostgresController, PostgresSource
    from graphrag.publication import PublicationError, PublicationState
    from graphrag.synthetic_data.schema import EmploymentStatus, Skill

    if not __debug__:
        raise RuntimeError("Graph checks require assertions")
    joined = os.environ.get("JOINED_TEST") == "1"
    # Keep the deterministic dataset's business reference date. The new
    # observation and publication must share the live login's UTC clock.
    clock = (lambda: datetime.now(UTC)) if joined else (lambda: NOW)
    start = clock()
    with ExitStack() as stack:
        stack.enter_context(_database_logging())
        def pool(role):
            return stack.enter_context(local_pool(role, os.environ[role.name + "_PASSWORD"]))

        def target(name):
            resource = CommunityTarget(name, os.environ[f"GRAPH_{name.upper()}_PASSWORD"], transition)
            stack.callback(resource.close)
            return resource

        targets = {"graph-" + name: target(name) for name in "ab"}
        a, b = targets.values()
        first_generation, second_generation = a.generation(), b.generation()
        assert first_generation != second_generation
        settings = dict(namespace="wp74", schema_version=SPEC.schema_version, seed=SPEC.seed,
                        lineage=SPEC.lineage, clock=clock)
        journal = LifecycleJournal(pool(Role.PUBLISHER), ConfigurationReference(7, 7 if joined else 4))
        audit = pool(Role.AUDIT_READER)
        reader = pool(Role.READER)
        controller = PostgresController(targets, audit=journal, **settings)
        source = PostgresSource(targets, engine=reader, **settings)
        activity = AuditRecorder(PostgresAuditJournal(pool(Role.AUDIT_WRITER)), journal.reference)
        graph = PublishedGraph(source, "wp74", SPEC.schema_version, activity)
        spec = replace(SPEC, namespace="wp74", target_id="graph-a",
                       observed_at=start, valid_until=start + timedelta(hours=1))
        dataset = generate_initial_dataset(CONFIG)
        skill_ids = frozenset(x.skill_id for x in dataset.entities if isinstance(x, Skill))
        employee = "EMP-000001"
        subject = PrincipalId("synthetic", "worker")
        purpose = AccessPurpose.COLLABORATION
        principal = AuthenticatedPrincipal(subject, frozenset({BusinessRole.EMPLOYEE}),
                                           start, spec.valid_until, employee)
        context = RequestContext(ExecutionMode.ENTERPRISE, start, principal)
        authority = Mock()
        authority.snapshot.return_value = AuthorizationFacts(
            subject, purpose, start, spec.valid_until, start.date(), EmploymentStatus.ACTIVE,
            namespace="wp74", directory=frozenset({employee}), skills=skill_ids,
        )

        def read(pin):
            with pin.session() as session:
                retriever = AuthorizedGraphRetriever(session, context=context, source=authority, purpose=purpose)
                return retriever.get_employee_skills(employee).value.skills

        a.schema()
        # A separate, uncommitted transaction bypasses the adapter's process lock.
        with a._driver.session(database="neo4j") as session, session.begin_transaction() as tx:
            tx.run("CREATE (:PendingProbe)").consume()
            assert not a.drained(first_generation)
            with pytest.raises(PublicationError):
                a.seal(first_generation)
            tx.rollback()
        with a.writer(first_generation):
            assert not a.drained(first_generation)
            with pytest.raises(PublicationError):
                a.seal(first_generation)
        first = controller.build_candidate(dataset, spec, expected_counts=COUNTS).publication
        assert first_generation == a.generation() and a.sealed(first_generation)
        with pytest.raises(PublicationError), a.writer(first_generation):
            pytest.fail("Published writer reopened")
        controller.activate(first.publication_id, expected_revision=0, attempt_id=uuid4())
        pin = graph.bind(clock=clock)
        before = read(pin)
        assert before

        # No constraints on B. Failure must not disturb A or release B to readers.
        spec_b = replace(spec, target_id="graph-b")
        for item in dataset.entities:
            if isinstance(item, Skill):
                item.name = "Changed " + item.skill_id
        with pytest.raises(BuildError) as failed:
            controller.build_candidate(dataset, spec_b, expected_counts=COUNTS)
        assert failed.value.stage == "schema" and failed.value.retryable
        with pytest.raises(PublicationError), b.reader(second_generation):
            pytest.fail("Unsealed candidate read")
        assert read(pin) == before and controller.selection().revision == 1
        b.schema()
        # A retry cannot smuggle changed content into an existing reservation.
        with pytest.raises(BuildError):
            controller.replay_candidate(failed.value.publication_id, generate_initial_dataset(CONFIG),
                                        spec_b, expected_counts=COUNTS)
        second = controller.replay_candidate(
            failed.value.publication_id, dataset, spec_b, expected_counts=COUNTS,
        ).publication
        assert second_generation == b.generation() and b.sealed(second_generation)
        assert read(pin) == before
        if joined:
            transition("publish")
        with pytest.raises(AccessDenied), pin.session():
            controller.activate(second.publication_id, expected_revision=1, attempt_id=uuid4())
        with pytest.raises(AccessDenied):
            pin.check()
        assert controller.publication(first.publication_id).state is PublicationState.RETIRED
        fresh = graph.bind(clock=clock)
        after = read(fresh)
        assert fresh.generation == second_generation and after and after != before
        assert all(item.name.startswith("Changed ") for item in after)
        with audit.connect() as conn:
            assert set(conn.execute(text("""
                SELECT DISTINCT publication_id FROM audit.activity
                WHERE kind='retrieval' AND completed AND outcome='success'
                  AND publication_id IN (:first,:second)
            """), dict(first=first.publication_id, second=second.publication_id)).scalars()) == {
                first.publication_id, second.publication_id,
            }
            assert conn.execute(text("""
                SELECT revision FROM audit.lifecycle WHERE kind='activate' AND outcome='success'
                AND publication_id IN (:first,:second) ORDER BY revision
            """), dict(first=first.publication_id, second=second.publication_id)).scalars().all() == [1, 2]

        # A replacement at the same Bolt address must fail even for a fresh process.
        transition("replace")
        with pytest.raises(AccessDenied):
            fresh.check()
        replacement = target("b")
        assert replacement.generation() != second_generation
        assert replacement.sealed(replacement.generation())
        restarted = PostgresSource({"graph-b": replacement}, engine=reader, **settings)
        with pytest.raises(PublicationError):
            restarted.current()
        assert controller.selection().revision == 2
        controller.withdraw(expected_revision=2)
        assert controller.selection().revision == 3 and restarted.current() is None


if __name__ == "__main__":
    if len(sys.argv) == 1:
        try:
            check()
        except Exception as exc:
            import traceback
            for frame in traceback.extract_tb(exc.__traceback__)[-5:]:
                print(f"{Path(frame.filename).name}:{frame.lineno}", flush=True)
            print(f"Governance check failed: {type(exc).__name__} {getattr(exc, 'stage', '')}", flush=True)
            raise SystemExit(1) from None
        finally:
            Path("/tmp/finished").touch()
    elif sys.argv[1] == "wait":
        wait_for("ready-" + sys.argv[2])
    elif sys.argv[1] == "resume":
        Path("/tmp", "resume-" + sys.argv[2]).touch()
    elif sys.argv[1] == "abort":
        Path("/tmp/abort").touch()
    else:
        raise SystemExit(2)
