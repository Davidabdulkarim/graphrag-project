from asyncio import CancelledError
from contextlib import contextmanager
import json
import pickle
import traceback
from unittest.mock import MagicMock, Mock

import pytest
from neo4j.exceptions import (
    AuthConfigurationError,
    CertificateConfigurationError,
    IncompleteCommit,
    Neo4jError,
    ReadServiceUnavailable,
    RoutingServiceUnavailable,
    ServiceUnavailable,
    SessionExpired,
    UnsupportedServerProduct,
    WriteServiceUnavailable,
)

from graphrag.identity import local_context
from graphrag import graph_retriever as graph, qa_evidence
from graphrag.llm.contracts import ProviderError

from test_chatbot import (
    assert_complete_evidence,
    harness,
    observed_questions,
    chatbot,
    rm,
    ADA,
    CONTEXT,
    GRACE,
    MIXED_QUESTION,
    PROJECT,
    PROJECTS,
    SKILLS,
    candidate,
    retrieve,
    terminal,
    unexpected_reply,
    zero_row_projection,
)


QUESTION = "Skills and projects for EMP-000001?"
ERROR_MESSAGE = "The graph read failed."
PRIVATE_DETAIL = "Simulated private database diagnostic"
CLEANUP_WARNING = "Graph session cleanup failed while handling another error."


def retrieval_error():
    return graph.RetrievalError(PRIVATE_DETAIL)


def recovered_result(tool, identity):
    result_type = (
        rm.EmployeeProjectsResult
        if tool == PROJECTS
        else rm.EmployeeSkillsResult
    )

    return result_type(
        rm.LookupStatus.FOUND,
        candidate(identity).summary,
    )


def question_for(tool, identity):
    subject = "Projects" if tool == PROJECTS else "Skills"
    return f"{subject} for {identity.business_id}?"


# --------------------------------------------------
# 1. Graph retrieval: real error translation
# --------------------------------------------------

@pytest.mark.parametrize(
    "operation",
    [
        graph.get_employee_projects,
        graph.get_employee_skills,
    ],
)
def test_database_failure_is_translated(operation):
    session = Mock()

    session.execute_read.side_effect = ServiceUnavailable(
        PRIVATE_DETAIL
    )

    with pytest.raises(graph.RetrievalError) as error:
        operation(session, ADA.business_id)

    assert "failed (database)" in str(error.value)
    assert PRIVATE_DETAIL not in str(error.value)
    assert error.value.category is graph.RetrievalErrorCategory.NON_RECOVERABLE
    assert error.value.__cause__ is None
    assert error.value.__context__ is None

    session.execute_read.assert_called_once()


@pytest.mark.parametrize(
    "signal, eligible",
    [
        (SessionExpired, True),
        (ReadServiceUnavailable, True),
        ("Neo.TransientError.General.DatabaseUnavailable", True),
        ("Neo.TransientError.Transaction.DeadlockDetected", True),
        (RoutingServiceUnavailable, False),
        (WriteServiceUnavailable, False),
        (IncompleteCommit, False),
        (AuthConfigurationError, False),
        (CertificateConfigurationError, False),
        (UnsupportedServerProduct, False),
        ("Neo.ClientError.Security.Unauthorized", False),
        ("Neo.ClientError.Security.AuthorizationExpired", False),
        ("Neo.ClientError.Security.Forbidden", False),
        ("Neo.ClientError.General.ForbiddenOnReadOnlyDatabase", False),
        ("Neo.ClientError.Cluster.NotALeader", False),
        ("Neo.ClientError.Statement.SyntaxError", False),
        ("Neo.TransientError.Transaction.UnknownFutureCode", False),
    ],
)
def test_database_failure_classification_uses_the_application_allowlist(signal, eligible):
    if isinstance(signal, str):
        failure = Neo4jError._hydrate_neo4j(code=signal, message=PRIVATE_DETAIL)
    else:
        failure = signal(PRIVATE_DETAIL)
    session = Mock()
    session.execute_read.side_effect = failure

    with pytest.raises(graph.RetrievalError) as raised:
        graph.get_employee_skills(session, ADA.business_id)

    expected = (
        graph.RetrievalErrorCategory.RECOVERABLE_READ
        if eligible
        else graph.RetrievalErrorCategory.NON_RECOVERABLE
    )
    assert raised.value.category is expected
    assert PRIVATE_DETAIL not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    session.execute_read.assert_called_once()


