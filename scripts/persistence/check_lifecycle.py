"""PostgreSQL checks in a disposable local project, never a developer database."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from graphrag.audit import (
    AuditEventType as Kind, AuditOutcome as Outcome, AuditUnavailable, ConfigurationReference,
)
from graphrag.persistence.database import Role, local_pool
from graphrag.persistence.lifecycle import LifecycleJournal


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
    # Destructive fixture boundary. Run this case last in the disposable cluster.
    journal, reader, _ = stores
    with reader.connect() as conn:
        remaining = conn.exec_driver_sql("SELECT slots - claimed FROM audit.capacity").scalar_one()
    assert remaining > 1
    for _ in range(remaining - 1):
        with journal.record(Kind.VERIFY) as ticket:
            ticket.finish(Outcome.CANCELLED)
    barrier = Barrier(2)

    def compete(_):
        barrier.wait(timeout=10)
        try:
            with journal.record(Kind.BUILD):
                return True
        except AuditUnavailable:
            return False

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(compete, range(2))) == [False, True]
    with pytest.raises(AuditUnavailable), journal.record(Kind.VERIFY):
        pytest.fail("unreserved verification")
    for kind in (Kind.RECONCILE, Kind.WITHDRAW):
        with journal.record(kind) as ticket:
            assert not ticket.pending
    with reader.connect() as conn:
        assert conn.exec_driver_sql("SELECT claimed, slots, lost FROM audit.capacity").one() == (256, 256, 4)
