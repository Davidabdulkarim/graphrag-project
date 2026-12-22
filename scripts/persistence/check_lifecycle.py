"""PostgreSQL checks in a disposable local project, never a developer database."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from graphrag.audit import (
    AuditEventType as Kind, AuditOutcome as Outcome, AuditUnavailable, ConfigurationReference,
)
from graphrag.persistence.database import Role, local_pool
from graphrag.persistence.lifecycle import LifecycleJournal


# Known to both test processes in this single-use, disposable database.
RESTART_ATTEMPT = UUID("302535f6-8972-4702-aba2-18a053b59d93")


@pytest.fixture
def stores():
    with ExitStack() as stack:
        def engine(role):
            return stack.enter_context(local_pool(role, os.environ[f"{role.name}_PASSWORD"]))
        yield (LifecycleJournal(engine(Role.PUBLISHER), ConfigurationReference(3, 5)),
               engine(Role.AUDIT_READER), engine(Role.READER))


def row(reader, ticket):
    with reader.connect() as conn:
        return conn.execute(text("SELECT * FROM audit.lifecycle WHERE event_id=:id"),
                            {"id": ticket.event.event_id}).one()


def test_admission_completion_and_permissions(stores):
    journal, reader, retrieval = stores
    with journal.record(Kind.BUILD) as event:
        pending = row(reader, event)
        assert not pending.completed and pending.outcome == "unknown"
        assert (pending.configuration_version, pending.policy_version) == (3, 5)
        event.finish(Outcome.SUCCESS, publication_id=uuid4())
    final = row(reader, event)
    assert final.completed and final.publication_id == event.event.publication_id
    with pytest.raises(AuditUnavailable):
        with journal.engine.begin() as conn:
            type(event)(event.event, True).complete_in(conn)
    assert row(reader, event) == final
    for engine, statement in (
        (journal.engine, "SELECT * FROM audit.lifecycle"),
        (retrieval, "SELECT publication.reserve_event(NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL)"),
        (reader, "DELETE FROM audit.lifecycle"),
    ):
        with pytest.raises(ProgrammingError) as failure, engine.begin() as conn:
            conn.exec_driver_sql(statement)
        assert failure.value.orig.sqlstate == "42501"


def test_aborted_transaction_never_publishes_success(stores):
    journal, reader, _ = stores
    with pytest.raises(TimeoutError), journal.record(Kind.ACTIVATE, expected_revision=0) as ticket:
        with journal.engine.begin() as conn:
            ticket.finish(Outcome.SUCCESS, revision=1)
            ticket.complete_in(conn)
            raise TimeoutError()
    result = row(reader, ticket)
    assert not result.completed and result.outcome == "unknown" and result.revision is None


def test_saturation_last(stores):
    # Separate invocation after a PostgreSQL restart and a fresh client process.
    from test_governed_ingestion import CONFIG, COUNTS, SPEC, Graph, NOW, generate_initial_dataset
    from graphrag.persistence.publications import PostgresController
    from graphrag.governed_ingestion import ActivationOutcome

    journal, reader, _ = stores
    target = Graph()
    service = PostgresController({"a": target}, namespace="staff", schema_version="1.0", seed=92,
                                 lineage="demo", clock=lambda: NOW, audit=journal)
    persisted = service.selection()
    assert persisted.revision == 1
    key = persisted.publication.publication_id
    with reader.connect() as conn:
        assert conn.execute(text("""
            SELECT revision FROM audit.lifecycle WHERE kind='activate'
            AND outcome='success' AND publication_id=:id
        """), {"id": key}).scalar_one() == 1
    with reader.connect() as conn:
        remaining = conn.exec_driver_sql("SELECT slots - claimed FROM audit.capacity").scalar_one()
    assert remaining > 3
    for _ in range(remaining - 3):
        with journal.record(Kind.VERIFY) as ticket:
            ticket.finish(Outcome.CANCELLED)
    barrier = Barrier(2)

    def compete(_):
        try:
            with journal.record(Kind.BUILD):
                barrier.wait(timeout=10)
                with journal.record(Kind.VERIFY):
                    return True
        except AuditUnavailable:
            return False

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(compete, range(2))) == [False, True]
    with pytest.raises(AuditUnavailable):
        service.build_candidate(generate_initial_dataset(CONFIG), SPEC, expected_counts=COUNTS)
    assert not target.writes
    assert service.reconcile_activation(
        key, expected_revision=0, attempt_id=RESTART_ATTEMPT) is ActivationOutcome.CONFIRMED
    service.withdraw(expected_revision=1)
    assert service.selection().revision == 2 and service.current() is None
    with reader.connect() as conn:
        assert conn.exec_driver_sql("SELECT claimed, slots, lost FROM audit.capacity").one() == (256, 256, 4)