def test_retrieval_error_preserves_positional_arguments_and_defaults_to_failure():
    error = graph.RetrievalError(PRIVATE_DETAIL, "second argument")
    assert error.args == (PRIVATE_DETAIL, "second argument")
    assert error.category is graph.RetrievalErrorCategory.NON_RECOVERABLE


@pytest.mark.parametrize("phase", ["resolver", "data", "cleanup"])
def test_only_data_error_with_clean_session_exit_is_classified_for_chat(harness, phase):
    failure = graph.RetrievalError(PRIVATE_DETAIL, category=graph.RetrievalErrorCategory.RECOVERABLE_READ)
    if phase == "resolver":
        harness.resolve.side_effect = failure
    else:
        harness.operations[SKILLS].side_effect = failure

    @contextmanager
    def failing_cleanup():
        with harness.session() as session:
            try:
                yield session
            finally:
                raise OSError(PRIVATE_DETAIL)

    chat = chatbot.Chat(harness, failing_cleanup if phase == "cleanup" else harness.session, context_factory=local_context)
    target = chatbot._Target("Employee", "id", ADA.business_id)
    decision = chatbot._ReadDecision(SKILLS, target, chatbot._Authorization(root=target), target)
    question = chatbot._Question(chatbot.ACTIVE_SECONDS + chat._clock(), local_context())
    question.required = (chatbot._Work(target, SKILLS),)
    expected = {"resolver": graph.RetrievalError, "data": chatbot._RecoverableDataRead, "cleanup": chatbot.ChatError}
    with pytest.raises(expected[phase]) as raised:
        chat._dispatch(question, retrieve(ADA.business_id), decision)
    assert type(raised.value) is expected[phase]
    if phase != "resolver":
        assert raised.value.__context__ is None
        assert PRIVATE_DETAIL not in str(raised.value)
    assert not question.completed and not question.cache and not question.delivered
    assert not harness.session_open


# --------------------------------------------------
# 2. Chatbot: controlled failure and session cleanup
# --------------------------------------------------

@pytest.mark.parametrize("phase", ["factory", "entry"])
@pytest.mark.parametrize("error_type", [ServiceUnavailable, TypeError])
def test_graph_session_setup_distinguishes_operational_and_programming_errors(phase, error_type):
    failure = error_type(PRIVATE_DETAIL)
    session = MagicMock()
    factory = Mock(return_value=session)
    if phase == "factory":
        factory.side_effect = failure
    else:
        session.__enter__.side_effect = failure
    chat = chatbot.Chat(Mock(), factory, context_factory=local_context)

    expected = chatbot.ChatError if error_type is ServiceUnavailable else TypeError
    with pytest.raises(expected) as raised:
        with chat._graph_session():
            pytest.fail("The session should not have opened")

    if expected is chatbot.ChatError:
        assert str(raised.value) == "The graph session could not be opened or closed."
        assert raised.value.__context__ is None
    else:
        assert raised.value is failure
    session.__exit__.assert_not_called()


