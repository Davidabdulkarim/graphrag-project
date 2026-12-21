"""Disposable PostgreSQL with the same synthetic targets as the offline controller."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from check_lifecycle import stores
from test_audit import recorder
from test_governed_ingestion import CONFIG, COUNTS, NOW, SPEC, Graph, generate_initial_dataset

from graphrag.audit import AuditEventType as Kind, AuditUnavailable
from graphrag.authorization import AccessDenied, PublishedGraph
from graphrag.governed_ingestion import ActivationOutcome, BuildError
from graphrag.persistence.lifecycle import Ticket
from graphrag.persistence.publications import PostgresController, PostgresSource
from graphrag.publication import PublicationError, PublicationState as State, ReaderResource


def test_persist_selection_for_restart(stores):
    journal, _, _ = stores
    service = PostgresController({"a": Graph()}, namespace="staff", schema_version="1.0", seed=92,
                                 lineage="demo", clock=lambda: NOW, audit=journal)
    key = service.build_candidate(generate_initial_dataset(CONFIG), SPEC,
                                  expected_counts=COUNTS).publication.publication_id
    service.activate(key, expected_revision=0)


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
    active = controller().activate(key, expected_revision=0)
    journal.engine.dispose()
    assert source.current() == controller().current() == active
    with audit.connect() as conn:
        result = conn.execute(text("""
            SELECT event_id,outcome,revision FROM audit.lifecycle WHERE kind='activate' AND publication_id=:id
        """), {"id": key}).one()
        assert result[1:] == ("success", 1)
    assert controller().reconcile_activation(
        key, expected_revision=0, attempt_id=result.event_id) is ActivationOutcome.CONFIRMED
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
        controller().activate(key, expected_revision=2)


def test_race(scenario):
    controller, build, *_ = scenario
    keys = [build("a"), build("b")]
    start = Barrier(2)

    def activate(key):
        start.wait(timeout=10)
        try:
            return controller().activate(key, expected_revision=0)
        except PublicationError:
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(activate, keys))
    assert results.count(None) == 1
    assert controller().selection().revision == 1 and controller().current() in results


def test_pinned_reader_invalidated_by_replacement(scenario):
    controller, build, targets, params, source = scenario
    first, second = build("a"), build("b")
    active = controller().activate(first, expected_revision=0)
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
        controller().activate(second, expected_revision=1)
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
        with pytest.raises(AuditUnavailable):
            controller().activate(key, expected_revision=0)
    assert controller().selection().revision == 0
    assert controller().reconcile_activation(key, expected_revision=0) is ActivationOutcome.UNCHANGED
    service = controller()
    select = service._select

    def lost(*args):
        select(*args)
        raise TimeoutError()

    monkeypatch.setattr(service, "_select", lost)
    with pytest.raises(TimeoutError):
        service.activate(key, expected_revision=0)
    assert controller().reconcile_activation(key, expected_revision=0) is ActivationOutcome.CONFIRMED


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
    assert len(controller().attempts(key)) == 2
    original = target.identity
    target.identity = uuid4()
    with pytest.raises(PublicationError):
        controller().activate(key, expected_revision=0)
    target.identity = original
    assert controller().publication(key).state is State.FAILED
    assert source.current() is None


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
    _, reader, _ = stores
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
    with reader.connect() as conn:
        assert conn.execute(text("""
            SELECT outcome FROM audit.lifecycle WHERE event_id=:id
        """), {"id": owner}).scalar_one() == "unknown"


def test_abandoned_build_excludes_competitors(scenario, monkeypatch):
    controller, build, targets, params, _ = scenario
    def crash(*args):
        raise SystemExit()

    with monkeypatch.context() as patch:
        patch.setattr(PostgresController, "_finish_build", crash)
        with pytest.raises(SystemExit):
            build("a")
    with pytest.raises(BuildError):
        build("b")
    assert not targets[params["namespace"]+"b"].writes and controller().current() is None
    key, owner = controller().interrupted()
    with pytest.raises(PublicationError):
        controller().quarantine(key, owner_event=uuid4())
    target = targets[params["namespace"] + "a"]
    target.pending = True
    with pytest.raises(PublicationError):
        controller().quarantine(key, owner_event=owner)
    target.pending = False
    controller().quarantine(key, owner_event=owner)
    assert controller().interrupted() is None
    assert controller().publication(key).state is State.FAILED
    assert controller().attempts(key)[0].commit_outcome == "unknown"
    assert build("b") != key
