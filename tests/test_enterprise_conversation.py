"""Offline WP6.4 integration. No SDK, real credentials or database connections."""

from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import pytest

from graphrag import chatbot, graph_retriever as g, qa_tools
from graphrag.authorization import AuthorizedGraphRetriever
from graphrag.authorization.contracts import ApprovedSummary, InformationClass as C, Product
from graphrag.conversation import EnterpriseConversation, ConversationError
from graphrag.governance import (
    DisclosureDecision as Decision, DisclosureRequest, GovernedExchange, OfflineScript, ProviderApproval, ProviderDestination,
    evaluate_disclosure,
)
from graphrag.identity import local_context
from graphrag.llm.contracts import MAX_REQUEST_BYTES, ProviderError, ToolCall
from graphrag.qa_evidence import prepare_evidence, EvidenceProjectionError
from integration.publication_fixture import TestSource
from test_authorization import (
    NOW, END, E, P, D, A, COLLAB, DELIVERY, PERSONNEL, Op, Assignment, setup_authority, data, reader, graph_session,
)

EMP = "EMP-000001"
PROJECT = "PRJ-000001"
DEPT = "DEP-000001"
DEST = ProviderDestination("example", "synthetic", "isolated")
APPROVAL = ProviderApproval(DEST, COLLAB, frozenset({C.INTERNAL, C.RESTRICTED}), NOW, END)


def script(operation, key, destination=None, *, kind="id"):
    return OfflineScript((ToolCall("read", operation.value, {"reference_kind": kind, "reference": key}),), destination)


def unexpected(prompt):
    pytest.fail("Unexpected clarification")


def environment(*, roles=(E,), purpose=COLLAB, issuer=None, **options):
    context, facts = setup_authority(EMP, roles, purpose)
    if issuer is not None:
        owner = replace(facts.identity, issuer=issuer)
        context = replace(context, principal=replace(context.principal, identity=owner))
        facts = replace(facts, identity=owner)
    facts = replace(facts, directory=facts.directory | {EMP}, departments=frozenset({DEPT}),
                    current_projects=frozenset({PROJECT}), memberships=frozenset({Assignment(PROJECT, NOW.date(), NOW.date())}),
                    managed=frozenset({PROJECT}), candidates=frozenset({(PROJECT, "Erik")}),
                    led=frozenset({DEPT}), owned=frozenset({(DEPT, PROJECT)}),
                    supervised=frozenset({(DEPT, "Erik")}), clients=frozenset({(PROJECT, "client", "name"),
                                                                            (PROJECT, "client", "client_id")}))
    rows = data()
    for query, records in rows.items():
        for record in records:
            for field in ("endpoint", "node"):
                if field in record:
                    item = record[field]
                    item["id"] = {"Alice": EMP, "Atlas": PROJECT, "Engineering": DEPT}.get(item["id"], item["id"])
    rows[g._REPORTS_TO][0]["node"]["job_title"] = "CEO"
    rows[g._DEPENDENTS] = []
    session, tx = graph_session(rows)
    source = Mock()
    source.snapshot.return_value = facts
    identity = Mock()
    identity.current_principal.return_value = context.principal
    params = dict(identity=identity, authority=source, purpose=purpose, clock=lambda: NOW,
                  graph=TestSource(session, NOW).graph, classify=lambda text: C.INTERNAL)
    if "audit" in options:
        params["graph"] = replace(params["graph"], audit=options.pop("audit"))
    params.update(options)
    return EnterpriseConversation(**params), identity, source, tx, rows


@pytest.mark.parametrize("levels,expected", [
    ((C.INTERNAL,), Decision.ALLOW), ((C.INTERNAL, C.RESTRICTED), Decision.ALLOW),
    ((C.INTERNAL, C.CONFIDENTIAL), Decision.RESTRICTED), ((C.HIGHLY_CONFIDENTIAL,), Decision.RESTRICTED),
    ((C.INTERNAL, None), Decision.UNCLASSIFIED), ((), Decision.UNCLASSIFIED), (("C1",), Decision.UNCLASSIFIED),
])
def test_external_policy(levels, expected):
    context, _ = setup_authority()
    request = DisclosureRequest(DEST, COLLAB, levels)
    assert evaluate_disclosure(context, request, APPROVAL, now=NOW) is expected


