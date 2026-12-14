
from dataclasses import replace

import pytest

from test_chatbot import (
    harness,
    observed_questions,
    chatbot,
    rm,
    ADA,
    GRACE,
    KATHERINE,
    PROJECT,
    PROJECTS,
    SKILLS,
    STAFFING,
    candidate,
    retrieve,
    terminal,
    unexpected_reply,
)


PROJECT_TWO = rm.EntityIdentity(
    "Project", "PRJ-000002"
)


def anchor(result):
    return result.payload["records"][0]["fact"]["identity"]


def citation(result):
    return result.payload["records"][0]["evidence_ref"]


# Scenario 1:
# Same name, different employee IDs.

@pytest.mark.parametrize(
    "first,second",
    [(ADA, GRACE), (GRACE, ADA)],
)
def test_same_name_different_ids(
    harness, first, second
):
    def next_employee(_, result, __):
        assert anchor(result)["business_id"] == first.business_id

        return retrieve(
            second.business_id,
            call_id="second",
        )

    def finish(declarations, result, _):
        original = harness.exchanges[0].steps[1][1]

        assert anchor(result)["business_id"] == second.business_id
        assert citation(original) != citation(result)
        assert "Current mode is normal" in declarations[-1].description

        answer = terminal(result=result)
        answer.arguments["statements"][0]["evidence_refs"].append(
            citation(original)
        )

        return answer

    chat = harness.chat([
        retrieve(first.business_id, call_id="first"),
        next_employee,
        finish,
    ])

    output = chat.ask(
        f"Compare {first.business_id} and {second.business_id}",
        unexpected_reply,
    )

    assert output.startswith("- Recorded fact")

    assert [
        call.args[1]
        for call in harness.operations[SKILLS].call_args_list
    ] == [
        first.business_id,
        second.business_id,
    ]

    assert not harness.session_open


# Scenario 2:
# One employee assigned to two projects.

@pytest.mark.parametrize("reverse", [False, True])
def test_shared_employee_skills_are_retrieved_once(
    harness, monkeypatch, reverse
):
    monkeypatch.setattr(
        chatbot, "MAX_RETRIEVALS", 4
    )
    monkeypatch.setattr(
        chatbot, "MAX_QUESTION_REQUESTS", 6
    )

    first, second = (
        (PROJECT_TWO, PROJECT)
        if reverse
        else (PROJECT, PROJECT_TWO)
    )

    def staffing_result(project):
        return rm.ProjectStaffingResult(
            rm.LookupStatus.FOUND,
            candidate(project).summary,
            assignments=(
                rm.ProjectAssignment(
                    candidate(ADA).summary,
                    "Engineer",
                    50,
                    None,
                    None,
                    rm.EdgeEvidence(
                        ADA,
                        "WORKS_ON",
                        project,
                    ),
                ),
            ),
        )

    harness.operations[STAFFING].side_effect = [
        staffing_result(first),
        staffing_result(second),
    ]

    def member_read(result, call_id):
        row = next(
            row
            for row in result.payload["records"]
            if row["collection"] == "assignments"
        )

        reference = row["fact"]["edge"]["source"]["entity_ref"]

        return retrieve(
            reference,
            kind="entity_ref",
            call_id=call_id,
        )

    def first_member(_, result, __):
        return member_read(result, "first-skills")

    def second_member(_, result, __):
        return member_read(result, "second-skills")

    def finish(declarations, result, _):
        assert result.payload == {
            "status": "duplicate_retrieval"
        }

        assert "Current mode is normal" in declarations[-1].description

        steps = harness.exchanges[0].steps

        answer = terminal(result=steps[2][1])

        for index in (1, 3):
            answer.arguments["statements"][0]["evidence_refs"].append(
                citation(steps[index][1])
            )

        return answer

    chat = harness.chat([
        retrieve(
            first.business_id,
            name=STAFFING,
            call_id="first-project",
        ),
        first_member,
        retrieve(
            second.business_id,
            name=STAFFING,
            call_id="second-project",
        ),
        second_member,
        finish,
    ], max_requests=5)

    output = chat.ask(
        f"Staffing and skills for {first.business_id} "
        f"and {second.business_id}?",
        unexpected_reply,
    )

    assert output.startswith("- Recorded fact")

    harness.operations[SKILLS].assert_called_once_with(
        harness, ADA.business_id
    )

    assert harness.operations[STAFFING].call_count == 2
    assert not harness.session_open


# Scenario 3:
# Three required subjects, budget for only two.

