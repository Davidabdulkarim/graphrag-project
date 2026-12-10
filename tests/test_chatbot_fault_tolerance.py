
from unittest.mock import Mock

import pytest
from neo4j.exceptions import ServiceUnavailable

from graphrag import graph_retriever as graph

from test_chatbot import (
    harness,
    chatbot,
    rm,
    ADA,
    GRACE,
    PROJECTS,
    SKILLS,
    candidate,
    retrieve,
    terminal,
    unexpected_reply,
)


QUESTION = "Skills and projects for EMP-000001?"
ERROR_MESSAGE = "The graph read failed."
PRIVATE_DETAIL = "Simulated private database diagnostic"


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
    assert error.value.__cause__ is None
    assert error.value.__context__ is None

    session.execute_read.assert_called_once()


# --------------------------------------------------
# 2. Chatbot: controlled failure and session cleanup
# --------------------------------------------------

@pytest.mark.parametrize("failed_tool", [PROJECTS, SKILLS])
@pytest.mark.parametrize("failure_first", [True, False])
@pytest.mark.parametrize("request_limit", [3, 4])
def test_retrieval_failure_is_handled_safely(
    harness,
    failed_tool,
    failure_first,
    request_limit,
):
    successful_tool = (
        SKILLS if failed_tool == PROJECTS else PROJECTS
    )

    harness.operations[failed_tool].side_effect = (
        retrieval_error()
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

    assert output.startswith("- Recorded fact")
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

    assert output.startswith("- Recorded fact")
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

    assert output.startswith("- Recorded fact")
    assert "Partial answer" not in output
    assert PRIVATE_DETAIL not in output

    assert operation.call_count == 2
    assert chat.focus == (ADA,)
    assert not harness.session_open
