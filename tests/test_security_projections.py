"""Literal WP6.1 decisions evaluated at the published API and exchange boundary."""

from dataclasses import asdict, replace

import pytest

from graphrag.authorization import AccessDenied, Operation
from graphrag.governance import GovernedExchange
from test_authorization import (
    A, COLLAB, D, DELIVERY, E, H, HR, P, PERSONNEL, _assignment, _candidate, _employee,
    _related, data, g, node, reader, setup_authority,
)
from test_enterprise_conversation import APPROVAL, DEST, PROJECT, environment, script, unexpected


# Roles with an independent Employee assignment use that baseline too.
# Columns give the permitted subjects for each concrete request, never policy output.
PEOPLE = {
    "Alice": ((E,), COLLAB),
    "Bob": ((E, P), DELIVERY),
    "Clara": ((E, D), PERSONNEL),
    "David": ((E, H), HR),
    "Eva": ((A,), COLLAB),
}
DIRECTORY = ("Alice", "Bob", "Clara", "David")
PROJECT_READERS = ("Alice", "Bob", "Clara")
CASES = {
    "resolve_entity": (("Employee", "Alice"), DIRECTORY),
    "suggest_entities": (("Employee", "Ad"), DIRECTORY),
    "get_employee_projects": (("Alice",), PROJECT_READERS),
    "get_employee_skills": (("Alice",), ("Alice", "Clara")),
    "get_employee_technologies": (("Alice",), ("Alice", "Clara")),
    "get_management_chain": (("Alice",), ("Alice", "Clara", "David")),
    "get_direct_reports": (("Alice",), ("Clara", "David")),
    "get_employee_organization": (("Alice",), DIRECTORY),
    "get_department_organization": (("Engineering",), DIRECTORY),
    "get_project_staffing": (("Atlas",), PROJECT_READERS),
    "get_project_context": (("Atlas",), PROJECT_READERS),
    "get_project_dependencies": (("Atlas",), PROJECT_READERS),
    "get_recorded_skill_coverage": (("Atlas",), ("Bob", "Clara")),
}


def test_complete_operation_inventory():
    assert set(CASES) == {op.value for op in Operation}


@pytest.mark.parametrize("subject", PEOPLE)
@pytest.mark.parametrize("method", CASES)
def test_published_requests(subject, method):
    roles, purpose = PEOPLE[subject]
    pair = setup_authority(subject, roles, purpose)
    rows = data()
    rows[g._name_scan_query("Employee", scoped=True)] = [
        {"node": dict(_employee("Alice"), name_overflow=False, title_overflow=False, labels_ok=True)}
    ]
    api, tx, _ = reader(pair, rows)
    tx.run.reset_mock()
    args, allowed = CASES[method]
    kwargs = {"match_by": "id"} if method == "resolve_entity" else {}
    call = getattr(api, method)
    if subject not in allowed:
        with pytest.raises(AccessDenied):
            call(*args, **kwargs)
        tx.run.assert_not_called()
        return

    result = call(*args, **kwargs)
    assert result.provenance.request.operation.value == method
    assert result.provenance.request.purpose == purpose
    value = result.value
    assert not getattr(value, "issues", ()) and not getattr(value, "rejected_collections", ())
    assert not result.summaries
    if method in ("suggest_entities", "resolve_entity"):
        assert [c.identity.business_id for c in value.candidates] == ["Alice"]
    elif method == "get_employee_projects":
        assert [(a.project.project_id, a.allocation_percentage) for a in value.assignments] == [("Atlas", 25)]
    elif method == "get_employee_skills":
        assert [(s.skill_id, s.proficiency) for s in value.skills] == [("sql", "expert")]
    elif method == "get_employee_technologies":
        assert [(t.technology_id, t.years_experience) for t in value.technologies] == [("db", 4)]
    elif method == "get_management_chain":
        assert [h.manager.employee_id for h in value.hops] == ["Clara"]
    elif method == "get_direct_reports":
        assert [r.employee.employee_id for r in value.reports] == (["Erik"] if subject == "Clara" else [])
    elif method == "get_employee_organization":
        assert value.department.department.department_id == "Engineering"
        assert (value.office is None) == (subject == "Bob")
    elif method == "get_department_organization":
        assert [m.employee.employee_id for m in value.members] == ["Alice"]
        assert [p.project.project_id for p in value.projects] == ([] if subject == "David" else ["Atlas"])
    elif method == "get_project_staffing":
        assert [a.employee.employee_id for a in value.assignments] == ([] if subject == "Clara" else ["Alice", "Erik"])
        if subject == "Alice":
            assert set(asdict(value.assignments[1])) == {"employee", "role"}
            assert value.assignments[0].allocation_percentage == 25
        if subject == "Bob":
            assert [a.allocation_percentage for a in value.assignments] == [25, 25]
    elif method == "get_project_context":
        assert value.priority == (None if subject == "Alice" else "high")
        assert [asdict(c) for c in value.clients] == (
            [dict(client_id="client", name="client", industry=None, country=None)] if subject == "Bob" else [])
    elif method == "get_project_dependencies":
        assert not value.prerequisites and not value.dependents
    elif method == "get_recorded_skill_coverage":
        assert [c.employee_id for c in value.candidates] == ["Erik"]
        assert set(asdict(value.candidates[0])) == {"employee_id", "first_name", "last_name", "job_title"}