@pytest.mark.parametrize(
    "body_type, cleanup_type, suppress, expected_source",
    [
        (None, OSError, False, "sanitized"),
        (graph.RetrievalError, None, False, "body"),
        (graph.RetrievalError, OSError, False, "sanitized"),
        (graph.RetrievalError, None, True, "sanitized"),
        (chatbot._WorkLimit, OSError, False, "sanitized"),
        (KeyboardInterrupt, OSError, False, "body"),
        (KeyboardInterrupt, TypeError, False, "body"),
        (CancelledError, TypeError, False, "body"),
        (KeyboardInterrupt, KeyboardInterrupt, False, "body"),
        (graph.RetrievalError, KeyboardInterrupt, False, "cleanup"),
        (TypeError, OSError, False, "body"),
        (TypeError, TypeError, False, "cleanup"),
        (TypeError, None, True, "body"),
        (graph.RetrievalError, TypeError, False, "cleanup"),
    ],
)
def test_graph_session_exit_preserves_exception_precedence(body_type, cleanup_type, suppress, expected_source, caplog):
    body_error = body_type() if body_type is not None else None
    if isinstance(body_error, (TypeError, KeyboardInterrupt, CancelledError)):
        body_error.args = ("Private body diagnostic",)
    cleanup_error = cleanup_type(PRIVATE_DETAIL) if cleanup_type is not None else None
    session = MagicMock()
    session.__exit__.return_value = suppress
    session.__exit__.side_effect = cleanup_error
    chat = chatbot.Chat(Mock(), Mock(return_value=session), context_factory=local_context)
    expected = {"body": body_error, "cleanup": cleanup_error}.get(expected_source)

    with pytest.raises(type(expected) if expected is not None else chatbot.ChatError) as raised:
        with chat._graph_session() as opened:
            assert opened is session.__enter__.return_value
            if body_error is not None:
                raise body_error

    session.__exit__.assert_called_once()
    assert session.__exit__.call_args.args[1] is body_error
    if expected is None:
        assert str(raised.value) == "The graph session could not be opened or closed."
        assert raised.value.__context__ is None
        assert raised.value.__cause__ is None
    else:
        assert raised.value is expected
    if cleanup_type is TypeError and body_type in (KeyboardInterrupt, CancelledError, TypeError):
        secondary = cleanup_error if expected is body_error else body_error
        assert raised.value.__context__ is secondary
        assert secondary.__context__ is None
        assert raised.value.__cause__ is None
        rendered = "".join(traceback.format_exception(raised.value))
        assert "Private body diagnostic" in rendered
        assert PRIVATE_DETAIL in rendered

    warnings = [record for record in caplog.records if record.name == "graphrag.chatbot"]
    if body_error is not None and cleanup_error is not None:
        record, = warnings
        assert record.getMessage() == CLEANUP_WARNING
        assert record.exc_info is None
        assert record.stack_info is None
    else:
        assert not warnings


@pytest.mark.parametrize("explicit_cause", [False, True])
def test_interrupt_keeps_cleanup_accessible_when_traceback_hides_context(explicit_cause):
    interrupt = KeyboardInterrupt("Interrupted body")
    original_cause = ValueError("Original explicit cause") if explicit_cause else None
    cleanup = TypeError(PRIVATE_DETAIL)
    session = MagicMock()
    session.__exit__.side_effect = cleanup
    chat = chatbot.Chat(Mock(), Mock(return_value=session), context_factory=local_context)

    with pytest.raises(KeyboardInterrupt) as raised:
        with chat._graph_session():
            raise interrupt from original_cause

    assert raised.value is interrupt
    assert interrupt.__cause__ is original_cause
    assert interrupt.__suppress_context__
    assert interrupt.__context__ is cleanup
    assert cleanup.__context__ is None
    assert cleanup.__cause__ is None
    rendered = "".join(traceback.format_exception(interrupt))
    assert "Interrupted body" in rendered
    assert ("Original explicit cause" in rendered) == explicit_cause
    assert PRIVATE_DETAIL not in rendered