def test_binding_and_expiry():
    context, _ = setup_authority()
    request = DisclosureRequest(DEST, COLLAB, (C.RESTRICTED,))
    for approval in (None, replace(APPROVAL, purpose=DELIVERY), replace(APPROVAL, classes=frozenset({C.INTERNAL})),
                     replace(APPROVAL, valid_from=NOW + timedelta(seconds=1)),
                     *(replace(APPROVAL, destination=replace(DEST, **{k: "other"}))
                       for k in ("provider", "model", "deployment"))):
        assert evaluate_disclosure(context, request, approval, now=NOW) is Decision.NO_APPROVAL
    assert evaluate_disclosure(context, request, APPROVAL, now=END) is Decision.INVALID
    assert evaluate_disclosure(local_context(), request, APPROVAL, now=NOW) is Decision.INVALID


@pytest.mark.parametrize("operation,topic,key", [
    (Op.SKILLS, "Skills", EMP), (Op.TECHNOLOGIES, "Technologies", EMP), (Op.PROJECTS, "Projects", EMP),
    (Op.CHAIN, "Management chain", EMP), (Op.REPORTS, "Direct reports", EMP),
    (Op.ORGANIZATION, "Organization", EMP), (Op.DEPARTMENT, "Organization", DEPT),
    (Op.CONTEXT, "Context", PROJECT), (Op.STAFFING, "Staffing", PROJECT),
    (Op.COVERAGE, "Recorded skill coverage", PROJECT), (Op.DEPENDENCIES, "Dependencies", PROJECT),
])
def test_scoped_turns(operation, topic, key, monkeypatch):
    roles, purpose = ((E, P), DELIVERY) if operation == Op.COVERAGE else (
        ((E, D), PERSONNEL) if operation == Op.REPORTS else ((E,), COLLAB)
    )
    conversation, _, source, tx, rows = environment(roles=roles, purpose=purpose)
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected unfiltered read")

    for name in ("resolve", "suggest", "read"):
        monkeypatch.setattr(qa_tools.LocalReader, name, forbidden)
    if operation == Op.DEPENDENCIES:
        f = source.snapshot.return_value
        source.snapshot.return_value = replace(f, current_projects=f.current_projects | {"Beacon"},
            memberships=f.memberships | {Assignment("Beacon", NOW.date(), NOW.date())},
            dependencies=frozenset({(PROJECT, "Beacon")}))
    output = conversation.ask(f"{topic} of {key}?", unexpected, script=script(operation, key))
    assert "authorized view only" in output
    assert "issuer" not in output and "Banking" not in output
    assert conversation.remaining_requests == 18
    assert operation in {call.args[1].operation for call in source.snapshot.call_args_list}
    if operation == Op.COVERAGE:
        assert "expert" not in output and "Erik" in output
        assert "Partial answer" not in output


def test_scoped_coverage_truncation_still_marks_partial(monkeypatch):
    chat, _, source, _, rows = environment(roles=(E, P), purpose=DELIVERY)
    facts = source.snapshot.return_value
    source.snapshot.return_value = replace(facts, candidates=facts.candidates | {(PROJECT, "Clara")})
    candidate = rows[g._SKILL_CANDIDATES][0]
    rows[g._SKILL_CANDIDATES].append(dict(candidate, employee=dict(candidate["employee"], id="Clara", token="clara")))
    monkeypatch.setattr(g, "_RESULT_LIMIT", 1)
    answer = chat.ask(f"Recorded skill coverage of {PROJECT}?", unexpected, script=script(Op.COVERAGE, PROJECT))
    assert answer.startswith("Partial answer") and "Clara" in answer and "Erik" not in answer
    assert "Evidence for requirements" not in answer


def test_scoped_coverage_followup_requires_only_approved_matches():
    chat, *_ = environment(roles=(E, P), purpose=DELIVERY)
    chat.ask(f"Context of {PROJECT}?", unexpected, script=script(Op.CONTEXT, PROJECT))
    answer = chat.ask("For the same project, show recorded skill coverage.", unexpected,
                      script=script(Op.COVERAGE, PROJECT))
    assert "Erik" in answer and "Partial answer" not in answer
    assert "authorized view only" in answer and "sql" not in answer and "expert" not in answer


def test_owner_isolation_reset_close_and_budget():
    conversation, identity, source, tx, _ = environment()
    other, *_ = environment()
    assert conversation.conversation_id != other.conversation_id
    plan = script(Op.SKILLS, EMP)
    question = f"Skills of {EMP}?"
    conversation.ask(question, unexpected, script=plan)
    assert conversation._state.focus and not other._state.focus
    first = source.snapshot.call_args.args[0].request_id
    owner = identity.current_principal.return_value
    identity.current_principal.return_value = replace(owner, identity=replace(owner.identity, issuer="different"))
    tx.run.reset_mock()
    for action in (conversation.reset, conversation.close, lambda: conversation.ask(question, unexpected, script=plan)):
        with pytest.raises(ConversationError):
            action()
    tx.run.assert_not_called()
    assert conversation.remaining_requests == 18 and conversation._state.focus
    identity.current_principal.return_value = owner
    conversation.ask("For the same employee, show skills.", unexpected, script=plan)
    assert first != source.snapshot.call_args.args[0].request_id
    conversation.reset()
    assert conversation.remaining_requests == 16 and not conversation._state.focus
    conversation.close()
    with pytest.raises(ConversationError):
        conversation.ask(question, unexpected, script=plan)


