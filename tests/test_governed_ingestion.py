"""Stateful offline adapter for publication, ownership and recovery tests."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from neo4j.time import Date

from graphrag.constraints import constraint_name
from graphrag.governed_ingestion import BuildError, BuildSpec, OfflineController
from graphrag.publication import PublicationError, PublicationState as State, require_publication
from graphrag.reconciliation import _properties, _snapshot
from graphrag.synthetic_data.config import EntityCounts, SyntheticDataConfig
from graphrag.synthetic_data.generator import generate_initial_dataset, initial_counts
from graphrag.synthetic_data.graph_mapping import ENTITY_ID_FIELDS
from graphrag.synthetic_data.schema import RELATIONSHIP_ENDPOINTS
from test_audit import recorder


NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
SPEC = BuildSpec(target_id="a", namespace="staff", schema_version="1.0", seed=92, lineage="demo",
                 reference_date=NOW.date(), observed_at=NOW, valid_until=NOW + timedelta(hours=1))
CONFIG = SyntheticDataConfig(
    schema_version="1.0", seed=92, reference_date=NOW.date(),
    counts=EntityCounts(employees=30, departments=5, projects=12, skills=20,
                        technologies=12, clients=8, offices=4),
)
COUNTS = initial_counts(CONFIG)


class Graph:
    """One resource generation. Store independent rows and simulate committed batches."""

    def __init__(self):
        self.identity = uuid4()
        self.closed = False
        self.active = False
        self.pending = False
        self.schema = True
        self.nodes = []
        self.edges = []
        self.writes = 0
        self.fail_at = None
        self.cleanup = False
        self.on_seal = lambda: None
        self.on_open = lambda: None

    def generation(self):
        return self.identity

    def drained(self, generation):
        return generation == self.identity and not self.active and not self.pending

    def sealed(self, generation):
        assert self.identity == generation
        return self.closed

    @contextmanager
    def writer(self, generation):
        assert self.drained(generation) and not self.closed
        self.active = True
        try:
            self.on_open()
            yield self
        finally:
            self.active = False
            if self.cleanup:
                self.pending = True
                raise RuntimeError("private cleanup")

    def seal(self, generation):
        assert self.drained(generation)
        self.closed = True
        self.on_seal()

    @contextmanager
    def verifier(self, generation):
        assert self.drained(generation) and self.closed
        yield self

    def execute_read(self, operation, *args, **kwargs):
        return operation(self, *args, **kwargs)

    def run(self, query, *, limit=None):
        if query == "SHOW CONSTRAINTS":
            return SimpleNamespace(data=lambda: [
                dict(name=constraint_name(label, key), type="UNIQUENESS",
                     labelsOrTypes=[label], properties=[key])
                for label, key in ENTITY_ID_FIELDS.items() if self.schema
            ])
        assert "LIMIT $limit" in query
        if query.startswith("MATCH (n)"):
            return iter(self.nodes[:limit])
        assert query.startswith("MATCH (s)-[r]->(t)")
        return iter(self.edges[:limit])

    def execute_write(self, callback, *args):
        assert self.active and not self.closed
        if len(args) == 2:
            query, rows = args
            label = query.split("MERGE (n:")[1].split(" ")[0]
            store = self.nodes
            batch = [dict(labels=[label], props=deepcopy(row["properties"])) for row in rows]
        else:
            _, _, rows, kind, _ = args
            source, target = RELATIONSHIP_ENDPOINTS[kind]
            store = self.edges
            batch = [dict(source=[source], start={ENTITY_ID_FIELDS[source]: row["source_id"]},
                          target=[target], end_props={ENTITY_ID_FIELDS[target]: row["target_id"]},
                          kind=kind, props=deepcopy(row["properties"])) for row in rows]
        created = 0
        for record in batch:
            if record not in store:
                store.append(record)
                created += 1
        self.writes += 1
        if self.fail_at == self.writes:
            raise OSError("private lost acknowledgement")
        return len(batch), created


def controller(targets, clock=lambda: NOW, *, audit=None):
    return OfflineController(targets, namespace="staff", schema_version="1.0", seed=92,
                             lineage="demo", clock=clock, audit=audit or recorder()[1])


@pytest.fixture
def env():
    targets = {name: Graph() for name in "abc"}
    return controller(targets), targets, generate_initial_dataset(CONFIG)


def build(service, dataset, target="a"):
    return service.build_candidate(dataset, replace(SPEC, target_id=target), expected_counts=COUNTS)


def test_typed_format_golden_record():
    record = dict(id="A", properties=dict(employee_id="A", v=Date(2025, 1, 1)))
    snapshot = _snapshot({"Employee": [record]}, {})
    assert snapshot.digest() == "9a6df0963c3b04b633b196ee6b90f3b4dbee22d507dce8b5621c962730abeb51"
    record["properties"].clear()
    assert snapshot.nodes[0][1] == b'{"employee_id":["str","A"],"v":["date","2025-01-01"]}'
    assert len({_properties({"x": x}) for x in (True, 1, 1.0, "1", "é", "e\u0301", -0.0, 0.0)}) == 8
    assert _properties({"x": date(2025, 1, 1)}) == _properties({"x": Date(2025, 1, 1)})


def test_stable_digest_and_single_private_input(env):
    service, graphs, dataset = env
    original = deepcopy(dataset)
    graphs["a"].on_open = dataset.entities.clear
    a = build(service, dataset)
    original.entities.reverse()
    original.relationships.reverse()
    b = service.build_candidate(original, replace(SPEC, target_id="b"), expected_counts=COUNTS, batch_size=3)
    assert a.evidence.input_sha256 == b.evidence.input_sha256
    assert a.evidence.nodes == len(original.entities)
    assert b.evidence.relationships == len(original.relationships)
    original.relationships[0].revision += 1
    assert build(service, original, "c").evidence.input_sha256 != a.evidence.input_sha256


def test_publish_withdraw_and_rebuild(env):
    service, graphs, dataset = env
    a = build(service, dataset)
    assert service.current() is None and a.publication.state is State.VERIFIED
    p1 = service.activate(a.publication.publication_id, expected_revision=0)
    assert service.current() == p1
    b = build(service, dataset, "b")
    assert service.current() == p1
    p2 = service.activate(b.publication.publication_id, expected_revision=1)
    assert service.publication(p1.publication_id).state is State.RETIRED
    with pytest.raises(PublicationError):
        service.activate(p1.publication_id, expected_revision=2)
    saved = graphs["a"].writes
    with pytest.raises(BuildError):
        service.rebuild_retired(p1.publication_id, "a", dataset, expected_counts=COUNTS)
    changed = deepcopy(dataset)
    changed.relationships[0].revision += 1
    with pytest.raises(BuildError):
        service.rebuild_retired(p1.publication_id, "c", changed, expected_counts=COUNTS)
    c = service.rebuild_retired(p1.publication_id, "c", dataset, expected_counts=COUNTS)
    service.withdraw(expected_revision=2)
    assert service.publication(p2.publication_id).state is State.RETIRED
    assert service.current() is None
    with pytest.raises(PublicationError):
        service.activate(c.publication.publication_id, expected_revision=0)
    p3 = service.activate(c.publication.publication_id, expected_revision=3)
    assert p3.publication_id != p1.publication_id and graphs["a"].writes == saved
    assert p3.valid_until == p1.valid_until and p3.input_sha256 == p1.input_sha256
    with pytest.raises(PublicationError):
        require_publication(service, namespace="staff", schema_version="1.0", clock=lambda: NOW, pinned=p1)


@pytest.mark.parametrize("changes", [
    {"namespace": "other"}, {"seed": 93}, {"schema_version": "2"}, {"lineage": "other"},
    {"observed_at": NOW + timedelta(seconds=1)}, {"valid_until": NOW}, {"target_id": "missing"},
])
def test_reject_incompatible_input(env, changes):
    service, graphs, dataset = env
    with pytest.raises(BuildError):
        service.build_candidate(dataset, replace(SPEC, **changes), expected_counts=COUNTS)
    assert not graphs["a"].writes


@pytest.mark.parametrize("counts", [{}, {"employees": 1}, {**COUNTS, "offices": True}, None])
def test_requires_complete_expected_counts(env, counts):
    service, graphs, dataset = env
    with pytest.raises(BuildError):
        service.build_candidate(dataset, SPEC, expected_counts=counts)
    assert not graphs["a"].writes


@pytest.mark.parametrize("index", [1, 3, 8, 10])
def test_lost_batch_ack_replay_and_accounting(env, index):
    service, graphs, dataset = env
    graph = graphs["a"]
    graph.fail_at = index
    with pytest.raises(BuildError) as error:
        build(service, dataset)
    failure = error.value
    key = failure.publication_id
    assert failure.retryable and failure.ingestion.commit_outcome == "unknown"
    assert failure.ingestion.__cause__ is None and failure.__context__ is None
    assert service.publication(key).state is State.FAILED
    assert service.current() is None
    if index == 1:
        assert failure.confirmed.nodes_processed == 0
    if index >= 8:
        assert failure.confirmed.nodes_processed == len(dataset.entities)
    for spec in (replace(SPEC, target_id="b"), replace(SPEC, valid_until=NOW + timedelta(days=1)),
                 replace(SPEC, observed_at=NOW - timedelta(seconds=1))):
        with pytest.raises(BuildError):
            service.replay_candidate(key, dataset, spec, expected_counts=COUNTS)
    wrong = deepcopy(dataset)
    wrong.relationships[0].revision += 1
    with pytest.raises(BuildError):
        service.replay_candidate(key, wrong, SPEC, expected_counts=COUNTS)
    assert graph.writes == index
    result = service.replay_candidate(key, dataset, SPEC, expected_counts=COUNTS, batch_size=5)
    assert result.publication.state is State.VERIFIED
    assert result.summary.nodes_created < result.summary.nodes_processed == len(dataset.entities)
    first, second = service.attempts(key)
    assert first.confirmed == failure.confirmed and first.commit_outcome == "unknown"
    assert second.confirmed == result.summary and second.evidence == result.evidence
    with pytest.raises(BuildError):
        service.replay_candidate(key, dataset, SPEC, expected_counts=COUNTS)


@pytest.mark.parametrize("change", [
    lambda g: g.nodes.pop(), lambda g: g.edges.pop(),
    lambda g: g.nodes.append(g.nodes[0]), lambda g: g.edges.append(g.edges[0]),
    lambda g: g.nodes[0]["labels"].append("Other"),
    lambda g: g.nodes[0]["props"].update(extra="unexpected"),
    lambda g: g.nodes[0]["props"].pop("first_name"),
    lambda g: g.edges[0]["props"].update(revision=True),
    lambda g: g.edges[0]["props"].update(revision=1.0),
    lambda g: g.edges[0].update(kind="OTHER"),
    lambda g: g.edges[0].update(start=g.edges[0]["end_props"], source=g.edges[0]["target"],
                                target=g.edges[0]["source"], end_props=g.edges[0]["start"]),
    lambda g: g.edges[0].update(start={"employee_id": "unknown"}),
    lambda g: g.nodes.__setitem__(1, g.nodes[0]),
    lambda g: g.edges.__setitem__(1, g.edges[0]),
    lambda g: setattr(g, "schema", False),
])
def test_reconciliation_failure_preserves_active(env, change):
    service, graphs, dataset = env
    current = service.activate(build(service, dataset).publication.publication_id, expected_revision=0)
    graph = graphs["b"]
    graph.on_seal = lambda: change(graph)
    with pytest.raises(BuildError) as error:
        build(service, dataset, "b")
    assert error.value.stage == "verification" and not error.value.retryable
    assert error.value.confirmed.nodes_processed == len(dataset.entities)
    assert service.current() == current and service.selection().revision == 1
    with pytest.raises(PublicationError):
        service.activate(error.value.publication_id, expected_revision=1)

def test_physical_aliases_rejected():
    graph = Graph()
    alias = Graph()
    alias.identity = graph.identity
    with pytest.raises(PublicationError):
        controller({"a": graph, "b": alias})


@pytest.mark.parametrize("event", ["generation", "unseal", "late_writer", "unavailable"])
def test_activation_rechecks_continuity_and_invalidates_evidence(env, event):
    service, graphs, dataset = env
    graph = graphs["a"]
    pub = build(service, dataset).publication
    original = graph.identity
    if event == "generation":
        graph.identity = uuid4()
    elif event == "unseal":
        graph.closed = False
    elif event == "late_writer":
        graph.pending = True
    else:
        graph.generation = lambda: (_ for _ in ()).throw(RuntimeError("private endpoint"))
    with pytest.raises(PublicationError) as error:
        service.activate(pub.publication_id, expected_revision=0)
    assert error.value.__context__ is None
    graph.identity, graph.closed, graph.pending = original, True, False
    graph.generation = lambda: original
    assert service.publication(pub.publication_id).state is State.FAILED
    with pytest.raises(PublicationError):
        service.activate(pub.publication_id, expected_revision=0)
    assert service.current() is None


def test_selection_lookup_is_read_only_on_binding_failure(env):
    service, graphs, dataset = env
    service.activate(build(service, dataset).publication.publication_id, expected_revision=0)
    selection = service.selection()
    graphs["a"].identity = uuid4()
    with pytest.raises(PublicationError):
        service.current()
    assert service.selection() == selection


@pytest.mark.parametrize("fault", ["active", "generation", "dirty", "cleanup", "pending", "seal", "double"])
def test_uncertain_target_never_reusable(env, fault):
    service, graphs, dataset = env
    graph = graphs["a"]
    if fault == "active":
        graph.active = True
    elif fault == "generation":
        graph.identity = uuid4()
    elif fault == "dirty":
        graph.nodes.append({"labels": ["Other"], "props": {}})
    elif fault == "cleanup":
        graph.cleanup = True
    elif fault == "double":
        graph.cleanup, graph.fail_at = True, 2
    elif fault == "pending":
        graph.on_open = lambda: setattr(graph, "pending", True)
    elif fault == "seal":
        graph.on_seal = lambda: setattr(graph, "closed", False)
    with pytest.raises(BuildError) as error:
        build(service, dataset)
    failure = error.value
    if fault in ("dirty", "active", "generation"):
        assert not graph.writes
    if fault == "cleanup":
        assert failure.confirmed.nodes_processed == len(dataset.entities)
    if fault == "double":
        assert failure.confirmed.nodes_processed > 0
        assert failure.ingestion.commit_outcome == "unknown"
    assert failure.__context__ is None and not failure.retryable
    assert service.publication(failure.publication_id).state is State.FAILED
    with pytest.raises(BuildError):
        service.replay_candidate(failure.publication_id, dataset, SPEC, expected_counts=COUNTS)


def test_failed_schema_does_not_authorize_reuse_of_existing_data(env):
    service, graphs, dataset = env
    graph = graphs["a"]
    build(service, dataset, "b")
    graph.nodes.append(graphs["b"].nodes[0])
    graph.schema = False
    with pytest.raises(BuildError) as error:
        build(service, dataset)
    assert error.value.retryable
    graph.schema = True
    with pytest.raises(BuildError) as retry:
        service.replay_candidate(error.value.publication_id, dataset, SPEC, expected_counts=COUNTS)
    assert retry.value.stage == "contents" and not graph.writes


def test_corrupt_partial_candidate_never_repaired(env):
    service, graphs, dataset = env
    graph = graphs["a"]
    graph.fail_at = 1
    with pytest.raises(BuildError) as error:
        build(service, dataset)
    graph.nodes[0]["props"]["first_name"] = "unexpected"
    with pytest.raises(BuildError) as retry:
        service.replay_candidate(error.value.publication_id, dataset, SPEC, expected_counts=COUNTS)
    assert graph.writes == 1 and not retry.value.retryable


def test_no_takeover_while_writer_active(env):
    service, graphs, dataset = env
    entered, finish = Event(), Event()

    def hold():
        entered.set()
        assert finish.wait(5)

    graphs["a"].on_open = hold
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(build, service, dataset)
        try:
            assert entered.wait(5)
            assert service.current() is None
            for name in ("a", "b"):
                with pytest.raises(BuildError) as error:
                    build(service, dataset, name)
                assert error.value.stage == "reservation"
        finally:
            finish.set()
        assert future.result().publication.state is State.VERIFIED


def test_activation_race_and_lost_acknowledgement(env):
    from graphrag.governed_ingestion import ActivationOutcome

    service, _, dataset = env
    ids = [build(service, dataset, name).publication.publication_id for name in "ab"]
    assert service.reconcile_activation(ids[0], expected_revision=0) is ActivationOutcome.UNCHANGED

    def activate(key):
        try:
            service.activate(key, expected_revision=0)
            raise TimeoutError("simulated acknowledgement loss")
        except PublicationError:
            return False
        except TimeoutError:
            return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(activate, ids)) == [False, True]
    for key in ids:
        outcome = service.reconcile_activation(key, expected_revision=0)
        if service.current().publication_id == key:
            assert outcome is ActivationOutcome.CONFIRMED
        else:
            assert outcome is ActivationOutcome.CONFLICT
    assert service.selection().revision == 1


@pytest.mark.parametrize("expire_at", ["verification", "activation", "rollback"])
def test_expiry_never_extended(env, expire_at):
    _, targets, dataset = env
    time = [NOW]
    service = controller(targets, lambda: time[0])
    if expire_at == "verification":
        def expire():
            time[0] = SPEC.valid_until

        targets["a"].on_seal = expire
        with pytest.raises(BuildError):
            build(service, dataset)
    else:
        key = build(service, dataset).publication.publication_id
        if expire_at == "activation":
            time[0] = SPEC.valid_until
            with pytest.raises(PublicationError):
                service.activate(key, expected_revision=0)
        else:
            service.activate(key, expected_revision=0)
            service.withdraw(expected_revision=1)
            time[0] = SPEC.valid_until
            with pytest.raises(BuildError):
                service.rebuild_retired(key, "b", dataset, expected_counts=COUNTS)
    assert service.current() is None



def test_generation_change_while_opening_stops_before_writing(env):
    service, graphs, dataset = env
    graph = graphs["a"]
    graph.on_open = lambda: setattr(graph, "identity", uuid4())
    with pytest.raises(BuildError) as error:
        build(service, dataset)
    assert not graph.writes and not error.value.retryable


@pytest.mark.parametrize("suppress", [False, True])
def test_schema_failure_with_unreliable_writer_exit_is_quarantined(env, suppress):
    service, graphs, dataset = env
    graph = graphs["a"]
    graph.schema = False
    writer = graph.writer

    @contextmanager
    def broken_exit(generation):
        try:
            with writer(generation) as session:
                yield session
        except Exception:
            if not suppress:
                raise RuntimeError("private cleanup")

    graph.writer = broken_exit
    with pytest.raises(BuildError) as error:
        build(service, dataset)
    failure = error.value
    assert graph.drained(graph.identity) and not graph.closed and not graph.writes
    assert failure.stage == "cleanup" and not failure.retryable
    assert service.attempts(failure.publication_id)[0].stage == "cleanup"
    graph.writer, graph.schema = writer, True
    with pytest.raises(BuildError):
        service.replay_candidate(failure.publication_id, dataset, SPEC, expected_counts=COUNTS)


def test_replay_schema_failure_on_empty_target(env):
    service, graphs, dataset = env
    graph = graphs["a"]
    graph.schema = False
    with pytest.raises(BuildError) as error:
        build(service, dataset)
    assert not graph.writes
    graph.schema = True
    key = error.value.publication_id
    verified = service.replay_candidate(key, dataset, SPEC, expected_counts=COUNTS)
    assert verified.publication.publication_id == key
    assert [a.stage for a in service.attempts(key)] == ["schema", "verified"]


def test_pending_after_unknown_commit_never_qualifies_for_replay(env):
    service, graphs, dataset = env
    graph = graphs["a"]
    graph.fail_at = 2
    graph.on_open = lambda: setattr(graph, "pending", True)
    with pytest.raises(BuildError) as error:
        build(service, dataset)
    assert error.value.ingestion.commit_outcome == "unknown"
    assert not error.value.retryable
    graph.pending = False
    with pytest.raises(BuildError):
        service.replay_candidate(error.value.publication_id, dataset, SPEC, expected_counts=COUNTS)
    assert graph.writes == 2


def test_interrupted_writer_is_quarantined_and_other_target_can_build(env):
    service, graphs, dataset = env

    def interrupt():
        raise KeyboardInterrupt

    graphs["a"].on_open = interrupt
    with pytest.raises(KeyboardInterrupt):
        build(service, dataset)
    with pytest.raises(BuildError):
        build(service, dataset)
    assert build(service, dataset, "b").publication.state is State.VERIFIED


def test_control_state_does_not_make_expired_graph_eligible(env):
    service, _, dataset = env
    service.activate(build(service, dataset).publication.publication_id, expected_revision=0)
    with pytest.raises(PublicationError):
        require_publication(service, namespace="staff", schema_version="1.0", clock=lambda: SPEC.valid_until)
    assert service.selection().revision == 1