@pytest.mark.parametrize("indirect_cause", [False, True])
@pytest.mark.parametrize("interrupt_type", [KeyboardInterrupt, CancelledError])
def test_cleanup_cause_linking_to_interrupt_does_not_create_a_chain_cycle(indirect_cause, interrupt_type, caplog):
    interrupt = interrupt_type("Interrupted body")
    original_cause = ValueError("Original explicit cause")
    cleanup = TypeError(PRIVATE_DETAIL)

    @contextmanager
    def session():
        try:
            yield object()
        except interrupt_type as error:
            if indirect_cause:
                try:
                    raise ValueError("Cleanup wrapper") from error
                except ValueError as wrapper:
                    raise cleanup from wrapper
            raise cleanup from error

    chat = chatbot.Chat(Mock(), session, context_factory=local_context)
    with pytest.raises(interrupt_type) as raised:
        with chat._graph_session():
            raise interrupt from original_cause

    assert raised.value is interrupt
    assert interrupt.__cause__ is original_cause
    assert interrupt.__suppress_context__
    assert interrupt.__context__ is None
    if indirect_cause:
        assert cleanup.__cause__.__cause__ is interrupt
    else:
        assert cleanup.__cause__ is interrupt

    record, = (record for record in caplog.records if record.name == "graphrag.chatbot")
    assert record.getMessage() == CLEANUP_WARNING
    assert record.exc_info is None
    assert record.stack_info is None
    assert not vars(interrupt)
    serialized = pickle.dumps(interrupt)
    assert PRIVATE_DETAIL.encode() not in serialized
    assert not vars(pickle.loads(serialized))
    assert PRIVATE_DETAIL not in json.dumps(vars(interrupt), default=str)


@pytest.mark.parametrize("body_fails", [False, True])
def test_question_stops_when_session_exit_fails_after_delivered_evidence(harness, body_fails):
    chat = harness.chat(
        [
            retrieve(ADA.business_id, name=PROJECTS, call_id="first"),
            retrieve(ADA.business_id, name=SKILLS, call_id="second"),
        ],
        max_requests=3,
    )
    chat.focus = (GRACE,)
    session = harness.session()
    cleanup = MagicMock()
    cleanup.__enter__.side_effect = session.__enter__
    body = (
        graph.RetrievalError(PRIVATE_DETAIL, category=graph.RetrievalErrorCategory.RECOVERABLE_READ)
        if body_fails else None
    )
    if body_fails:
        harness.operations[SKILLS].side_effect = body

    def exit_session(*args):
        session.__exit__(*args)
        raise OSError(PRIVATE_DETAIL)

    cleanup.__exit__.side_effect = exit_session
    chat._session = Mock(side_effect=[harness.session(), cleanup])
    with pytest.raises(chatbot.ChatError, match="The graph session could not be opened or closed") as raised:
        chat.ask(QUESTION, unexpected_reply)

    assert raised.value.__context__ is None
    cleanup.__exit__.assert_called_once()
    assert cleanup.__exit__.call_args.args[1] is body
    assert len(harness.exchanges[0].steps) == 2
    assert chat.focus == (GRACE,)
    assert not harness.session_open


@pytest.mark.parametrize("failed_tool", [PROJECTS, SKILLS])
@pytest.mark.parametrize("failure_first, category", [
    (True, graph.RetrievalErrorCategory.NON_RECOVERABLE),
    (False, graph.RetrievalErrorCategory.NON_RECOVERABLE),
    (True, graph.RetrievalErrorCategory.RECOVERABLE_READ),
])
@pytest.mark.parametrize("request_limit", [3, 4])
def test_retrieval_failure_is_handled_safely(
    harness,
    failed_tool,
    failure_first,
    request_limit,
    category,
):
    successful_tool = (
        SKILLS if failed_tool == PROJECTS else PROJECTS
    )

    harness.operations[failed_tool].side_effect = (
        graph.RetrievalError(PRIVATE_DETAIL, category=category)
    )

    failed_read = retrieve(
        ADA.business_id,
        name=failed_tool,
        call_id="failed",
    )

    successful_read = retrieve(
        ADA.business_id,
        name=successful_tool,
        call_id="successful",
    )

    if failure_first:
        script = [failed_read]
    else:
        script = [successful_read, failed_read]

    chat = harness.chat(
        script,
        max_requests=request_limit,
    )

    previous_focus = chat.focus

    with pytest.raises(chatbot.ChatError) as error:
        chat.ask(QUESTION, unexpected_reply)

    assert str(error.value) == ERROR_MESSAGE
    assert PRIVATE_DETAIL not in str(error.value)
    assert "budget" not in str(error.value).lower()
    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    assert len(harness.exchanges[0].steps) == (1 if failure_first else 2)

    harness.operations[failed_tool].assert_called_once_with(
        harness,
        ADA.business_id,
    )

    if failure_first:
        harness.operations[successful_tool].assert_not_called()
    else:
        harness.operations[
            successful_tool
        ].assert_called_once_with(
            harness,
            ADA.business_id,
        )

    assert chat.focus == previous_focus
    assert not harness.session_open