@pytest.mark.parametrize("restate", [False, True])
def test_x1_revoke_before_followup(restate):
    conversation, _, source, tx, _ = environment()
    plan = script(Op.CONTEXT, PROJECT)
    conversation.ask(f"Context of {PROJECT}?", unexpected, script=plan)
    assert conversation._state.focus
    source.snapshot.return_value = replace(source.snapshot.return_value, memberships=frozenset())
    tx.run.reset_mock()
    followup = "For the same project, show context."
    with pytest.raises(ConversationError):
        conversation.ask("?" if restate else followup, (lambda _: followup) if restate else unexpected, script=plan)
    assert conversation.remaining_requests == 18 and not conversation._state.focus
    assert tx.run.call_args_list
    assert all(call.args[0] == "SHOW CONSTRAINTS" for call in tx.run.call_args_list)


def test_x5_local_confidential_read_cannot_be_submitted_externally():
    conversation, _, _, tx, _ = environment(approval=lambda *_: APPROVAL)
    with pytest.raises(ConversationError):
        conversation.ask(f"Staffing of {PROJECT}?", unexpected, script=script(Op.STAFFING, PROJECT, DEST))
    assert any(call.args[0] == g._ASSIGNMENTS for call in tx.run.call_args_list)
    assert conversation.remaining_requests == 19 and not conversation._state.focus


def test_no_live_client_and_unknown_content():
    chat, _, _, tx, _ = environment(classify=lambda _: None)
    for candidate in (Mock(), script(Op.SKILLS, EMP), script(Op.SKILLS, EMP, DEST)):
        with pytest.raises(ConversationError):
            chat.ask(f"Skills of {EMP}?", unexpected, script=candidate)
    assert chat.remaining_requests == 20
    tx.run.assert_not_called()


def test_graph_grant_expires_during_approval():
    now = NOW
    expiry = NOW + timedelta(minutes=1)
    classifier = Mock(return_value=C.INTERNAL)

    def approve(destination, purpose):
        nonlocal now
        if source.snapshot.called:
            now = expiry
        return APPROVAL

    chat, _, source, _, _ = environment(clock=lambda: now, approval=approve, classify=classifier)
    source.snapshot.return_value = replace(source.snapshot.return_value, valid_until=expiry)
    with pytest.raises(ConversationError):
        chat.ask(f"Context of {PROJECT}?", unexpected, script=script(Op.CONTEXT, PROJECT, DEST))
    assert now == expiry and chat.remaining_requests == 19
    assert all("submit_answer" not in call.args[0] for call in classifier.call_args_list)


@pytest.mark.parametrize("classification", [None, C.CONFIDENTIAL, C.HIGHLY_CONFIDENTIAL])
def test_description_blocks_external_processing(classification):
    classifier = Mock(side_effect=lambda text: classification if text == "Delivery" else C.INTERNAL)
    chat, *_ = environment(classify=classifier, approval=lambda *_: APPROVAL)
    with pytest.raises(ConversationError):
        chat.ask(f"Context of {PROJECT}?", unexpected, script=script(Op.CONTEXT, PROJECT, DEST))
    classifier.assert_any_call("Delivery")
    assert chat.remaining_requests == 19


@pytest.mark.parametrize("level", [C.RESTRICTED, C.CONFIDENTIAL, C.HIGHLY_CONFIDENTIAL, None])
def test_narrow_roster_roles_require_classification(level):
    classifier = Mock(side_effect=lambda text: level if text == "Project role" else C.INTERNAL)
    chat, _, _, _, rows = environment(classify=classifier, approval=lambda *_: APPROVAL)
    rows[g._ASSIGNMENTS] = [dict(rows[g._ASSIGNMENTS][1], role="Project role")]
    plan = script(Op.STAFFING, PROJECT, DEST)
    if level == C.RESTRICTED:
        assert "Project role" in chat.ask(f"Staffing of {PROJECT}?", unexpected, script=plan)
    else:
        with pytest.raises(ConversationError):
            chat.ask(f"Staffing of {PROJECT}?", unexpected, script=plan)
        assert chat.remaining_requests == 19
    classifier.assert_any_call("Project role")