@pytest.mark.parametrize(
    "identities",
    [
        (ADA, GRACE, KATHERINE),
        (KATHERINE, ADA, GRACE),
        (GRACE, KATHERINE, ADA),
    ],
)
@pytest.mark.parametrize("budget", [3, 4])
def test_three_subjects_at_budget_boundary(
    harness, identities, budget
):
    first, second, third = identities

    def finish(declarations, result, _):
        assert [tool.name for tool in declarations] == [
            "submit_answer"
        ]

        complete = budget == 4

        mode = "normal" if complete else "excerpts"

        assert f"Current mode is {mode}" in declarations[0].description

        answer = terminal(
            result=result,
            excerpts=not complete,
        )

        previous = [
            citation(step[1])
            for step in harness.exchanges[0].steps[1:-1]
        ]

        if complete:
            answer.arguments["statements"][0]["evidence_refs"].extend(
                previous
            )
        else:
            answer.arguments["excerpt_refs"].extend(
                previous
            )

        return answer

    script = [
        retrieve(first.business_id, call_id="first"),
        retrieve(second.business_id, call_id="second"),
    ]

    if budget == 4:
        script.append(
            retrieve(third.business_id, call_id="third")
        )

    script.append(finish)

    chat = harness.chat(
        script,
        max_requests=budget,
    )

    output = chat.ask(
        f"Compare {first.business_id}, "
        f"{second.business_id} and {third.business_id}",
        unexpected_reply,
    )

    if budget == 3:
        assert output.startswith("Partial answer\n")
        assert "budget prevented" in output
    else:
        assert output.startswith("- Recorded fact")
        assert "budget prevented" not in output

    assert [
        call.args[1]
        for call in harness.operations[SKILLS].call_args_list
    ] == [
        identity.business_id
        for identity in identities[:budget - 1]
    ]

    assert chat.remaining_requests == 0
    assert not harness.session_open


# Scenario 4: a classified database error finalizes only previously delivered evidence.

@pytest.mark.parametrize("failed_tool", [PROJECTS, SKILLS])
@pytest.mark.parametrize("failure_first", [True, False])
def test_partial_answer_survives_database_failure(
    harness, failed_tool, failure_first
):
    successful_tool = (
        SKILLS if failed_tool == PROJECTS else PROJECTS
    )

    harness.operations[failed_tool].side_effect = (
        chatbot.graph.RetrievalError(
            "Simulated temporary database failure",
            category=chatbot.graph.RetrievalErrorCategory.RECOVERABLE_READ,
        )
    )

    failed = retrieve(
        ADA.business_id,
        name=failed_tool,
        call_id="failed",
    )

    successful = retrieve(
        ADA.business_id,
        name=successful_tool,
        call_id="successful",
    )

    def finish(declarations, result, _):
        assert [tool.name for tool in declarations] == ["submit_answer"]
        assert "Current mode is excerpts" in declarations[0].description
        assert (result.call_id, result.name) == (failed.id, failed.name)
        assert result.payload == {"status": "retrieval_failed"}
        evidence = harness.exchanges[0].steps[1][1]
        assert anchor(evidence)["business_id"] == ADA.business_id

        return terminal(
            result=evidence,
            excerpts=True,
        )

    script = (
        [failed]
        if failure_first
        else [successful, failed, finish]
    )

    chat = harness.chat(
        script,
        max_requests=3,
    )

    chat.focus = (GRACE,)
    question = "Skills and projects for EMP-000001?"
    if failure_first:
        with pytest.raises(chatbot.ChatError, match="The graph read failed"):
            chat.ask(question, unexpected_reply)
        harness.operations[successful_tool].assert_not_called()
    else:
        output = chat.ask(question, unexpected_reply)
        collection = "skills" if successful_tool == SKILLS else "assignments"
        assert output.startswith(f"Partial answer\n- No {collection} recorded for Employee {ADA.business_id}. [E.")
        assert output.endswith("A database read failed, so some requested information is unavailable.")
        assert "Simulated temporary database failure" not in output
        harness.operations[successful_tool].assert_called_once()

    harness.operations[failed_tool].assert_called_once()
    assert chat.focus == (GRACE,)
    assert len(harness.exchanges[0].steps) == (1 if failure_first else 3)
    assert not harness.session_open


# Scenario 5:
# Evidence must remain isolated between questions.

@pytest.mark.parametrize("reuse_old_evidence", [False, True])
@pytest.mark.parametrize(
    "first,second",
    [(ADA, GRACE), (GRACE, ADA)],
)
def test_successive_questions_isolate_evidence(
    harness,
    observed_questions,
    first,
    second,
    reuse_old_evidence,
):
    saved = {}

    def first_answer(_, result, __):
        assert anchor(result)["business_id"] == first.business_id

        saved["citation"] = citation(result)
        saved["entity_ref"] = anchor(result)["entity_ref"]

        return terminal(result=result)

    def second_answer(_, result, __):
        assert anchor(result)["business_id"] == second.business_id

        question = observed_questions[-1]

        assert not question.ledger.has_citation(
            saved["citation"]
        )

        assert question.ledger.resolve_entity_ref(
            saved["entity_ref"]
        ) is None

        if reuse_old_evidence:
            return terminal(
                citation=saved["citation"]
            )

        return terminal(result=result)

    chat = harness.chat(
        [
            retrieve(first.business_id),
            first_answer,
        ],
        [
            retrieve(second.business_id),
            second_answer,
        ],
    )

    first_output = chat.ask(
        f"Skills for {first.business_id}?",
        unexpected_reply,
    )

    assert first_output.startswith("- Recorded fact")
    assert chat.focus == (first,)

    if reuse_old_evidence:
        with pytest.raises(
            chatbot.ChatError,
            match="validated evidence",
        ):
            chat.ask(
                f"Skills for {second.business_id}?",
                unexpected_reply,
            )

        assert chat.focus == (first,)
    else:
        second_output = chat.ask(
            f"Skills for {second.business_id}?",
            unexpected_reply,
        )

        assert second_output.startswith("- Recorded fact")
        assert chat.focus == (second,)

    assert [
        call.args[1]
        for call in harness.operations[SKILLS].call_args_list
    ] == [
        first.business_id,
        second.business_id,
    ]

    assert not harness.session_open