def test_graph_read_error_drops_caller_exception_context(harness):
    harness.operations[SKILLS].side_effect = retrieval_error()
    chat = harness.chat([retrieve(ADA.business_id)])
    ambient_detail = "Simulated private detail from an earlier failure"

    try:
        raise RuntimeError(ambient_detail)
    except RuntimeError:
        with pytest.raises(chatbot.ChatError) as raised:
            chat.ask("Skills for EMP-000001?", unexpected_reply)

    error = raised.value
    assert str(error) == ERROR_MESSAGE
    rendered = "".join(traceback.format_exception(error))
    assert ambient_detail not in rendered
    assert PRIVATE_DETAIL not in rendered
    assert error.__cause__ is None
    assert error.__context__ is None


@pytest.mark.parametrize("spare_byte", [0, -1])
def test_database_recovery_respects_status_payload_budget(harness, monkeypatch, spare_byte):
    status_size = len(b'{"status":"retrieval_failed"}')
    harness.operations[PROJECTS].side_effect = graph.RetrievalError(
        PRIVATE_DETAIL, category=graph.RetrievalErrorCategory.RECOVERABLE_READ,
    )
    saved = None

    def fail_next(_, result, __):
        nonlocal saved
        saved = result
        size = len(qa_evidence._encode(result.payload))
        monkeypatch.setattr(qa_evidence, "MAX_QUESTION_BYTES", size + status_size + spare_byte)
        return retrieve(ADA.business_id, name=PROJECTS, call_id="failed")

    def finish(declarations, result, _):
        assert [tool.name for tool in declarations] == ["submit_answer"]
        assert "Current mode is excerpts" in declarations[0].description
        assert result.payload == {"status": "retrieval_failed"}
        return terminal(result=saved, excerpts=True)

    chat = harness.chat([retrieve(ADA.business_id), fail_next, finish], max_requests=3)
    if spare_byte < 0:
        with pytest.raises(chatbot.ChatError, match=ERROR_MESSAGE):
            chat.ask(QUESTION, unexpected_reply)
        assert len(harness.exchanges[0].steps) == 2
    else:
        assert chat.ask(QUESTION, unexpected_reply).startswith("Partial answer")
        assert chat.remaining_requests == 0


@pytest.mark.parametrize("case", ["missing_citations", "late_read", "request_limit", "unauthorized", "fresh_selection"])
def test_database_recovery_fails_closed_before_finalization(harness, zero_row_projection, case):
    def fail(*args):
        if case == "late_read":
            harness.now = 60.0
        raise graph.RetrievalError(PRIVATE_DETAIL, category=graph.RetrievalErrorCategory.RECOVERABLE_READ)

    harness.operations[PROJECTS].side_effect = fail
    if case == "missing_citations":
        zero_row_projection()
    target = GRACE.business_id if case == "unauthorized" else ADA.business_id
    proposal = retrieve(target, name=PROJECTS, call_id="failed")
    first = retrieve(ADA.business_id)
    previous_focus = (GRACE,)
    failed_operation = harness.operations[PROJECTS]
    question = QUESTION
    reply = unexpected_reply
    if case == "fresh_selection":
        first = retrieve(PROJECT.business_id, name=CONTEXT)
        proposal = retrieve(ADA.business_id, name=SKILLS, call_id="failed")
        previous_focus = (ADA, GRACE)
        failed_operation = harness.operations[SKILLS]
        failed_operation.side_effect = fail
        question = MIXED_QUESTION
        reply = harness.reply("1")
    chat = harness.chat([first, proposal], max_requests=2 if case == "request_limit" else 3)
    chat.focus = previous_focus
    diagnostic = {
        "late_read": "active time limit", "request_limit": "model", "unauthorized": "not authorized",
    }.get(case, ERROR_MESSAGE)
    with pytest.raises(chatbot.ChatError, match=diagnostic):
        chat.ask(question, reply)
    assert len(harness.exchanges[0].steps) == 2
    assert failed_operation.call_count == (0 if case in ("request_limit", "unauthorized") else 1)
    assert chat.focus == previous_focus


