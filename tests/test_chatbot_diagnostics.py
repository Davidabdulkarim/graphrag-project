from graphrag import retrieval_models as rm


def test_model_accepts_conflicting_skill_owner():
    ada = rm.EntityIdentity("Employee", "EMP-000001")
    grace = rm.EntityIdentity("Employee", "EMP-000002")
    skill = rm.EntityIdentity("Skill", "SKL-000001")

    result = rm.EmployeeSkillsResult(
        lookup=rm.LookupStatus.FOUND,
        employee=rm.EmployeeSummary(
            ada.business_id,
            "Ada",
            "Ng",
            "Engineer",
        ),
        skills=(
            rm.EmployeeSkill(
                skill.business_id,
                "Python",
                "Programming",
                next(iter(rm.Proficiency)),
                5.0,
                rm.EdgeEvidence(
                    grace,
                    "HAS_SKILL",
                    skill,
                ),
            ),
        ),
    )

    assert result.employee.employee_id == ada.business_id
    assert result.skills[0].evidence.source == grace

from unittest.mock import Mock
from graphrag import graph_retriever as graph


def test_employee_anchor_identity_consistency():
    requested_id = "EMP-000001"
    returned_id = "EMP-000002"

    tx = Mock()

    tx.run.return_value = [
        {
            "node": {
                "id": returned_id,
                "labels": ["Employee"],
                "token": "employee-token",
                "first_name": "Grace",
                "last_name": "Ng",
                "job_title": "Engineer",
            }
        }
    ]

    lookup, employee, token = graph._employee_anchor(
        tx, requested_id
    )

    tx.run.assert_called_once_with(
        graph._EMPLOYEE_ANCHOR,
        id=requested_id,
    )

    assert lookup == rm.LookupStatus.MALFORMED_ANCHOR
    assert employee is None
    assert token is None

def test_employee_items_identity_consistency(monkeypatch):
    requested_id = "EMP-000001"
    returned_id = "EMP-000002"

    employee = rm.EmployeeSummary(
        returned_id,
        "Grace",
        "Ng",
        "Engineer",
    )

    anchor = Mock(return_value=(
        rm.LookupStatus.FOUND,
        employee,
        "grace-token",
    ))

    grouped_edges = Mock(return_value=[])

    monkeypatch.setattr(
        graph, "_employee_anchor", anchor
    )

    monkeypatch.setattr(
        graph, "_grouped_edges", grouped_edges
    )

    tx = Mock()

    result = graph._employee_items(
        tx,
        requested_id,
        graph._EMPLOYEE_PROJECTS,
        "Project",
        graph._employee_project_assignment,
        "name",
        collection="assignments",
        include=graph._all_items,
    )

    assert result[0] == rm.LookupStatus.FOUND
    assert result[1].employee_id == returned_id

    anchor.assert_called_once_with(
        tx, requested_id
    )

    grouped_edges.assert_called_once_with(
        tx,
        graph._EMPLOYEE_PROJECTS,
        "grace-token",
    )

def test_public_employee_skills_identity_consistency():
    requested_id = "EMP-000001"
    returned_id = "EMP-000002"

    tx = Mock()
    session = Mock()

    session.execute_read.side_effect = (
        lambda work: work(tx)
    )

    tx.run.side_effect = [
        [
            {
                "node": {
                    "id": returned_id,
                    "labels": ["Employee"],
                    "token": "grace-token",
                    "first_name": "Grace",
                    "last_name": "Ng",
                    "job_title": "Engineer",
                }
            }
        ],
        [
            {
                "endpoint": {
                    "id": "SKL-000001",
                    "labels": ["Skill"],
                    "token": "skill-token",
                    "matches": 1,
                    "name": "Python",
                    "category": "Programming",
                },
                "edge_count": 1,
                "proficiency": rm.Proficiency.ADVANCED.value,
                "years_experience": 5.0,
            }
        ],
    ]

    result = graph.get_employee_skills(
        session, requested_id
    )

    assert result == rm.EmployeeSkillsResult(
        lookup=rm.LookupStatus.MALFORMED_ANCHOR,
    )

    tx.run.assert_called_once_with(
        graph._EMPLOYEE_ANCHOR,
        id=requested_id,
    )

from graphrag import qa_tools
from graphrag.qa_evidence import EvidenceLedger
from test_chatbot import ADA, GRACE, SKILLS, candidate, retrieve