def test_paired_rosters_preserve_answer_and_complete_provider_history(monkeypatch):
    # Fix only the per-question citation nonce. Keep the sequence and all business IDs.
    monkeypatch.setattr("graphrag.qa_evidence.token_urlsafe", lambda size: "Q" * 22)
    outbound = []
    preflight = GovernedExchange.preflight

    def capture(exchange, *args):
        preflight(exchange, *args)
        outbound.append(tuple(part.data for part in exchange._history))

    monkeypatch.setattr(GovernedExchange, "preflight", capture)

    def roster(hidden):
        outbound.clear()
        chat, _, _, _, rows = environment(approval=lambda *_: APPROVAL)
        peer = dict(_assignment("Erik"), role="Visible role", allocation=83.0 if hidden else 25.0)
        rows[g._ASSIGNMENTS] = [
            dict(_assignment(f"A{i}"), role="PRIVATE-ROLE") for i in range(hidden)
        ] + [peer]
        answer = chat.ask(f"Staffing of {PROJECT}?", unexpected, script=script(Operation.STAFFING, PROJECT, DEST))
        assert len(outbound) == 2 and "Visible role" in answer
        assert b"Visible role" in b"".join(outbound[-1])
        assert b"PRIVATE-ROLE" not in b"".join(outbound[-1])
        return answer, tuple(outbound)

    assert roster(0) == roster(150)


@pytest.mark.parametrize("method", ["get_project_context", "get_recorded_skill_coverage", "get_employee_skills"])
def test_hidden_properties_and_rows_leave_visible_projection_unchanged(method):
    employee = method == "get_employee_skills"
    pair = setup_authority() if employee else setup_authority("Bob", (E, P), DELIVERY)
    rows = data()

    def projection():
        api, _, _ = reader(pair, rows)
        scoped = getattr(api, method)("Alice" if employee else "Atlas")
        return scoped.value, scoped.summaries, scoped.provenance.classification

    expected = projection()
    rows[g._PROJECT_CLIENTS][0]["endpoint"]["industry"] = "PRIVATE-INDUSTRY"
    for i in range(120):
        key = f"A-PRIVATE-{i}"
        rows[g._PROJECT_CLIENTS].append(_related(node("Client", key, industry="Insurance", country="SE")))
        rows[g._SKILL_CANDIDATES].append(_candidate(key, ("sql", "expert", 1)))
        rows[g._EMPLOYEE_SKILLS].append(dict(_related(node("Skill", key, category="Data")),
                                            proficiency="expert", years_experience=4))
    assert projection() == expected
    assert "PRIVATE" not in repr(expected)


def test_separate_delivery_and_hr_grants_on_same_principal():
    context, facts = setup_authority("Bob", (E, P, H), DELIVERY)
    delivery, _, _ = reader((context, facts))
    hr, _, _ = reader((context, replace(facts, purpose=HR)))
    assert delivery.get_employee_organization("Alice").value.office is None
    assert hr.get_employee_organization("Alice").value.office.office.office_id == "office"
    assert delivery.get_recorded_skill_coverage("Atlas").value.candidates
    with pytest.raises(AccessDenied):
        hr.get_recorded_skill_coverage("Atlas")
