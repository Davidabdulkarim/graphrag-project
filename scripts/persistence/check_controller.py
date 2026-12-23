"""Disposable PostgreSQL with the same synthetic targets as the offline controller."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import os
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError, TimeoutError as PoolTimeout

from check_lifecycle import RESTART_ATTEMPT, stores
from test_audit import recorder
from test_governed_ingestion import CONFIG, COUNTS, NOW, SPEC, Graph, generate_initial_dataset

from graphrag.audit import AuditEventType as Kind, AuditOutcome, AuditUnavailable, ConfigurationReference
from graphrag.authorization import AccessDenied, PublishedGraph
from graphrag.governed_ingestion import ActivationOutcome, BuildError, Verification
from graphrag.persistence.database import Role, _engine
from graphrag.persistence.lifecycle import LifecycleJournal, Ticket
from graphrag.persistence.publications import PostgresController, PostgresSource
from graphrag.publication import PublicationError, PublicationState as State, ReaderResource


def seed_previous_revision():
    """Create a verified attempt using only the 0003 schema in the disposable probe."""
    engine = _engine(Role.PUBLISHER, os.environ["PUBLISHER_PASSWORD"])
    journal = LifecycleJournal(engine, ConfigurationReference(3, 5))
    key = uuid4()
    try:
        with journal.record(Kind.BUILD, publication_id=key) as build, journal.record(Kind.VERIFY) as verify:
            with engine.begin() as conn:
                assert conn.exec_driver_sql("SELECT version_num FROM control.alembic_version").scalar_one() == (
                    "0003_publications"
                )
                conn.exec_driver_sql("INSERT INTO publication.stream(namespace,schema_version,seed,lineage) "
                                     "VALUES ('legacy','1.0',92,'demo')")
                data = dict(id=key, owner=build.event.event_id, verify=verify.event.event_id,
                            generation=uuid4(), now=NOW, expiry=SPEC.valid_until)
                conn.execute(text("""
                    INSERT INTO publication.build(publication_id,namespace,target_id,generation,schema_version,
                        input_sha256,reference_date,observed_at,valid_until,state,verified_at,nodes,
                        relationships,owner_event)
                    VALUES (:id,'legacy','legacy',:generation,'1.0',repeat('a',64),:now,:now,:expiry,
                            'verified',:now,7,3,:owner)
                """), data)
                conn.execute(text("""
                    INSERT INTO ingestion.attempt(event_id,verify_event,publication_id,stage,
                        nodes_processed,nodes_created,relationships_processed,relationships_created)
                    VALUES (:owner,:verify,:id,'verified',7,7,3,3)
                """), data)
                for ticket in (build, verify):
                    ticket.finish(AuditOutcome.SUCCESS, publication_id=key)
                    ticket.complete_in(conn)
    finally:
        engine.dispose()


if __name__ == "__main__":
    seed_previous_revision()


def test_previous_revision_evidence(stores):
    journal, _, _ = stores
    with journal.engine.connect() as conn:
        key, generation = conn.exec_driver_sql(
            "SELECT publication_id,generation FROM publication.build WHERE namespace='legacy'"
        ).one()
    service = PostgresController({}, namespace="legacy", schema_version="1.0", seed=92,
                                 lineage="demo", clock=lambda: NOW, audit=journal)
    assert service.attempts(key)[0].evidence == Verification(key, generation, "a" * 64, 7, 3, NOW)
    for sql in ("UPDATE ingestion.verification SET nodes=0", "DELETE FROM ingestion.verification"):
        with pytest.raises(ProgrammingError) as error, journal.engine.begin() as conn:
            conn.exec_driver_sql(sql)
        assert error.value.orig.sqlstate == "42501"


def test_persist_selection_for_restart(stores):
    journal, _, _ = stores
    service = PostgresController({"a": Graph()}, namespace="staff", schema_version="1.0", seed=92,
                                 lineage="demo", clock=lambda: NOW, audit=journal)
    key = service.build_candidate(generate_initial_dataset(CONFIG), SPEC,
                                  expected_counts=COUNTS).publication.publication_id
    service.activate(key, expected_revision=0, attempt_id=RESTART_ATTEMPT)


@pytest.fixture
def scenario(stores):
    journal, reader, retrieval = stores
    ns = uuid4().hex
    targets = {ns + suffix: Graph() for suffix in "abc"}
    params = dict(namespace=ns, schema_version="1.0", seed=92, lineage="demo", clock=lambda: NOW)
    data = generate_initial_dataset(CONFIG)

    def controller():
        return PostgresController(targets, audit=journal, **params)

    def build(suffix):
        spec = replace(SPEC, namespace=ns, target_id=ns + suffix)
        return controller().build_candidate(data, spec, expected_counts=COUNTS).publication.publication_id

    return controller, build, targets, params, PostgresSource(targets, engine=retrieval, **params)


def test_select_restart_and_revoke(scenario, stores):
    controller, build, targets, params, source = scenario
    journal, audit, retrieval = stores
    key = build("a")
    assert controller().selection().revision == 0 and source.current() is None
    assert controller().attempts(key)[0].evidence.generation == targets[params["namespace"]+"a"].identity
    attempt = uuid4()
    active = controller().activate(key, expected_revision=0, attempt_id=attempt)
    journal.engine.dispose()
    assert source.current() == controller().current() == active
    with audit.connect() as conn:
        result = conn.execute(text("""
            SELECT event_id,outcome,revision FROM audit.lifecycle WHERE kind='activate' AND publication_id=:id
        """), {"id": key}).one()
        assert result == (attempt, "success", 1)
    assert controller().reconcile_activation(
        key, expected_revision=0, attempt_id=attempt) is ActivationOutcome.CONFIRMED
    assert controller().reconcile_activation(
        key, expected_revision=0, attempt_id=uuid4()) is ActivationOutcome.CONFLICT
    with pytest.raises(ProgrammingError), retrieval.connect() as conn:
        conn.exec_driver_sql("SELECT * FROM publication.build")
    with pytest.raises(PublicationError):
        PostgresController(targets, audit=journal, **dict(params, lineage="other")).selection()
    controller().withdraw(expected_revision=1)
    assert source.current() is None and controller().selection().revision == 2
    assert controller().publication(key).state is State.RETIRED
    with pytest.raises(PublicationError):
        controller().activate(key, expected_revision=2, attempt_id=uuid4())


def test_race(scenario):
    controller, build, *_ = scenario
    keys = [build("a"), build("b")]
    start = Barrier(2)

    def activate(key):
        start.wait(timeout=10)
        try:
            return controller().activate(key, expected_revision=0, attempt_id=uuid4())
        except PublicationError:
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(activate, keys))
    assert results.count(None) == 1
    assert controller().selection().revision == 1 and controller().current() in results


def test_activation_ids_required_before_admission(scenario, stores):
    controller, *_ = scenario
    with stores[1].connect() as conn:
        before = conn.exec_driver_sql("SELECT claimed FROM audit.capacity").scalar_one()
        for operation in (controller().activate, controller().reconcile_activation):
            for invalid in (None, UUID(int=0), str(uuid4())):
                with pytest.raises(PublicationError):
                    operation(uuid4(), expected_revision=0, attempt_id=invalid)
        with pytest.raises(ValueError), stores[0].record(Kind.BUILD, attempt_id=uuid4()):
            pytest.fail("accepted caller-supplied build ownership")
        assert conn.exec_driver_sql("SELECT claimed FROM audit.capacity").scalar_one() == before


def test_same_candidate_uncertain_commits(scenario, stores, monkeypatch):
    controller, build, *_ = scenario
    key = build("a")
    attempts = (uuid4(), uuid4())
    start = Barrier(2)
    select = PostgresController._select

    def uncertain(service, *args):
        start.wait(timeout=10)
        try:
            select(service, *args)
        except PublicationError:
            pass
        raise TimeoutError()

    def activate(attempt):
        with pytest.raises(TimeoutError):
            controller().activate(key, expected_revision=0, attempt_id=attempt)

    monkeypatch.setattr(PostgresController, "_select", uncertain)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(activate, attempts))
    outcomes = {attempt: controller().reconcile_activation(
        key, expected_revision=0, attempt_id=attempt) for attempt in attempts}
    assert set(outcomes.values()) == {ActivationOutcome.CONFIRMED, ActivationOutcome.CONFLICT}
    winner, = (attempt for attempt in attempts if outcomes[attempt] is ActivationOutcome.CONFIRMED)
    with stores[1].connect() as conn:
        assert conn.execute(text("""
            SELECT event_id FROM audit.lifecycle WHERE kind='activate'
            AND publication_id=:id AND completed AND outcome='success'
        """), {"id": key}).scalar_one() == winner
    with pytest.raises(AuditUnavailable):
        controller().activate(key, expected_revision=1, attempt_id=winner)
    assert controller().selection().revision == 1


@pytest.mark.parametrize("outage", [True, False])
def test_rebuild_lookup_outcome(scenario, stores, monkeypatch, outage):
    controller, _, targets, params, _ = scenario
    key = uuid4()
    service = controller()
    if outage:
        def unavailable(*args):
            raise SQLAlchemyError("private diagnostic")

        monkeypatch.setattr(service, "_build_row", unavailable)
    with pytest.raises(PublicationError) as failure:
        service.rebuild_retired(key, params["namespace"] + "b", generate_initial_dataset(CONFIG),
                                expected_counts=COUNTS)
    assert "private" not in str(failure.value)
    assert not any(target.writes for target in targets.values())
    with stores[1].connect() as conn:
        result = conn.execute(text("""
            SELECT outcome, reason FROM audit.lifecycle
            WHERE kind='rebuild' AND previous_id=:id AND completed
        """), {"id": key}).one()
    assert result == (("failed", "database") if outage else ("denied", "publication"))


def test_storage_failure_during_verification(scenario, stores):
    controller, build, *_ = scenario
    journal, reader, _ = stores

    def interrupt(conn, cursor, sql, parameters, context, many):
        if "UPDATE publication.build SET state='verifying'" in sql:
            raise SQLAlchemyError()

    event.listen(journal.engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(BuildError) as failure:
            build("a")
    finally:
        event.remove(journal.engine, "before_cursor_execute", interrupt)
    key = failure.value.publication_id
    assert controller().publication(key).state is State.FAILED
    with reader.connect() as conn:
        assert conn.execute(text("""
            SELECT kind, outcome, reason FROM audit.lifecycle
            WHERE publication_id=:id AND completed ORDER BY kind
        """), {"id": key}).all() == [("build", "failed", "database"), ("verify", "failed", None)]


def test_pinned_reader_invalidated_by_replacement(scenario):
    controller, build, targets, params, source = scenario
    first, second = build("a"), build("b")
    active = controller().activate(first, expected_revision=0, attempt_id=uuid4())
    target = targets[active.target_id]

    @contextmanager
    def reader(generation):
        assert generation == target.identity
        yield ReaderResource(generation, target)

    target.reader = reader
    graph = PublishedGraph(source, params["namespace"], "1.0", recorder()[1])
    pin = graph.bind(clock=lambda: NOW)
    with pin.session():
        pin.check()
    with pytest.raises(AccessDenied), pin.session():
        controller().activate(second, expected_revision=1, attempt_id=uuid4())
    with pytest.raises(AccessDenied):
        pin.check()
    assert controller().publication(first).state is State.RETIRED
    assert graph.bind(clock=lambda: NOW).publication.publication_id == second
    replacement = controller().rebuild_retired(
        first, params["namespace"] + "c", generate_initial_dataset(CONFIG), expected_counts=COUNTS)
    assert replacement.publication.publication_id != first
    assert replacement.publication.valid_until == active.valid_until


def test_atomic_completion_and_lost_ack(scenario, monkeypatch):
    controller, build, *_ = scenario
    key = build("a")

    def fail(ticket, conn):
        if ticket.event.kind is Kind.ACTIVATE:
            raise AuditUnavailable()

    with monkeypatch.context() as patch:
        patch.setattr(Ticket, "complete_in", fail)
        failed = uuid4()
        with pytest.raises(AuditUnavailable):
            controller().activate(key, expected_revision=0, attempt_id=failed)
    assert controller().selection().revision == 0
    assert controller().reconcile_activation(key, expected_revision=0, attempt_id=failed) is ActivationOutcome.UNCHANGED
    service = controller()
    select = service._select

    def lost(*args):
        select(*args)
        raise TimeoutError()

    monkeypatch.setattr(service, "_select", lost)
    attempt = uuid4()
    with pytest.raises(TimeoutError):
        service.activate(key, expected_revision=0, attempt_id=attempt)
    assert controller().reconcile_activation(key, expected_revision=0, attempt_id=attempt) is ActivationOutcome.CONFIRMED
    assert controller().reconcile_activation(key, expected_revision=0, attempt_id=failed) is ActivationOutcome.CONFLICT


@pytest.mark.parametrize("committed", [True, False])
def test_selector_commit_boundary(scenario, stores, monkeypatch, committed):
    """Same exception on either side of COMMIT. Only the durable state can decide."""
    controller, build, *_ = scenario
    journal, reader, _ = stores
    key, attempt = build("a"), uuid4()
    dialect = journal.engine.dialect
    commit = dialect.do_commit
    armed = False

    def arm(conn, cursor, statement, params, context, many):
        nonlocal armed
        if statement.strip().startswith("UPDATE publication.stream SET revision"):
            armed = True

    def uncertain(connection):
        nonlocal armed
        if not armed:
            return commit(connection)
        armed = False
        if committed:
            commit(connection)
        else:
            dialect.do_rollback(connection)
        raise SQLAlchemyError("private selector diagnostic")

    with monkeypatch.context() as patch:
        patch.setattr(dialect, "do_commit", uncertain)
        event.listen(journal.engine, "after_cursor_execute", arm)
        try:
            with pytest.raises(PublicationError) as failure:
                controller().activate(key, expected_revision=0, attempt_id=attempt)
        finally:
            event.remove(journal.engine, "after_cursor_execute", arm)
    assert "private" not in str(failure.value)
    assert journal.engine.pool.checkedout() == 0
    journal.engine.dispose()
    recovered = controller()
    expected = ActivationOutcome.CONFIRMED if committed else ActivationOutcome.UNCHANGED
    assert recovered.reconcile_activation(key, expected_revision=0, attempt_id=attempt) is expected
    assert recovered.selection().revision == int(committed)
    with reader.connect() as conn:
        record = conn.execute(text("""
            SELECT completed, outcome, revision FROM audit.lifecycle
            WHERE kind='activate' AND event_id=:attempt AND publication_id=:key
        """), dict(attempt=attempt, key=key)).one()
    assert record == ((True, "success", 1) if committed else (False, "unknown", None))
    if committed:
        recovered.withdraw(expected_revision=1)
        assert recovered.reconcile_activation(
            key, expected_revision=0, attempt_id=attempt) is ActivationOutcome.CONFLICT
    else:
        recovered.activate(key, expected_revision=0, attempt_id=uuid4())
        assert recovered.reconcile_activation(
            key, expected_revision=0, attempt_id=attempt) is ActivationOutcome.CONFLICT


def lifecycle_records(reader):
    with reader.connect() as conn:
        return set(conn.exec_driver_sql(
            "SELECT event_id, publication_id, kind, completed, outcome, reason, "
            "expected_revision, revision FROM audit.lifecycle"
        ))


def test_read_only_storage_error_is_failed(scenario, stores, monkeypatch):
    # Reuse the unchanged verified candidate within the shared 256-slot
    # journal. Every fault still has its own admission and completion.
    controller, build, *_ = scenario
    key = build("a")
    service = controller()
    before = service.selection(), service.publication(key)
    recovered = {}
    for operation, lookup, locked in (
        ("activate", "_stream", False), ("activate", "_build_row", False),
        ("activate", "_stream", True), ("activate", "_build_row", True),
        ("quarantine", "_stream", False), ("quarantine", "_build_row", False),
        ("reconcile", "_stream", False),
    ):
        previous = lifecycle_records(stores[1])
        original = getattr(service, lookup)

        def unavailable(*args, **kwargs):
            if kwargs.get("lock", False) != locked:
                return original(*args, **kwargs)
            raise SQLAlchemyError("private diagnostic")

        attempt = uuid4()
        with monkeypatch.context() as patch, pytest.raises(PublicationError) as failure:
            patch.setattr(service, lookup, unavailable)
            if operation == "activate":
                service.activate(key, expected_revision=0, attempt_id=attempt)
            elif operation == "quarantine":
                service.quarantine(key, owner_event=attempt)
            else:
                service.reconcile_activation(key, expected_revision=0, attempt_id=attempt)
        assert "private" not in str(failure.value)
        after = lifecycle_records(stores[1])
        record, = after - previous
        assert record.publication_id == key
        assert record.completed and record.kind == ("activate" if operation == "activate" else "reconcile")
        assert (record.outcome, record.reason) == ("failed", "database"), (operation, lookup, locked)
        assert (service.selection(), service.publication(key)) == before
        if operation == "quarantine":
            continue
        if operation == "activate":
            assert record.event_id == attempt
        assert record.expected_revision == 0 and record.revision is None
        # Reconcile this request before moving to another ID. Also retry the
        # failed reconciliation itself once its injected outage has ended.
        recovered[operation, lookup, locked] = controller().reconcile_activation(
            key, expected_revision=0, attempt_id=attempt)
        recovery, = lifecycle_records(stores[1]) - after
        assert recovery.event_id != attempt and recovery.publication_id == key
        assert recovery.kind == "reconcile" and recovery.completed
        assert (recovery.outcome, recovery.reason) == ("success", "unchanged")
        assert recovery.expected_revision == recovery.revision == 0
        assert (service.selection(), service.publication(key)) == before
    assert recovered == {
        ("activate", "_stream", False): ActivationOutcome.UNCHANGED,
        ("activate", "_build_row", False): ActivationOutcome.UNCHANGED,
        ("activate", "_stream", True): ActivationOutcome.UNCHANGED,
        ("activate", "_build_row", True): ActivationOutcome.UNCHANGED,
        ("reconcile", "_stream", False): ActivationOutcome.UNCHANGED,
    }


def test_selector_transaction_boundary(scenario, stores, monkeypatch):
    controller, build, targets, params, _ = scenario
    service = controller()
    key = build("a")
    check_change_boundary(service, stores, monkeypatch, key, "activate")
    with monkeypatch.context() as patch:
        patch.setattr(targets[params["namespace"] + "a"], "identity", uuid4())
        check_change_boundary(service, stores, monkeypatch, key, "invalidate")
    service.activate(key, expected_revision=0, attempt_id=uuid4())
    check_change_boundary(service, stores, monkeypatch, key, "withdraw")


def test_quarantine_transaction_boundary(scenario, stores, monkeypatch):
    controller, build, *_ = scenario

    def crash(*args):
        raise SystemExit()

    with monkeypatch.context() as patch:
        patch.setattr(PostgresController, "_finish_build", crash)
        with pytest.raises(SystemExit):
            build("a")
    service = controller()
    key, owner = service.interrupted()
    check_change_boundary(service, stores, monkeypatch, key, "quarantine", owner)


def check_change_boundary(service, stores, monkeypatch, key, operation, owner=None):
    journal, reader, _ = stores
    engine = journal.engine

    before = service.selection(), service.publication(key), service.interrupted()
    # Admission and (except withdrawal) one read precede the change transaction.
    change = 2 if operation == "withdraw" else 3
    observed = {}
    for point in ("checkout", "begin", "write"):
        attempt = uuid4()
        previous = lifecycle_records(reader)
        calls = writes = 0
        target, method = (engine, "connect") if point == "checkout" else (engine.dialect, "do_begin")
        original = getattr(target, method)

        def open_transaction(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == change and point != "write":
                raise PoolTimeout("private checkout") if point == "checkout" else SQLAlchemyError("private begin")
            return original(*args, **kwargs)

        def written(conn, cursor, statement, params, context, many):
            nonlocal writes
            if statement.strip().startswith("UPDATE publication."):
                writes += 1
                raise SQLAlchemyError("private write")

        with monkeypatch.context() as patch:
            patch.setattr(target, method, open_transaction)
            event.listen(engine, "after_cursor_execute", written)
            try:
                with pytest.raises(PublicationError) as failure:
                    if operation == "withdraw":
                        service.withdraw(expected_revision=1)
                    elif operation == "quarantine":
                        service.quarantine(key, owner_event=owner)
                    else:
                        service.activate(key, expected_revision=0, attempt_id=attempt)
            finally:
                event.remove(engine, "after_cursor_execute", written)
        assert "private" not in str(failure.value)
        assert writes == int(point == "write") and engine.pool.checkedout() == 0
        assert (service.selection(), service.publication(key), service.interrupted()) == before
        record, = lifecycle_records(reader) - previous
        if operation in ("activate", "invalidate"):
            assert record.event_id == attempt and record.expected_revision == 0
        assert record.publication_id == (None if operation == "withdraw" else key)
        assert record.completed and record.kind == {
            "invalidate": "activate", "quarantine": "reconcile",
        }.get(operation, operation)
        observed[point] = (record.outcome, record.reason)
    assert observed == {
        "checkout": ("failed", "database"), "begin": ("failed", "database"),
        "write": ("unknown", "publication"),
    }, operation


def test_replacement_and_replay(scenario):
    controller, build, targets, params, source = scenario
    ns = params["namespace"]
    target = targets[ns + "a"]
    target.schema = False
    with pytest.raises(BuildError) as failure:
        build("a")
    assert failure.value.retryable and not target.writes
    key = failure.value.publication_id
    target.schema = True
    controller().replay_candidate(key, generate_initial_dataset(CONFIG),
                                  replace(SPEC, namespace=ns, target_id=ns+"a"), expected_counts=COUNTS)
    history = controller().attempts(key)
    assert len(history) == 2 and history[0].evidence is None and history[1].evidence
    original = target.identity
    target.identity = uuid4()
    with pytest.raises(PublicationError):
        controller().activate(key, expected_revision=0, attempt_id=uuid4())
    target.identity = original
    assert controller().publication(key).state is State.FAILED
    assert controller().attempts(key) == history
    assert source.current() is None


def test_validation_denial_preserves_selection(scenario, stores):
    controller, build, _, params, _ = scenario
    first, second = build("a"), build("b")
    controller().activate(first, expected_revision=0, attempt_id=uuid4())
    before = controller().selection(), controller().publication(second)
    # Share setup, never admissions. Check the missing ID before advancing time.
    for candidate in (uuid4(), second):
        if candidate == second:
            params["clock"] = lambda: SPEC.valid_until
        attempt = uuid4()
        previous = lifecycle_records(stores[1])
        with pytest.raises(PublicationError):
            controller().activate(candidate, expected_revision=1, attempt_id=attempt)
        assert (controller().selection(), controller().publication(second)) == before
        record, = lifecycle_records(stores[1]) - previous
        assert record.event_id == attempt and record.publication_id == candidate
        assert record.kind == "activate" and record.completed
        assert record.expected_revision == 1 and record.revision is None
        assert (record.outcome, record.reason) == ("denied", "publication")


def assert_open_admissions(stores, owner, stage="reserved"):
    journal, reader, _ = stores
    with journal.engine.connect() as conn:
        verify, evidence = conn.execute(text("""
            SELECT a.verify_event, v.event_id FROM ingestion.attempt a
            LEFT JOIN ingestion.verification v USING (event_id)
            WHERE a.event_id=:id AND a.stage=:stage
        """), {"id": owner, "stage": stage}).one()
        assert evidence is None
    with reader.connect() as conn:
        assert conn.execute(text("""
            SELECT outcome, completed FROM audit.lifecycle WHERE event_id IN (:owner,:verify)
        """), dict(owner=owner, verify=verify)).all() == [("unknown", False)] * 2


@pytest.mark.parametrize("statement", ["UPDATE publication.build SET state=", "UPDATE ingestion.attempt SET"])
@pytest.mark.parametrize("schema_failure", [True, False])
def test_failed_finalization_preserves_reservations(scenario, stores, statement, schema_failure):
    controller, build, targets, params, _ = scenario
    journal, _, _ = stores
    target = targets[params["namespace"] + "a"]
    if schema_failure:
        target.schema = False
    else:
        target.on_seal = lambda: target.edges.pop()

    def interrupt(conn, cursor, sql, parameters, context, many):
        if sql.strip().startswith(statement) and "SET state='verifying'" not in sql:
            raise SQLAlchemyError()

    event.listen(journal.engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(PublicationError):
            build("a")
    finally:
        event.remove(journal.engine, "before_cursor_execute", interrupt)
    key, owner = controller().interrupted()
    assert controller().attempts(key) == ()
    assert_open_admissions(stores, owner)
    if schema_failure:
        target.seal(target.identity)
    controller().quarantine(key, owner_event=owner)
    assert controller().attempts(key)[0].stage == "quarantined"


def test_reconciliation_failure_commits_both_outcomes(scenario, stores):
    controller, build, targets, params, _ = scenario
    _, reader, _ = stores
    target = targets[params["namespace"] + "a"]
    target.on_seal = lambda: target.edges.pop()
    with pytest.raises(BuildError) as failure:
        build("a")
    key = failure.value.publication_id
    assert controller().publication(key).state is State.FAILED
    with reader.connect() as conn:
        assert conn.execute(text("""
            SELECT kind, outcome, completed FROM audit.lifecycle
            WHERE publication_id=:id ORDER BY kind
        """), {"id": key}).all() == [("build", "failed", True), ("verify", "failed", True)]


def test_incomplete_audit_rolls_back_both_build_outcomes(scenario, stores, monkeypatch):
    controller, build, _, _, _ = scenario
    complete = Ticket.complete_in

    def interrupt(ticket, conn):
        if ticket.event.kind is Kind.BUILD:
            raise TimeoutError()
        complete(ticket, conn)

    monkeypatch.setattr(Ticket, "complete_in", interrupt)
    with pytest.raises(TimeoutError):
        build("a")
    key, owner = controller().interrupted()
    assert controller().publication(key).state is State.VERIFYING
    assert_open_admissions(stores, owner)


@pytest.mark.parametrize("lost_reservation_ack", [True, False])
def test_abandoned_build_excludes_competitors(scenario, stores, monkeypatch, lost_reservation_ack):
    controller, build, targets, params, _ = scenario
    reserve = PostgresController._reserve

    def crash(*args):
        if lost_reservation_ack:
            reserve(*args)
        raise SystemExit()

    with monkeypatch.context() as patch:
        patch.setattr(PostgresController, "_reserve" if lost_reservation_ack else "_finish_build", crash)
        with pytest.raises(SystemExit):
            build("a")
    with pytest.raises(BuildError):
        build("b")
    assert not targets[params["namespace"]+"b"].writes and controller().current() is None
    key, owner = controller().interrupted()
    with pytest.raises(PublicationError):
        controller().quarantine(key, owner_event=uuid4())
    target = targets[params["namespace"] + "a"]
    if lost_reservation_ack:
        assert not target.writes
        target.seal(target.identity)
    target.pending = True
    with pytest.raises(PublicationError):
        controller().quarantine(key, owner_event=owner)
    target.pending = False
    service = controller()
    stream = service._stream

    def lock_failure(conn, *, lock=False):
        if lock:
            raise SQLAlchemyError()
        return stream(conn)

    monkeypatch.setattr(service, "_stream", lock_failure)
    with pytest.raises(PublicationError):
        service.quarantine(key, owner_event=owner)
    assert controller().interrupted() == (key, owner)
    with stores[1].connect() as conn:
        assert conn.execute(text("""
            SELECT outcome, reason FROM audit.lifecycle
            WHERE kind='reconcile' AND publication_id=:id AND completed ORDER BY outcome
        """), {"id": key}).all() == [
            ("denied", "publication"), ("denied", "publication"), ("failed", "database"),
        ]
    controller().quarantine(key, owner_event=owner)
    assert controller().interrupted() is None
    assert controller().publication(key).state is State.FAILED
    assert controller().attempts(key)[0].commit_outcome == "unknown"
    assert_open_admissions(stores, owner, "quarantined")
    assert build("b") != key
