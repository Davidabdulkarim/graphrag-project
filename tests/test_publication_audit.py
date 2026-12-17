"""Controller audit under capacity, reconciliation, replay and acknowledgement failure."""

import pytest

from graphrag.audit import AuditEventType as Kind, AuditOutcome as Outcome, AuditReason as Reason, AuditUnavailable
from graphrag.governed_ingestion import ActivationOutcome, BuildError
from graphrag.publication import PublicationError, PublicationState
from graphrag.synthetic_data.generator import generate_initial_dataset
from test_audit import recorder
from test_governed_ingestion import CONFIG, COUNTS, SPEC, Graph, build, controller


@pytest.fixture
def dataset():
    return generate_initial_dataset(CONFIG)


def test_capacity_before_first_write(dataset):
    journal, audit = recorder(1)
    target = Graph()
    service = controller({"a": target}, audit=audit)
    with pytest.raises(AuditUnavailable):
        build(service, dataset)
    assert target.writes == 0 and not target.active
    assert journal.snapshot()[0].reason == Reason.CAPACITY


def test_saturation_blocks_activation_but_preserves_withdrawal_and_reconciliation(dataset):
    journal, audit = recorder(5)
    service = controller({"a": Graph(), "b": Graph()}, audit=audit)
    first = service.activate(build(service, dataset).publication.publication_id, expected_revision=0)
    second = build(service, dataset, "b").publication.publication_id
    before = journal.snapshot()
    with pytest.raises(AuditUnavailable):
        service.activate(second, expected_revision=1)
    assert service.current() == first and service.selection().revision == 1
    assert journal.snapshot() == before and journal.lost == 1
    assert service.reconcile_activation(first.publication_id, expected_revision=0) == ActivationOutcome.CONFIRMED
    service.withdraw(expected_revision=1)
    assert service.current() is None and service.selection().revision == 2
    assert journal.lost == 3 and journal.snapshot() == before


def test_lost_activation_response_never_claims_rollback(dataset, monkeypatch):
    journal, audit = recorder()
    service = controller({"a": Graph()}, audit=audit)
    key = build(service, dataset).publication.publication_id
    select = service._select

    def lost(active):
        select(active)
        raise TimeoutError("private diagnostic")

    monkeypatch.setattr(service, "_select", lost)
    with pytest.raises(TimeoutError):
        service.activate(key, expected_revision=0)
    assert service.current().publication_id == key
    assert service.reconcile_activation(key, expected_revision=0) == ActivationOutcome.CONFIRMED
    activation, resolution = journal.snapshot()[-2:]
    assert activation.kind == Kind.ACTIVATE and activation.outcome == Outcome.UNKNOWN
    assert activation.publication_id == resolution.publication_id == key
    assert resolution.revision == 1 and resolution.reason == Reason.CONFIRMED


def test_replay_and_rebuild_correlate_distinct_attempts(dataset):
    journal, audit = recorder()
    target = Graph()
    target.fail_at = 1
    service = controller({"a": target, "b": Graph()}, audit=audit)
    with pytest.raises(BuildError) as failure:
        build(service, dataset)
    key = failure.value.publication_id
    verify, attempt = journal.snapshot()
    assert attempt.publication_id == verify.publication_id == key
    assert verify.outcome == Outcome.CANCELLED
    assert attempt.reason == Reason.DATABASE and attempt.outcome == Outcome.FAILED
    service.replay_candidate(key, dataset, SPEC, expected_counts=COUNTS)
    service.activate(key, expected_revision=0)
    service.withdraw(expected_revision=1)
    fresh = service.rebuild_retired(key, "b", dataset, expected_counts=COUNTS)
    verify, replay, activation, withdrawal, reverify, rebuild = journal.snapshot()[2:]
    assert all(event.outcome == Outcome.SUCCESS for event in journal.snapshot()[2:])
    assert replay.kind == Kind.REPLAY and replay.event_id != attempt.event_id
    assert verify.publication_id == replay.publication_id == withdrawal.publication_id == key
    assert activation.revision == withdrawal.expected_revision == 1 and withdrawal.revision == 2
    assert rebuild.previous_id == key and rebuild.kind == Kind.REBUILD
    assert reverify.publication_id == rebuild.publication_id == fresh.publication.publication_id != key


def test_failed_reconciliation_cannot_be_activated(dataset):
    journal, audit = recorder()
    target = Graph()
    target.on_seal = lambda: target.edges.pop()
    service = controller({"a": target}, audit=audit)
    with pytest.raises(BuildError) as failure:
        build(service, dataset)
    key = failure.value.publication_id
    assert service.publication(key).state == PublicationState.FAILED
    with pytest.raises(PublicationError):
        service.activate(key, expected_revision=0)
    assert [event.outcome for event in journal.snapshot()] == [Outcome.FAILED, Outcome.FAILED, Outcome.DENIED]