@pytest.mark.parametrize("case", ["insufficient", "stale", "prose", "late", "retrieval", "transport"])
def test_database_recovery_rejects_an_invalid_final_step_without_retrying(harness, case):
    harness.operations[PROJECTS].side_effect = graph.RetrievalError(
        PRIVATE_DETAIL, category=graph.RetrievalErrorCategory.RECOVERABLE_READ,
    )

    def finish(declarations, result, _):
        assert [tool.name for tool in declarations] == ["submit_answer"]
        assert result.payload == {"status": "retrieval_failed"}
        saved = harness.exchanges[0].steps[1][1]
        if case == "insufficient":
            return terminal()
        if case == "stale":
            return terminal(citation="E.stale.0001", excerpts=True)
        if case == "prose":
            return terminal(result=saved)
        if case == "late":
            harness.now = 60.0
        if case == "retrieval":
            return retrieve(ADA.business_id, name=PROJECTS)
        if case == "transport":
            raise ProviderError("timeout")
        return terminal(result=saved, excerpts=True)

    chat = harness.chat([
        retrieve(ADA.business_id), retrieve(ADA.business_id, name=PROJECTS, call_id="failed"), finish,
    ])
    chat.focus = (GRACE,)
    with pytest.raises(chatbot.ChatError) as raised:
        chat.ask(QUESTION, unexpected_reply)
    assert PRIVATE_DETAIL not in str(raised.value)
    if case == "insufficient":
        assert str(raised.value) == ERROR_MESSAGE
    assert len(harness.exchanges[0].steps) == 3
    harness.operations[PROJECTS].assert_called_once()
    assert chat.focus == (GRACE,)


def test_database_recovery_cannot_use_evidence_retired_by_identity_correction(harness, observed_questions):
    retired = None
    harness.operations[SKILLS].side_effect = [
        rm.EmployeeSkillsResult(rm.LookupStatus.NOT_FOUND),
        graph.RetrievalError(PRIVATE_DETAIL, category=graph.RetrievalErrorCategory.RECOVERABLE_READ),
    ]

    def miss(_, result, __):
        nonlocal retired
        retired = result.payload["records"][0]["evidence_ref"]
        return retrieve(ADA.business_id, call_id="missing")

    chat = harness.chat(
        [retrieve(ADA.business_id, name=PROJECTS), miss],
        [retrieve(GRACE.business_id, call_id="replacement")],
        max_requests=4,
    )
    chat.focus = (ADA,)
    with pytest.raises(chatbot.ChatError, match=ERROR_MESSAGE):
        chat.ask("For the same employee, show skills and projects.", harness.reply(GRACE.business_id))

    question = observed_questions[-1]
    assert retired is not None and not question.ledger.has_citation(retired)
    assert [len(exchange.steps) for exchange in harness.exchanges] == [2, 1]
    assert not question.delivered and not question.origins
    assert chat.focus == (ADA,)


# --------------------------------------------------
# 3. Database failure versus valid empty collection
# --------------------------------------------------