def test_dispatch_rejects_conflicting_employee_identity(monkeypatch):
    session = Mock()
    before_read = Mock()

    resolve = Mock(return_value=rm.EntityResolutionResult(
        rm.EntityResolutionStatus.FOUND,
        (candidate(ADA),),
    ))

    operation = Mock(return_value=rm.EmployeeSkillsResult(
        lookup=rm.LookupStatus.FOUND,
        employee=candidate(GRACE).summary,
    ))

    label, _, description = qa_tools._RETRIEVAL[SKILLS]

    monkeypatch.setitem(
        qa_tools._RETRIEVAL,
        SKILLS,
        (label, operation, description),
    )

    call = retrieve(ADA.business_id)

    with pytest.raises(
        qa_tools.ToolValidationError,
        match="Retrieval result conflicts with the authorized identity.",
    ):
        qa_tools.dispatch_retrieval(
            session,
            call,
            intent=qa_tools.retrieval_target(call),
            evidence=EvidenceLedger(),
            resolve=resolve,
            before_read=before_read,
        )

    resolve.assert_called_once_with(
        session, "Employee", ADA.business_id, match_by="id"
    )

    before_read.assert_called_once_with(ADA)
    operation.assert_called_once_with(session, ADA.business_id)


from graphrag.qa_evidence import (
    EvidenceProjectionError,
    prepare_evidence,
)


def test_evidence_rejects_conflicting_skill_owner():
    skill = rm.EntityIdentity("Skill", "SKL-000001")

    result = rm.EmployeeSkillsResult(
        lookup=rm.LookupStatus.FOUND,
        employee=candidate(ADA).summary,
        skills=(
            rm.EmployeeSkill(
                skill.business_id,
                "Python",
                "Programming",
                next(iter(rm.Proficiency)),
                5.0,
                rm.EdgeEvidence(
                    GRACE,
                    "HAS_SKILL",
                    skill,
                ),
            ),
        ),
    )

    with pytest.raises(
        EvidenceProjectionError,
        match="Retrieval result contains inconsistent semantic evidence.",
    ):
        prepare_evidence(result)

from test_chatbot import harness, terminal, unexpected_reply


def test_chatbot_rejects_conflicting_employee_answer(harness):
    operation = harness.operations[SKILLS]

    operation.side_effect = None
    operation.return_value = rm.EmployeeSkillsResult(
        lookup=rm.LookupStatus.FOUND,
        employee=rm.EmployeeSummary(
            GRACE.business_id,
            "Grace",
            "Ng",
            "Engineer",
        ),
    )

    def finish(_, result, __):
        pytest.fail(
            "Conflicting retrieval evidence reached the language model."
        )

    chat = harness.chat([
        retrieve(ADA.business_id),
        finish,
    ])

    with pytest.raises(
        chatbot.ChatError,
        match="The question could not be completed with validated evidence.",
    ):
        chat.ask(
            "Skills for EMP-000001?",
            unexpected_reply,
        )

    operation.assert_called_once_with(
        harness, ADA.business_id
    )


from test_chatbot import PROJECT, STAFFING


import pytest
from graphrag import chatbot


def test_authorization_rejects_conflicting_membership(harness):
    operation = harness.operations[STAFFING]
    operation.side_effect = None

    operation.return_value = rm.ProjectStaffingResult(
        rm.LookupStatus.FOUND,
        candidate(PROJECT).summary,
        assignments=(
            rm.ProjectAssignment(
                candidate(ADA).summary,
                "Engineer",
                50,
                None,
                None,
                rm.EdgeEvidence(
                    GRACE,
                    "WORKS_ON",
                    PROJECT,
                ),
            ),
        ),
    )

    def follow(_, result, __):
        pytest.fail(
            "Conflicting membership evidence reached the language model."
        )

    chat = harness.chat([
        retrieve(PROJECT.business_id, name=STAFFING),
        follow,
    ])

    with pytest.raises(
        chatbot.ChatError,
        match="The question could not be completed with validated evidence.",
    ):
        chat.ask(
            "Who works on PRJ-000001, and what skills are recorded?",
            unexpected_reply,
        )

    operation.assert_called_once_with(
        harness, PROJECT.business_id
    )
    harness.operations[SKILLS].assert_not_called()

    assert chat.focus == ()
    assert not harness.session_open

def test_context_rejects_conflicting_employee_identity(harness):
    operation = harness.operations[SKILLS]
    operation.side_effect = None

    operation.return_value = rm.EmployeeSkillsResult(
        lookup=rm.LookupStatus.FOUND,
        employee=candidate(GRACE).summary,
    )

    def finish(_, result, __):
        pytest.fail(
            "Conflicting retrieval evidence reached the language model."
        )

    chat = harness.chat(
        [
            retrieve(ADA.business_id),
            finish,
        ],
        [
            terminal(),
        ],
    )

    with pytest.raises(
        chatbot.ChatError,
        match="The question could not be completed with validated evidence.",
    ):
        chat.ask(
            "Skills for EMP-000001?",
            unexpected_reply,
        )

    operation.assert_called_once_with(
        harness, ADA.business_id
    )

    assert chat.focus == ()

    chat.ask(
        "For the same employee, what skills are recorded?",
        unexpected_reply,
    )

    assert operation.call_count == 1
    assert chat.focus == ()
