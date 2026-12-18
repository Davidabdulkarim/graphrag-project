"""Cross-boundary tests for pinned enterprise reads. No network resources."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import copy, deepcopy
from dataclasses import replace
from datetime import timedelta
from threading import Event
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest

from graphrag import graph_retriever as g
from graphrag.authorization import AccessDenied, AuthorizedGraphRetriever, PublishedGraph
from graphrag.conversation import ConversationError
from graphrag.governance import GovernedExchange, OfflineScript
from graphrag.governed_ingestion import ActivationOutcome, BuildError, OfflineController
from graphrag.publication import PublicationState, ReaderResource
from graphrag.qa_evidence import EvidenceProjectionError, prepare_evidence
from graphrag.synthetic_data.generator import generate_initial_dataset
from graphrag.synthetic_data.schema import Skill
from integration.publication_fixture import TestSource
from test_authorization import COLLAB, END, NOW, Op, graph_session, setup_authority
from test_enterprise_conversation import APPROVAL, C, DEST, EMP, PROJECT, environment, script, unexpected
from test_governed_ingestion import CONFIG, COUNTS, SPEC, Graph
from test_audit import recorder


@pytest.fixture
def access():
    session, tx = graph_session()
    context, facts = setup_authority()
    authority = Mock()
    authority.snapshot.return_value = facts
    source = TestSource(session, NOW)
    return source, tx, dict(context=context, source=authority, purpose=COLLAB)


def test_failed_selector_check_cannot_resume_same_question_after_recovery(access):
    source, tx, options = access
    binding = source.graph.bind(clock=lambda: NOW)
    retained = copy(binding)
    current = source.current
    source.current = Mock(side_effect=OSError("private selector"))
    with pytest.raises(AccessDenied):
        binding.check()
    source.current = current
    with pytest.raises(AccessDenied):
        retained.check()
    with pytest.raises(AccessDenied):
        with binding.session():
            pytest.fail("A failed question resumed after an outage")
    tx.run.assert_not_called()
    with source.graph.bind(clock=lambda: NOW).session() as session:
        assert AuthorizedGraphRetriever(session, **options).get_employee_skills("Alice").value.skills


def test_no_raw_or_closed_session(access):
    source, tx, options = access
    with pytest.raises(AccessDenied):
        AuthorizedGraphRetriever(source.session, **options)
    tx.run.assert_not_called()
    with source.graph.bind(clock=lambda: NOW).session() as session:
        with pytest.raises(TypeError):
            copy(session)
        api = AuthorizedGraphRetriever(session, **options)
    tx.run.reset_mock()
    with pytest.raises(AccessDenied):
        api.get_employee_skills("Alice")
    tx.run.assert_not_called()


@pytest.mark.parametrize("event", ["missing", "malformed", "outage", "retired", "future", "expired",
                                   "schema", "namespace", "generation"])
def test_failed_selection_prevents_graph_access(access, event):
    source, tx, _ = access
    if event == "missing":
        source.active = None
    elif event == "malformed":
        source.active = {}
    elif event == "outage":
        source.current = Mock(side_effect=RuntimeError("private selector"))
    elif event == "retired":
        source.active = replace(source.active, state=PublicationState.RETIRED)
    elif event == "future":
        source.active = replace(source.active, published_at=END)
    elif event == "generation":
        source.generation = UUID(int=0)
    elif event in ("schema", "namespace"):
        source.graph = replace(source.graph, **{"schema_version" if event == "schema" else event: "different"})
    with pytest.raises(AccessDenied) as err:
        source.graph.bind(clock=lambda: source.active.valid_until if event == "expired" else NOW)
    assert err.value.__context__ is None
    tx.run.assert_not_called()


@pytest.mark.parametrize("event", ["generation", "replacement", "metadata", "withdrawal", "wrong_resource",
                                   "setup_error", "suppressed"])
def test_session_acquisition_rechecks_pin(access, event):
    source, tx, _ = access
    binding = source.graph.bind(clock=lambda: NOW)

    @contextmanager
    def open_reader(publication, generation):
        if event == "generation":
            source.generation = uuid4()
        elif event == "replacement":
            source.active = replace(publication, publication_id=uuid4())
        elif event == "metadata":
            source.active = replace(publication, input_sha256="cc" * 32)
        elif event == "withdrawal":
            source.active = None
        elif event == "setup_error":
            raise OSError("private setup")
        if event == "suppressed":
            try:
                yield None
            except AccessDenied:
                return
        else:
            yield ReaderResource(uuid4() if event == "wrong_resource" else generation, source.session)

    source.open_reader = open_reader
    with pytest.raises(AccessDenied):
        with binding.session():
            pytest.fail("Unsafe session escaped")
    with pytest.raises(AccessDenied):
        binding.check()
    tx.run.assert_not_called()


def test_namespace_mismatch_before_business_query(access):
    source, tx, options = access
    authority = options["source"]
    authority.snapshot.return_value = replace(authority.snapshot.return_value, namespace="other")
    with source.graph.bind(clock=lambda: NOW).session() as session:
        api = AuthorizedGraphRetriever(session, **options)
        tx.run.reset_mock()
        with pytest.raises(AccessDenied):
            api.get_employee_skills("Alice")
        tx.run.assert_not_called()


@pytest.mark.parametrize("phase", ["schema", "authority", "transaction", "completion", "retry", "classification"])
def test_change_during_read_is_terminal(access, phase):
    source, tx, options = access
    original = tx.run.side_effect
    authority = options["source"]

    def change():
        source.active = replace(source.active, publication_id=uuid4())

    def run(query, **params):
        if (phase == "schema" and query == "SHOW CONSTRAINTS"
                or phase == "transaction" and query != "SHOW CONSTRAINTS"):
            change()
        return original(query, **params)

    def complete(callback):
        result = callback(tx)
        change()
        return callback(tx) if phase == "retry" else result

    def snapshot(*args):
        change()
        return authority.snapshot.return_value

    def classify(text):
        if phase == "classification":
            change()
        return C.INTERNAL

    tx.run.side_effect = run
    classifier = Mock(side_effect=classify)
    with pytest.raises(AccessDenied):
        with source.graph.bind(clock=lambda: NOW).session() as session:
            api = AuthorizedGraphRetriever(session, classify=classifier, **options)
            if phase == "authority":
                authority.snapshot.side_effect = snapshot
            if phase in ("retry", "completion"):
                source.session.execute_read.side_effect = complete
            api.get_project_context("Atlas")
            pytest.fail("Published data escaped before the closing session check")
    if phase == "schema":
        authority.snapshot.assert_not_called()
    else:
        assert authority.snapshot.call_count == 1
    if phase in ("schema", "authority"):
        assert [c.args[0] for c in tx.run.call_args_list] == ["SHOW CONSTRAINTS"]
    assert classifier.call_count == int(phase == "classification")


@pytest.mark.parametrize("earliest", ["principal", "authority", "publication"])
def test_deadline_and_private_provenance(access, earliest):
    source, _, options = access
    deadline = NOW + timedelta(minutes=5)
    context, authority = options["context"], options["source"]
    if earliest == "principal":
        options["context"] = replace(context, principal=replace(context.principal, valid_until=deadline))
    if earliest == "authority":
        authority.snapshot.return_value = replace(authority.snapshot.return_value, valid_until=deadline)
    if earliest == "publication":
        source.active = replace(source.active, valid_until=deadline)
    with source.graph.bind(clock=lambda: NOW).session() as session:
        api = AuthorizedGraphRetriever(session, **options)
        result = api.get_employee_skills("Alice")
        origin = result.provenance
        assert origin.publication_id == source.active.publication_id
        assert origin.valid_until == deadline
        prepared = prepare_evidence(result)
        for secret in (str(origin.publication_id), str(source.generation), source.active.target_id,
                       source.active.input_sha256, "publication_id", "valid_until", "namespace"):
            assert secret.encode() not in prepared._candidate_pool
        object.__setattr__(origin, "publication_id", UUID(int=0))
        with pytest.raises(EvidenceProjectionError):
            prepare_evidence(result)


def test_expiry_after_slow_authority_lookup(access):
    source, tx, options = access
    now = [NOW]
    source.active = replace(source.active, valid_until=NOW + timedelta(seconds=1))
    authority = options["source"]

    def expire(*args):
        now[0] = source.active.valid_until
        return authority.snapshot.return_value

    authority.snapshot.side_effect = expire
    with pytest.raises(AccessDenied):
        with source.graph.bind(clock=lambda: now[0]).session() as session:
            api = AuthorizedGraphRetriever(session, **options)
            api.get_employee_skills("Alice")
            pytest.fail("Expired data escaped")
    assert [c.args[0] for c in tx.run.call_args_list] == ["SHOW CONSTRAINTS"]


@pytest.mark.parametrize("interrupt", [False, True])
def test_cleanup_failure_is_sanitized_and_preserves_interrupt(access, interrupt):
    source, _, _ = access

    @contextmanager
    def broken(publication, generation):
        try:
            yield ReaderResource(generation, source.session)
        finally:
            raise OSError("secret")

    source.open_reader = broken
    with pytest.raises(KeyboardInterrupt if interrupt else AccessDenied) as error:
        with source.graph.bind(clock=lambda: NOW).session():
            if interrupt:
                raise KeyboardInterrupt
    assert "secret" not in str(error.value)


def test_failed_initial_binding_clears_focus_without_charging():
    chat, _, _, tx, _ = environment()
    plan = script(Op.SKILLS, EMP)
    chat.ask(f"Skills of {EMP}?", unexpected, script=plan)
    assert chat._state.focus
    graph = chat._dependencies[0]
    graph.source.current = Mock(side_effect=RuntimeError("private endpoint"))
    tx.run.reset_mock()
    with pytest.raises(ConversationError) as error:
        chat.ask("For the same employee, show skills.", unexpected, script=plan)
    assert "private" not in str(error.value)
    assert chat.remaining_requests == 18 and chat._state.focus is None
    tx.run.assert_not_called()


@pytest.mark.parametrize("phase", ["clarification", "approval", "submission", "terminal"])
def test_mid_question_change_prevents_delivery(phase):
    def withdraw():
        chat._dependencies[0].source.active = None

    def clarify(prompt):
        withdraw()
        return f"Context of {PROJECT}?"

    def approve(*args):
        if phase == "approval":
            withdraw()
        return APPROVAL

    def classify(text):
        if phase == "terminal" and "submit_answer" in text:
            withdraw()
        return C.INTERNAL

    chat, _, authority, _, _ = environment(classify=classify, approval=approve)
    if phase == "submission":
        def change(context, request):
            if request.operation == Op.CONTEXT:
                withdraw()
            return authority.snapshot.return_value
        authority.snapshot.side_effect = change
    with pytest.raises(ConversationError):
        chat.ask("?" if phase == "clarification" else f"Context of {PROJECT}?", clarify,
                 script=script(Op.CONTEXT, PROJECT, DEST))
    assert chat.remaining_requests == {"clarification": 20, "approval": 20, "submission": 19, "terminal": 18}[phase]
    assert chat._state.focus is None


@pytest.mark.parametrize("failure", ["wrong_id", "expired", "missing", "different_request"])
def test_mixed_or_expired_provenance_rejected(monkeypatch, failure):
    chat, *_ = environment()
    get = AuthorizedGraphRetriever.get_employee_skills

    def corrupt(api, key):
        result = get(api, key)
        origin = result.provenance
        if failure == "wrong_id":
            origin = replace(origin, publication_id=uuid4())
        elif failure == "expired":
            origin = replace(origin, valid_until=NOW)
        elif failure == "different_request":
            origin = replace(origin, request=replace(origin.request, operation=Op.RESOLVE))
        else:
            origin = None
        return replace(result, provenance=origin)

    monkeypatch.setattr(AuthorizedGraphRetriever, "get_employee_skills", corrupt)
    with pytest.raises(ConversationError):
        chat.ask(f"Skills of {EMP}?", unexpected, script=script(Op.SKILLS, EMP))
    assert chat.remaining_requests == 19 and not chat._state.focus


def test_new_question_reauthorizes_compatible_focus():
    chat, _, authority, _, _ = environment()
    source = chat._dependencies[0].source
    plan = script(Op.SKILLS, EMP)
    chat.ask(f"Skills of {EMP}?", unexpected, script=plan)
    prior = chat._state.focus
    source.active = replace(source.active, publication_id=uuid4(), target_id="next")
    source.generation = uuid4()
    authority.snapshot.reset_mock()
    assert "sql" in chat.ask("For the same employee, show skills.", unexpected, script=plan)
    assert chat._state.focus.publication_id != prior.publication_id
    assert authority.snapshot.call_args_list[0].args[1].operation is Op.RESOLVE
    assert authority.snapshot.call_args_list[0].args[1].identifier == EMP


def test_new_publication_cannot_refresh_an_expired_mandate():
    now = NOW
    chat, _, authority, tx, _ = environment(clock=lambda: now)
    source = chat._dependencies[0].source
    plan = script(Op.SKILLS, EMP)
    deadline = NOW + timedelta(minutes=5)
    authority.snapshot.return_value = replace(authority.snapshot.return_value, valid_until=deadline)
    chat.ask(f"Skills of {EMP}?", unexpected, script=plan)
    now = deadline
    source.active = replace(source.active, publication_id=uuid4(), target_id="next", published_at=now)
    source.generation = uuid4()
    tx.run.reset_mock()
    with pytest.raises(ConversationError):
        chat.ask("For the same employee, show skills.", unexpected, script=plan)
    assert chat._state.focus is None and chat.remaining_requests == 18
    assert [call.args[0] for call in tx.run.call_args_list] == ["SHOW CONSTRAINTS"]


def stream_spec(key):
    return replace(SPEC, target_id=key, namespace="synthetic", reference_date=NOW.date(),
                   observed_at=NOW, valid_until=END)


def rename_skills(dataset, version):
    # Keep every business identity and relationship stable across source revisions.
    for entity in dataset.entities:
        if isinstance(entity, Skill):
            entity.name = f"{version} {entity.skill_id}"


@pytest.fixture
def stream():
    opened = []

    class Target(Graph):
        def placement(self, kind, fields):
            for edge in self.edges:
                if edge["kind"] != kind or edge["start"]["employee_id"] != EMP:
                    continue
                (field, key), = edge["end_props"].items()
                (props,) = (n["props"] for n in self.nodes
                            if n["labels"] == edge["target"] and n["props"][field] == key)
                yield dict(endpoint=dict(id=key, token=key, labels=edge["target"], matches=1,
                                         **{name: props[name] for name in fields}), edge_count=1)

        def skill_rows(self):
            skills = {n["props"]["skill_id"]: n["props"] for n in self.nodes if n["labels"] == ["Skill"]}
            for edge in self.edges:
                if edge["kind"] == "HAS_SKILL" and edge["start"]["employee_id"] == EMP:
                    key = edge["end_props"]["skill_id"]
                    skill = skills[key]
                    yield dict(endpoint=dict(id=key, token=key, labels=["Skill"], matches=1,
                                             name=skill["name"], category=skill["category"]),
                               edge_count=1, **edge["props"])

        @contextmanager
        def reader(self, generation):
            assert self.sealed(generation) and self.drained(generation)
            opened.append(generation)
            # Only the fixed employee, skill and placement queries use committed rows here.
            session, tx = graph_session()

            def execute(query, **params):
                if query == "SHOW CONSTRAINTS":
                    return self.run(query)
                if query == g._EMPLOYEE_ANCHOR:
                    assert params["id"] == EMP
                    props = next(n["props"] for n in self.nodes if n["props"].get("employee_id") == EMP)
                    return iter([dict(node=dict(id=EMP, token=EMP, labels=["Employee"], **props))])
                assert params["token"] == EMP
                if query == g._EMPLOYEE_DEPARTMENT:
                    return self.placement("WORKS_IN", ("name",))
                if query == g._EMPLOYEE_BASE_OFFICE:
                    return self.placement("BASED_AT", ("name", "city", "country"))
                assert query == g._EMPLOYEE_SKILLS
                result = list(self.skill_rows())
                self.after_skills()
                return iter(result)

            tx.run.side_effect = execute
            yield ReaderResource(self.identity, session)

        def after_skills(self):
            pass

    targets = {key: Target() for key in "abc"}
    _, audit = recorder(1000)
    controller = OfflineController(targets, namespace="synthetic", schema_version="1.0", seed=SPEC.seed,
                                   lineage=SPEC.lineage, clock=lambda: NOW, audit=audit)
    chat, _, authority, _, _ = environment(graph=PublishedGraph(controller, "synthetic", "1.0", audit))
    dataset = generate_initial_dataset(CONFIG.model_copy(update={"reference_date": NOW.date()}))
    rename_skills(dataset, "Original")

    def build(key, snapshot=dataset):
        return controller.build_candidate(snapshot, stream_spec(key), expected_counts=COUNTS).publication.publication_id

    first = controller.activate(build("a"), expected_revision=0)
    skills = frozenset(row["endpoint"]["id"] for row in targets["a"].skill_rows())
    assert skills
    authority.snapshot.return_value = replace(authority.snapshot.return_value, skills=skills)
    return chat, controller, targets, opened, build, first, dataset


def test_committed_placement_rechecks_grants_before_focus_reuse(stream):
    chat, _, targets, opened, *_ = stream
    authority = chat._dependencies[1]
    original = authority.snapshot.return_value
    authority.snapshot.return_value = replace(original, offices=frozenset({"OFF-000001"}))
    plan = script(Op.ORGANIZATION, EMP)
    answer = chat.ask(f"Organization of {EMP}?", unexpected, script=plan)
    assert "Engineering" in answer and "Stockholm" in answer
    assert "shared services" not in answer and "@example" not in answer
    authority.snapshot.return_value = replace(original, offices=frozenset())
    answer = chat.ask("For the same employee, show organization.", unexpected, script=plan)
    assert "Engineering" in answer and "Stockholm" not in answer and "OFF-000001" not in answer
    assert set(opened) == {targets["a"].identity} and chat.remaining_requests == 16


@pytest.mark.parametrize("operation", ["activate", "withdraw"])
def test_selection_change_while_reading_committed_rows(stream, operation):
    chat, controller, targets, _, build, _, _ = stream
    ready, resume = Event(), Event()
    candidate = build("b") if operation == "activate" else None

    def pause():
        ready.set()
        if not resume.wait(10):
            raise TimeoutError()

    targets["a"].after_skills = pause
    with ThreadPoolExecutor(max_workers=1) as pool:
        answer = pool.submit(chat.ask, f"Skills of {EMP}?", unexpected, script=script(Op.SKILLS, EMP))
        try:
            assert ready.wait(10)
            if candidate is None:
                controller.withdraw(expected_revision=1)
            else:
                controller.activate(candidate, expected_revision=1)
        finally:
            resume.set()
        with pytest.raises(ConversationError, match="unavailable"):
            answer.result(timeout=10)
    assert chat._state.focus is None and chat.remaining_requests == 19
    assert controller.selection().revision == 2


def test_switch_in_flight_then_rebuild_and_withdraw(stream):
    chat, controller, targets, opened, build, first, dataset = stream
    changed = deepcopy(dataset)
    rename_skills(changed, "Revised")
    second = build("b", changed)
    plan = script(Op.SKILLS, EMP)
    question = f"Skills of {EMP}?"
    targets["a"].after_skills = lambda: controller.activate(second, expected_revision=1)
    with pytest.raises(ConversationError):
        chat.ask(question, unexpected, script=plan)
    assert chat.remaining_requests == 19 and chat._state.focus is None
    assert set(opened) == {targets["a"].identity}
    opened.clear()
    answer = chat.ask(question, unexpected, script=plan)
    assert "Revised SKL-" in answer and "Original SKL-" not in answer
    assert set(opened) == {targets["b"].identity}
    assert chat._state.focus.publication_id == second
    rollback = controller.rebuild_retired(first.publication_id, "c", dataset, expected_counts=COUNTS)
    third = controller.activate(rollback.publication.publication_id, expected_revision=2)
    opened.clear()
    answer = chat.ask("For the same employee, show skills.", unexpected, script=plan)
    assert "Original SKL-" in answer and "Revised SKL-" not in answer
    assert third.input_sha256 == first.input_sha256 != controller.publication(second).input_sha256
    assert third.valid_until == first.valid_until
    assert set(opened) == {targets["c"].identity}
    assert chat._state.focus.publication_id == third.publication_id != first.publication_id
    controller.withdraw(expected_revision=3)
    opened.clear()
    with pytest.raises(ConversationError):
        chat.ask(question, unexpected, script=plan)
    assert not opened and chat._state.focus is None


def test_unknown_commit_replay_and_activation_reconciliation_preserve_reader_isolation(stream):
    chat, controller, targets, opened, build, first, dataset = stream
    spec = stream_spec("b")
    changed = deepcopy(dataset)
    rename_skills(changed, "Revised")
    plan = script(Op.SKILLS, EMP)
    question = f"Skills of {EMP}?"

    def read_original():
        opened.clear()
        answer = chat.ask(question, unexpected, script=plan)
        assert "Original SKL-" in answer and "Revised SKL-" not in answer
        assert set(opened) == {targets["a"].identity}
        assert chat._state.focus.publication_id == first.publication_id

    candidate = targets["b"]
    candidate.on_open = Mock(side_effect=read_original)
    candidate.fail_at = len(COUNTS) + 1  # One batch per node type, then the first relationship batch.
    with pytest.raises(BuildError) as failure:
        build("b", changed)
    key = failure.value.publication_id
    assert failure.value.retryable and failure.value.ingestion.commit_outcome == "unknown"
    candidate.on_open.assert_called_once_with()
    assert candidate.edges and len(candidate.edges) < len(changed.relationships)
    assert controller.publication(key).state is PublicationState.FAILED
    read_original()
    candidate.fail_at = None
    replay = controller.replay_candidate(key, changed, spec, expected_counts=COUNTS)
    assert candidate.on_open.call_count == 2
    assert replay.publication.state is PublicationState.VERIFIED
    assert replay.publication.valid_until == spec.valid_until
    read_original()
    assert controller.reconcile_activation(key, expected_revision=1) is ActivationOutcome.UNCHANGED
    controller.activate(key, expected_revision=1)  # Simulate lost acknowledgement by discarding the result.
    assert controller.reconcile_activation(key, expected_revision=1) is ActivationOutcome.CONFIRMED
    assert controller.selection().revision == 2
    opened.clear()
    answer = chat.ask("For the same employee, show skills.", unexpected, script=plan)
    assert "Revised SKL-" in answer and "Original SKL-" not in answer
    assert set(opened) == {candidate.identity}
    assert chat._state.focus.publication_id == key


@pytest.mark.parametrize("loss", ["generation", "seal", "drain"])
def test_failed_candidate_is_isolated_but_generation_uncertainty_denies(stream, loss):
    chat, _, targets, opened, build, first, _ = stream
    targets["b"].on_seal = lambda: targets["b"].edges.pop()
    with pytest.raises(BuildError):
        build("b")
    plan = script(Op.SKILLS, EMP)
    skill = next(targets["a"].skill_rows())["endpoint"]["name"]
    assert skill in chat.ask(f"Skills of {EMP}?", unexpected, script=plan)
    assert chat._state.focus.publication_id == first.publication_id
    assert set(opened) == {targets["a"].identity}
    opened.clear()
    if loss == "generation":
        targets["a"].identity = uuid4()
    elif loss == "seal":
        targets["a"].closed = False
    else:
        targets["a"].pending = True
    with pytest.raises(ConversationError):
        chat.ask("For the same employee, show skills.", unexpected, script=plan)
    assert not opened and chat._state.focus is None


@pytest.mark.parametrize("loss", ["generation", "seal", "drain"])
def test_loss_of_continuity_during_read_aborts_question(stream, loss):
    chat, controller, targets, opened, _, first, _ = stream
    target = targets["a"]

    def lose_continuity():
        if loss == "generation":
            target.identity = uuid4()
        elif loss == "seal":
            target.closed = False
        else:
            target.pending = True

    target.after_skills = lose_continuity
    with pytest.raises(ConversationError):
        chat.ask(f"Skills of {EMP}?", unexpected, script=script(Op.SKILLS, EMP))
    assert opened and chat.remaining_requests == 19 and chat._state.focus is None
    assert controller.selection().publication == first


@pytest.mark.parametrize("expires", ["publication", "authority", "principal", "approval"])
def test_valid_remaining_sources_cannot_extend_expired_disclosure_input(expires):
    now = NOW
    deadline = NOW + timedelta(seconds=1)
    approval = replace(APPROVAL, valid_until=deadline) if expires == "approval" else APPROVAL
    calls = 0

    def approve(*args):
        nonlocal now, calls
        calls += 1
        if calls == 2:
            now = deadline
        return approval

    chat, identity, authority, _, _ = environment(clock=lambda: now, approval=approve)
    source = chat._dependencies[0].source
    if expires == "publication":
        source.active = replace(source.active, valid_until=deadline)
    elif expires == "authority":
        authority.snapshot.return_value = replace(authority.snapshot.return_value, valid_until=deadline)
    elif expires == "principal":
        principal = identity.current_principal.return_value
        identity.current_principal.return_value = replace(principal, valid_until=deadline)
    with pytest.raises(ConversationError):
        chat.ask(f"Context of {PROJECT}?", unexpected, script=script(Op.CONTEXT, PROJECT, DEST))
    assert calls == 2 and chat.remaining_requests == 19 and chat._state.focus is None


def test_internal_binding_never_enters_disclosure_or_answer(monkeypatch):
    chat, *_ = environment(approval=lambda *_: APPROVAL)
    source = chat._dependencies[0].source
    preflight = GovernedExchange.preflight
    packets = []

    def capture(exchange, *args):
        preflight(exchange, *args)
        packets.append(b"".join(part.data for part in exchange._history))

    monkeypatch.setattr(GovernedExchange, "preflight", capture)
    answer = chat.ask(f"Context of {PROJECT}?", unexpected, script=script(Op.CONTEXT, PROJECT, DEST))
    assert len(packets) == 2
    for secret in (str(source.active.publication_id), str(source.generation), source.active.target_id,
                   source.active.input_sha256, "publication_id", "namespace", "valid_until"):
        assert secret.encode() not in b"".join(packets) + answer.encode()


def test_earlier_observed_deadline_survives_refresh(monkeypatch):
    now = [NOW]
    deadline = NOW + timedelta(seconds=1)
    get = AuthorizedGraphRetriever.get_employee_skills

    def shorten(api, key):
        result = get(api, key)
        return replace(result, provenance=replace(result.provenance, valid_until=deadline))

    def classify(text):
        if "submit_answer" in text:
            now[0] = deadline
        return C.INTERNAL

    monkeypatch.setattr(AuthorizedGraphRetriever, "get_employee_skills", shorten)
    chat, *_ = environment(classify=classify, clock=lambda: now[0])
    with pytest.raises(ConversationError):
        chat.ask(f"Skills of {EMP}?", unexpected, script=script(Op.SKILLS, EMP))
    assert chat.remaining_requests == 18 and chat._state.focus is None


@pytest.mark.parametrize("event", ["withdraw", "suppress"])
def test_failed_session_cannot_release_partial_answer(monkeypatch, event):
    chat, *_ = environment()
    source = chat._dependencies[0].source

    @contextmanager
    def open_reader(publication, generation):
        try:
            yield ReaderResource(generation, source.session)
        except g.RetrievalError:
            if event == "withdraw":
                source.active = None
                raise

    source.open_reader = open_reader
    failure = g.RetrievalError("private", category=g.RetrievalErrorCategory.RECOVERABLE_READ)
    monkeypatch.setattr(AuthorizedGraphRetriever, Op.TECHNOLOGIES.value, Mock(side_effect=failure))
    plan = OfflineScript((script(Op.SKILLS, EMP).calls[0],
                          replace(script(Op.TECHNOLOGIES, EMP).calls[0], id="second")))
    with pytest.raises(ConversationError):
        chat.ask(f"Skills and technologies for {EMP}?", unexpected, script=plan)
    assert chat.remaining_requests == 18 and chat._state.focus is None


def test_incompatible_namespace_drops_focus_before_followup():
    chat, _, authority, tx, _ = environment()
    plan = script(Op.SKILLS, EMP)
    chat.ask(f"Skills of {EMP}?", unexpected, script=plan)
    chat._state = replace(chat._state, focus=replace(chat._state.focus, namespace="legacy"))
    authority.snapshot.reset_mock()
    tx.run.reset_mock()
    with pytest.raises(ConversationError):
        chat.ask("For the same employee, show skills.", lambda _: "/cancel", script=plan)
    assert chat._state.focus is None
    authority.snapshot.assert_not_called()
    tx.run.assert_not_called()