@pytest.mark.parametrize("tool", [PROJECTS, SKILLS])
def test_database_failure_differs_from_empty_collection(
    harness,
    tool,
):
    operation = harness.operations[tool]

    operation.side_effect = [
        retrieval_error(),
        recovered_result(tool, ADA),
    ]

    question = question_for(tool, ADA)

    chat = harness.chat(
        [
            retrieve(
                ADA.business_id,
                name=tool,
                call_id="failed",
            ),
        ],
        [
            retrieve(
                ADA.business_id,
                name=tool,
                call_id="empty",
            ),
            lambda _, result, __: terminal(result=result),
        ],
    )

    with pytest.raises(chatbot.ChatError) as error:
        chat.ask(question, unexpected_reply)

    assert str(error.value) == ERROR_MESSAGE
    assert not harness.session_open

    output = chat.ask(question, unexpected_reply)

    assert_complete_evidence(output)
    assert "Partial answer" not in output
    assert ERROR_MESSAGE not in output
    assert PRIVATE_DETAIL not in output

    assert operation.call_count == 2
    assert chat.focus == (ADA,)
    assert not harness.session_open


# --------------------------------------------------
# 4. Recovery with a different employee
# --------------------------------------------------

@pytest.mark.parametrize("failed_tool", [PROJECTS, SKILLS])
def test_next_question_recovers_after_database_failure(
    harness,
    failed_tool,
):
    operation = harness.operations[failed_tool]

    operation.side_effect = [
        retrieval_error(),
        recovered_result(failed_tool, GRACE),
    ]

    chat = harness.chat(
        [
            retrieve(
                ADA.business_id,
                name=failed_tool,
                call_id="failed",
            ),
        ],
        [
            retrieve(
                GRACE.business_id,
                name=failed_tool,
                call_id="recovered",
            ),
            lambda _, result, __: terminal(result=result),
        ],
    )

    previous_focus = chat.focus

    with pytest.raises(chatbot.ChatError) as error:
        chat.ask(
            question_for(failed_tool, ADA),
            unexpected_reply,
        )

    assert str(error.value) == ERROR_MESSAGE
    assert chat.focus == previous_focus
    assert not harness.session_open

    output = chat.ask(
        question_for(failed_tool, GRACE),
        unexpected_reply,
    )

    assert_complete_evidence(output)
    assert "Partial answer" not in output
    assert PRIVATE_DETAIL not in output

    assert [
        call.args[1]
        for call in operation.call_args_list
    ] == [
        ADA.business_id,
        GRACE.business_id,
    ]

    assert chat.focus == (GRACE,)
    assert not harness.session_open


# --------------------------------------------------
# 5. Retry and deduplication after failure
# --------------------------------------------------

@pytest.mark.parametrize("failed_tool", [PROJECTS, SKILLS])
def test_retry_in_new_question_is_deduplicated(
    harness,
    failed_tool,
):
    operation = harness.operations[failed_tool]

    operation.side_effect = [
        retrieval_error(),
        recovered_result(failed_tool, ADA),
    ]

    question = question_for(failed_tool, ADA)

    def finish(_, result, __):
        assert result.payload == {
            "status": "duplicate_retrieval"
        }

        evidence = harness.exchanges[-1].steps[1][1]

        return terminal(result=evidence)

    chat = harness.chat(
        [
            retrieve(
                ADA.business_id,
                name=failed_tool,
                call_id="failed",
            ),
        ],
        [
            retrieve(
                ADA.business_id,
                name=failed_tool,
                call_id="recovered",
            ),
            retrieve(
                ADA.business_id,
                name=failed_tool,
                call_id="duplicate",
            ),
            finish,
        ],
    )

    with pytest.raises(chatbot.ChatError) as error:
        chat.ask(question, unexpected_reply)

    assert str(error.value) == ERROR_MESSAGE
    assert not harness.session_open

    output = chat.ask(question, unexpected_reply)

    assert_complete_evidence(output)
    assert "Partial answer" not in output
    assert PRIVATE_DETAIL not in output

    assert operation.call_count == 2
    assert chat.focus == (ADA,)
    assert not harness.session_open