def test_nonpublic_placement_blocks_external_processing():
    approval = replace(APPROVAL, purpose=PERSONNEL)
    chat, _, source, _, rows = environment(roles=(E, D), purpose=PERSONNEL, approval=lambda *_: approval)
    facts = source.snapshot.return_value
    source.snapshot.return_value = replace(facts, departments=frozenset(), supervised=frozenset({(DEPT, EMP)}))
    rows[g._EMPLOYEE_BASE_OFFICE] = []
    with pytest.raises(ConversationError):
        chat.ask(f"Organization of {EMP}?", unexpected, script=script(Op.ORGANIZATION, EMP, DEST))
    assert chat.remaining_requests == 19


def test_approval_is_rechecked_before_followup():
    approval = Mock(side_effect=[APPROVAL, None])
    chat, *_ = environment(approval=approval)
    with pytest.raises(ConversationError):
        chat.ask(f"Context of {PROJECT}?", unexpected, script=script(Op.CONTEXT, PROJECT, DEST))
    assert approval.call_count == 2 and chat.remaining_requests == 19


def test_summary_and_scoped_empty_evidence():
    c, f = setup_authority("Clara", (E, D), PERSONNEL)
    summary = ApprovedSummary(Product.WORKLOAD, "Alice", 75)
    api, _, _ = reader((c, replace(f, products=frozenset({(Product.WORKLOAD, "Alice")}),
                                  summaries=frozenset({summary}))))
    result = api.get_employee_projects("Alice")
    prepared = prepare_evidence(result)
    assert prepared._empty_collections == ()
    assert any(r["fact"].get("value") == 75 for r in prepared.payload["records"])
    with pytest.raises(EvidenceProjectionError):
        prepare_evidence(replace(result, provenance=None))


def test_suggestion_and_explicit_recheck_through_scoped_reader(monkeypatch):
    chat, _, source, _, rows = environment()
    scan = g._name_scan_query("Employee", scoped=True)
    rows[scan] = [{"node": dict(rows[g._EMPLOYEE_ANCHOR][0]["node"],
                                 name_overflow=False, title_overflow=False, labels_ok=True)}]
    monkeypatch.setattr(qa_tools.LocalReader, "suggest", unexpected)
    prompts = []

    def select(prompt):
        prompts.append(prompt)
        return "1"

    answer = chat.ask("What skills does Ada have?", select, script=script(Op.SKILLS, "Ada", kind="full_name"))
    assert len(prompts) == 1 and EMP in prompts[0]
    assert "sql" in answer
    requests = [item.args[1] for item in source.snapshot.call_args_list]
    assert any(r.operation is Op.SUGGEST for r in requests)
    assert any(r.operation is Op.RESOLVE and r.identifier == EMP for r in requests)


def test_approved_summary_only():
    chat, _, source, _, _ = environment(roles=(E, D), purpose=PERSONNEL)
    f = source.snapshot.return_value
    source.snapshot.return_value = replace(
        f, supervised=f.supervised | {(DEPT, EMP)},
        products=frozenset({(Product.WORKLOAD, EMP)}),
        summaries=frozenset({ApprovedSummary(Product.WORKLOAD, EMP, 75)}),
    )
    answer = chat.ask(f"Approved summaries for {EMP}?", unexpected, script=script(Op.PROJECTS, EMP))
    assert "workload" in answer and "75" in answer and PROJECT not in answer


@pytest.mark.parametrize("callback", ["reply", "classify", "approval", "identity", "clock"])
def test_callback_cannot_supply_public_conversation_error(callback):
    failure = Mock(side_effect=ConversationError("private integration details"))
    chat, identity, _, _, _ = environment(classify=failure if callback == "classify" else lambda _: C.INTERNAL,
                                         approval=failure if callback == "approval" else lambda *_: APPROVAL)
    if callback == "identity":
        identity.current_principal.side_effect = [identity.current_principal.return_value, failure.side_effect]
    if callback == "clock":
        chat._clock = failure
    with pytest.raises(ConversationError) as error:
        chat.ask("?" if callback == "reply" else f"Context of {PROJECT}?", failure,
                 script=script(Op.CONTEXT, PROJECT, DEST))
    assert str(error.value) == "Conversation operation unavailable."
    assert error.value.__context__ is None and error.value.__cause__ is None
    assert chat.remaining_requests == 20


def test_constructor_clock_cannot_supply_public_conversation_error():
    with pytest.raises(ConversationError) as error:
        environment(clock=Mock(side_effect=ConversationError("private time source")))
    assert str(error.value) == "Conversation operation unavailable."
    assert error.value.__context__ is None


def test_public_control_messages_survive_error_sanitization():
    chat, *_ = environment(max_requests=2)
    plan = script(Op.SKILLS, EMP)
    with pytest.raises(ConversationError, match=r"^Invalid question\.$"):
        chat.ask("", unexpected, script=plan)
    chat.ask(f"Skills of {EMP}?", unexpected, script=plan)
    with pytest.raises(ConversationError, match=r"^Insufficient request budget\.$"):
        chat.ask(f"Skills of {EMP}?", unexpected, script=plan)
    chat.close()
    with pytest.raises(ConversationError, match=r"^Conversation is closed\.$"):
        chat.reset()


def test_overlapping_calls_and_cancellation():
    chat, *_ = environment()
    plan = script(Op.SKILLS, EMP)

    def cancel(prompt):
        for action in (chat.reset, chat.close, lambda: chat.ask("Other", unexpected, script=plan)):
            with pytest.raises(ConversationError, match="busy"):
                action()
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        chat.ask("?", cancel, script=plan)
    assert chat.remaining_requests == 20
    assert "sql" in chat.ask(f"Skills of {EMP}?", unexpected, script=plan)


def test_recheck_during_clarification():
    chat, identity, _, tx, _ = environment()

    def switch(prompt):
        identity.current_principal.return_value = setup_authority("Other")[0].principal
        return f"Skills of {EMP}?"

    with pytest.raises(ConversationError):
        chat.ask("?", switch, script=script(Op.SKILLS, EMP))
    tx.run.assert_not_called()
    assert chat.remaining_requests == 20


def test_authority_change_before_delivery():
    chat, _, source, _, _ = environment()
    initial = source.snapshot.return_value

    def update(context, request):
        if request.operation == Op.CONTEXT:
            source.snapshot.side_effect = None
            source.snapshot.return_value = replace(initial, memberships=frozenset())
        return initial

    source.snapshot.side_effect = update
    with pytest.raises(ConversationError):
        chat.ask(f"Context of {PROJECT}?", unexpected, script=script(Op.CONTEXT, PROJECT))
    assert chat.remaining_requests == 19 and not chat._state.focus


def test_model_replay_classification_and_approval_expiration():
    def classify(text):
        return C.CONFIDENTIAL if "get_project_context" in text else C.INTERNAL

    chat, *_ = environment(classify=classify, approval=lambda *_: APPROVAL)
    with pytest.raises(ConversationError):
        chat.ask(f"Context of {PROJECT}?", unexpected, script=script(Op.CONTEXT, PROJECT, DEST))
    assert chat.remaining_requests == 19
    now = [NOW]
    short = replace(APPROVAL, valid_until=NOW + timedelta(seconds=1))

    def approve(destination, purpose):
        if approve.count:
            now[0] = short.valid_until
        approve.count += 1
        return short

    approve.count = 0
    chat, *_ = environment(clock=lambda: now[0], approval=approve)
    with pytest.raises(ConversationError):
        chat.ask(f"Context of {PROJECT}?", unexpected, script=script(Op.CONTEXT, PROJECT, DEST))
    assert chat.remaining_requests == 19


def test_two_approved_steps_are_still_offline(monkeypatch):
    chat, _, _, _, _ = environment(approval=lambda *_: APPROVAL)
    observed = []
    preflight = GovernedExchange.preflight

    def capture(exchange, *args):
        preflight(exchange, *args)
        observed.append(tuple(part.data for part in exchange._history))

    monkeypatch.setattr(GovernedExchange, "preflight", capture)
    answer = chat.ask(f"Context of {PROJECT}?", unexpected, script=script(Op.CONTEXT, PROJECT, DEST))
    assert "Delivery" in answer and len(observed) == 2
    assert observed[1][:len(observed[0])] == observed[0]
    content = b"".join(observed[1])
    assert all(value not in content for value in (b"issuer", b"Banking", b"client_id", b"valid_until"))


def test_role_change_and_identity_expiry():
    now = [NOW]
    chat, identity, _, _, _ = environment(clock=lambda: now[0])
    original = identity.current_principal.return_value
    identity.current_principal.return_value = replace(original, roles=frozenset({A}))
    with pytest.raises(ConversationError):
        chat.ask(f"Skills of {EMP}?", unexpected, script=script(Op.SKILLS, EMP))
    assert chat.remaining_requests == 20
    identity.current_principal.return_value = replace(original, roles=frozenset({A, E}))
    assert "sql" in chat.ask(f"Skills of {EMP}?", unexpected, script=script(Op.SKILLS, EMP))
    now[0] = END
    with pytest.raises(ConversationError):
        chat.ask(f"Skills of {EMP}?", unexpected, script=script(Op.SKILLS, EMP))


@pytest.mark.parametrize("authorized", [True, False])
def test_exchange_release_on_success_and_denial(monkeypatch, authorized):
    chat, *_ = environment(approval=lambda *_: APPROVAL if authorized else None)
    closed = []
    close = GovernedExchange.close

    def observe(exchange):
        close(exchange)
        closed.append(exchange)

    monkeypatch.setattr(GovernedExchange, "close", observe)
    plan = script(Op.CONTEXT, PROJECT, DEST)
    if authorized:
        chat.ask(f"Context of {PROJECT}?", unexpected, script=plan)
    else:
        with pytest.raises(ConversationError):
            chat.ask(f"Context of {PROJECT}?", unexpected, script=plan)
    assert chat.remaining_requests == (18 if authorized else 20)
    assert closed and all(not exchange._history and not exchange._refs and exchange._pending is None
                          for exchange in closed)


def test_unclassified_clarification_and_no_approval():
    chat, *_ = environment(classify=lambda s: None if EMP in s else C.INTERNAL)
    with pytest.raises(ConversationError):
        chat.ask("?", lambda _: f"Skills of {EMP}?", script=script(Op.SKILLS, EMP))
    assert chat.remaining_requests == 20


@pytest.mark.parametrize("mode", ["question", "selection", "id"])
def test_oversized_clarification_never_reaches_classifier(mode):
    classifier = Mock(return_value=C.INTERNAL)
    chat, _, _, _, rows = environment(classify=classifier)
    rows[g._name_scan_query("Employee", scoped=True)] = [
        {"node": dict(rows[g._EMPLOYEE_ANCHOR][0]["node"], name_overflow=False, title_overflow=False, labels_ok=True)}
    ] if mode == "selection" else []
    limit = chatbot.MAX_QUESTION_BYTES if mode == "question" else chatbot.MAX_ID_BYTES
    oversized = "å" * (limit // 2) + "x"
    reply = Mock(side_effect=[oversized, "/cancel"])
    with pytest.raises(ConversationError):
        chat.ask("?" if mode == "question" else "What skills does Ada have?", reply,
                 script=script(Op.SKILLS, "Ada", kind="full_name"))
    assert reply.call_count == (1 if mode == "question" else 2)
    if mode == "id":
        assert "exact ID" in reply.call_args_list[0].args[0]
    assert all(call.args[0] != oversized for call in classifier.call_args_list)


def test_clarification_at_question_byte_limit_is_classified():
    classifier = Mock(return_value=C.INTERNAL)
    chat, *_ = environment(classify=classifier)
    answer = f"Skills of {EMP}?".ljust(chatbot.MAX_QUESTION_BYTES)
    assert "sql" in chat.ask("?", lambda _: answer, script=script(Op.SKILLS, EMP))
    classifier.assert_any_call(answer)


@pytest.mark.parametrize("topic,label,op,key,cap,anchor", [
    ("Skills", "employee", Op.SKILLS, EMP, "MAX_RESOLUTIONS", g._EMPLOYEE_ANCHOR),
    ("Context", "project", Op.CONTEXT, PROJECT, "MAX_RESOLUTIONS", g._PROJECT_ANCHOR),
    ("Organization", "department", Op.DEPARTMENT, DEPT, "MAX_RETRIEVALS", g._DEPARTMENT_ANCHOR),
], ids=["employee", "project", "department"])
def test_followup_reauthorization_spends_question_budget(monkeypatch, topic, label, op, key, cap, anchor):
    chat, _, _, tx, _ = environment()
    plan = script(op, key)
    chat.ask(f"{topic} of {key}?", unexpected, script=plan)
    followup = f"For the same {label}, show {topic.lower()}."
    chat.ask(followup, unexpected, script=plan)
    tx.run.reset_mock()
    monkeypatch.setattr(chatbot, cap, 1)
    with pytest.raises(ConversationError):
        chat.ask(followup, unexpected, script=plan)
    assert sum(call.args[0] == anchor for call in tx.run.call_args_list) == 1


def test_no_extra_resolution_without_followup_and_fresh_focus_read():
    chat, _, _, tx, _ = environment()
    plan = script(Op.SKILLS, EMP)
    for text, expected in ((f"Skills of {EMP}?", 2), (f"Skills of {EMP}?", 2),
                           ("For the same employee, show skills.", 3)):
        tx.run.reset_mock()
        chat.ask(text, unexpected, script=plan)
        assert sum(call.args[0] == g._EMPLOYEE_ANCHOR for call in tx.run.call_args_list) == expected


def test_no_snapshot_reuse_after_reset_or_across_owners():
    chat, identity, *_ = environment()
    chat.ask(f"Skills of {EMP}?", unexpected, script=script(Op.SKILLS, EMP))
    identity.current_principal.return_value = setup_authority("Eva", (A, E))[0].principal
    with pytest.raises(ConversationError):
        chat.ask("For the same employee, show skills.", unexpected, script=script(Op.SKILLS, EMP))
    assert chat.remaining_requests == 18


def test_preflight_snapshot_and_size_limit():
    tools = (qa_tools.RETRIEVAL_TOOLS[0],)
    exchange = GovernedExchange("instructions", "context", iter(()), lambda _: C.INTERNAL, lambda _: None)
    exchange.preflight(tools, None, (C.INTERNAL,))
    changed = (replace(tools[0], description="changed"),)
    with pytest.raises(ProviderError, match="protocol"):
        exchange.step(changed)
    exchange = GovernedExchange("instructions", "context", iter(()), lambda _: C.INTERNAL, unexpected)
    with pytest.raises(ProviderError, match="request_limit"):
        exchange.preflight((replace(tools[0], description="X" * MAX_REQUEST_BYTES),), None, (C.INTERNAL,))
    assert not exchange._history


def test_inconsistent_scoped_evidence_is_withheld():
    api, *_ = reader(setup_authority())
    response = api.get_project_staffing("Atlas")
    item = response.value.assignments[0]
    invalid = replace(item, evidence=replace(item.evidence, relationship_type="MANAGES"))
    with pytest.raises(EvidenceProjectionError):
        prepare_evidence(replace(response, value=replace(response.value, assignments=(invalid,))))


@pytest.mark.parametrize("stage", ["lookup", "approval", "delivery"])
def test_shortened_principal_deadline_survives_later_refresh(stage):
    now = NOW
    expiry = NOW + timedelta(minutes=1)
    calls = 0

    def approve(*args):
        nonlocal calls, now
        calls += 1
        if calls == 1:
            identity.current_principal.return_value = principal
        elif stage == "approval":
            now = expiry
        return APPROVAL

    def classify(text):
        nonlocal now
        if text == question and calls == 0:
            identity.current_principal.return_value = replace(principal, valid_until=expiry)
        if stage == "delivery" and "submit_answer" in text:
            now = expiry
        return C.INTERNAL

    question = f"Context of {PROJECT}?"
    chat, identity, source, tx, _ = environment(clock=lambda: now, approval=approve, classify=classify)
    principal = identity.current_principal.return_value

    def snapshot(context, request):
        nonlocal now
        if stage == "lookup" and calls == 1 and request.operation == Op.CONTEXT:
            now = expiry
        return source.snapshot.return_value

    source.snapshot.side_effect = snapshot
    plan = script(Op.CONTEXT, PROJECT, DEST)
    with pytest.raises(ConversationError):
        chat.ask(question, unexpected, script=plan)
    assert now == expiry and chat._state.focus is None
    assert calls == (1 if stage == "lookup" else 2)
    assert chat.remaining_requests == (18 if stage == "delivery" else 19)
    if stage == "lookup":
        assert g._PROJECT_CONTEXT_ANCHOR not in [call.args[0] for call in tx.run.call_args_list]
    # A new question gets its own identity window.
    assert "Delivery" in chat.ask(question, unexpected, script=plan)


@pytest.mark.parametrize("expiring", ["resolution", "principal"])
def test_expiry_during_last_refresh(expiring):
    now = NOW
    delivering = False

    def classify(text):
        nonlocal delivering
        if "submit_answer" in text:
            delivering = True
            if expiring == "principal":
                identity.current_principal.return_value = replace(identity.current_principal.return_value,
                                                                  valid_until=expiry)
        return C.INTERNAL

    chat, identity, source, _, _ = environment(classify=classify, clock=lambda: now)
    facts = source.snapshot.return_value
    expiry = NOW + timedelta(minutes=1)

    def snapshot(context, request):
        nonlocal now
        if request.operation == Op.RESOLVE and expiring == "resolution":
            return replace(facts, valid_until=expiry)
        if delivering and request.operation == Op.SKILLS:
            now = expiry
        return facts

    source.snapshot.side_effect = snapshot
    with pytest.raises(ConversationError):
        chat.ask(f"Skills of {EMP}?", unexpected, script=script(Op.SKILLS, EMP))
    assert now == expiry and chat.remaining_requests == 18 and not chat._state.focus


@pytest.mark.parametrize("selection", [False, True])
def test_cancel_reply_preserves_focus_and_attempts(selection):
    classifier = Mock(return_value=C.INTERNAL)
    chat, _, _, _, rows = environment(classify=classifier)
    chat.ask(f"Skills of {EMP}?", unexpected, script=script(Op.SKILLS, EMP))
    prior = chat._state.focus
    rows[g._name_scan_query("Employee", scoped=True)] = [
        {"node": dict(rows[g._EMPLOYEE_ANCHOR][0]["node"], name_overflow=False, title_overflow=False, labels_ok=True)}
    ]
    reply = Mock(side_effect=["/cancel"])
    with pytest.raises(ConversationError, match="cancelled"):
        chat.ask("What skills does Ada have?" if selection else "?", reply,
                 script=script(Op.SKILLS, "Ada", kind="full_name"))
    reply.assert_called_once()
    assert all(call.args[0] != "/cancel" for call in classifier.call_args_list)
    assert prior and chat._state.focus == prior
    assert chat.remaining_requests == (17 if selection else 18)


def test_automatic_terminal_avoids_scripted_call_ids():
    chat, *_ = environment()
    plan = OfflineScript((
        replace(script(Op.SKILLS, EMP).calls[0], id="terminal"),
        replace(script(Op.TECHNOLOGIES, EMP).calls[0], id="terminal-1"),
    ))
    answer = chat.ask(f"Skills and technologies for {EMP}?", unexpected, script=plan)
    assert "sql" in answer and "db" in answer and "Partial answer" not in answer
    assert chat.remaining_requests == 17


def test_duplicate_scripted_call_ids_still_rejected():
    chat, *_ = environment()
    plan = OfflineScript((script(Op.SKILLS, EMP).calls[0], script(Op.TECHNOLOGIES, EMP).calls[0]))
    with pytest.raises(ConversationError):
        chat.ask(f"Skills and technologies for {EMP}?", unexpected, script=plan)
    assert chat.remaining_requests == 18


def test_partial_answer_after_recoverable_read(monkeypatch):
    chat, *_ = environment()
    failure = g.RetrievalError("private", category=g.RetrievalErrorCategory.RECOVERABLE_READ)
    monkeypatch.setattr(AuthorizedGraphRetriever, Op.TECHNOLOGIES.value, Mock(side_effect=failure))
    plan = OfflineScript((script(Op.SKILLS, EMP).calls[0],
                          replace(script(Op.TECHNOLOGIES, EMP).calls[0], id="second")))
    answer = chat.ask(f"Skills and technologies for {EMP}?", unexpected, script=plan)
    assert answer.startswith("Partial answer") and "sql" in answer and "private" not in answer


def test_restatement_revalidates_previous_focus():
    chat, _, _, tx, _ = environment()
    plan = script(Op.SKILLS, EMP)
    chat.ask(f"Skills of {EMP}?", unexpected, script=plan)
    tx.run.reset_mock()
    answer = chat.ask("?", lambda _: "For the same employee, show skills.", script=plan)
    assert "sql" in answer and chat.remaining_requests == 16
    assert sum(call.args[0] == g._EMPLOYEE_ANCHOR for call in tx.run.call_args_list) == 3


def test_authority_expires_before_final_output():
    now = [NOW]
    def classify(text):
        if "submit_answer" in text:
            now[0] = END
        return C.INTERNAL

    chat, *_ = environment(classify=classify, clock=lambda: now[0])
    with pytest.raises(ConversationError):
        chat.ask(f"Skills of {EMP}?", unexpected, script=script(Op.SKILLS, EMP))
    assert chat.remaining_requests == 18 and not chat._state.focus


def test_new_grant_after_question_deadline_denies_delivery_and_clears_previous_focus():
    now = [NOW]
    chat, _, source, *_ = environment(clock=lambda: now[0])
    plan = script(Op.SKILLS, EMP)
    chat.ask(f"Skills of {EMP}?", unexpected, script=plan)
    assert chat._state.focus
    boundary = NOW + timedelta(minutes=5)
    initial = replace(source.snapshot.return_value, valid_until=boundary)
    replacement = replace(source.snapshot.return_value, valid_from=boundary)
    seen = set()

    def refresh(context, request):
        if request.operation == Op.SKILLS and request in seen:
            now[0] = boundary
            return replacement
        seen.add(request)
        return initial

    source.snapshot.side_effect = refresh
    with pytest.raises(ConversationError):
        chat.ask(f"Skills of {EMP}?", unexpected, script=plan)
    assert now[0] == boundary
    assert not chat._state.focus
