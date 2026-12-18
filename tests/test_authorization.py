"""Executable WP6.1 decisions, using verified synthetic snapshots only."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from unittest.mock import Mock

import pytest

from graphrag import graph_retriever as g
from graphrag import retrieval_models as rm
from graphrag.authorization import (
    AccessDenied, AccessPurpose as Purpose, AuthorizationFacts, AuthorizationRequest,
    AuthorizedGraphRetriever, Operation as Op, authorize,
)
from graphrag.authorization.contracts import ApprovedSummary, Assignment, HistoricalSummary, InformationClass, Product
from graphrag.authorization.permissions import CLASSIFICATION, COLLECTIONS, LABELS, RELATION_CLASSES
from graphrag.authorization.projections import RosterEntry
from graphrag.constraints import constraint_name
from graphrag.identity import (
    AuthenticatedPrincipal, BusinessRole as Role, ExecutionMode, PrincipalId, RequestContext, local_context,
)
from graphrag.synthetic_data import schema
from graphrag.synthetic_data.graph_mapping import ENTITY_ID_FIELDS
from integration.publication_fixture import fixture_reader
from test_graph_retriever import _assignment, _candidate, _employee, _organization_node, _related, _requirement

NOW = datetime(2026, 1, 1, tzinfo=UTC)
END = NOW + timedelta(hours=1)
DAY = NOW.date()
E, P, D, H, A = Role
COLLAB, DELIVERY, PERSONNEL, HR = Purpose


def setup_authority(name="Alice", roles=(E,), purpose=COLLAB):
    identity = PrincipalId("issuer", name)
    principal = AuthenticatedPrincipal(identity, frozenset(roles), NOW, END, name)
    context = RequestContext(ExecutionMode.ENTERPRISE, NOW, principal)
    facts = AuthorizationFacts(
        identity, purpose, NOW, END, DAY, schema.EmploymentStatus.ACTIVE, namespace="synthetic",
        directory=frozenset({"Alice", "Erik", "Clara", "Bob", "David"}),
        departments=frozenset({"Engineering"}), offices=frozenset({"office"}),
        skills=frozenset({"sql"}), technologies=frozenset({"db"}),
        current_projects=frozenset({"Atlas", "Beacon"}),
        memberships=frozenset({Assignment("Atlas", DAY, DAY)}) if name == "Alice" else frozenset(),
        managed=frozenset({"Atlas"}), led=frozenset({"Engineering"}),
        owned=frozenset({("Engineering", "Atlas")}),
        supervised=frozenset({("Engineering", "Alice"), ("Engineering", "Erik")}),
        hr_population=frozenset({"Alice"}),
        clients=frozenset({("Atlas", "client", "name"), ("Atlas", "client", "client_id")}),
        candidates=frozenset({("Atlas", "Erik")}),
    )
    return context, facts


def decide(pair, op, key, *, now=NOW):
    context, facts = pair
    request = AuthorizationRequest(op, facts.purpose, LABELS.get(op, "Employee"), key)
    return authorize(context, request, facts, now=now)


@pytest.mark.parametrize("op", list(Op))
@pytest.mark.parametrize("name,roles,purpose,allowed", [
    ("Alice", (E,), COLLAB, set(Op) - {Op.REPORTS, Op.COVERAGE}),
    ("Bob", (E, P), DELIVERY, {Op.RESOLVE, Op.SUGGEST, Op.PROJECTS, Op.ORGANIZATION, Op.DEPARTMENT,
                               Op.STAFFING, Op.CONTEXT, Op.DEPENDENCIES, Op.COVERAGE}),
    ("Clara", (E, D), PERSONNEL, set(Op)),
    ("David", (E, H), HR, {Op.RESOLVE, Op.SUGGEST, Op.ORGANIZATION, Op.DEPARTMENT, Op.CHAIN, Op.REPORTS}),
    ("Eva", (A,), COLLAB, set()),
])
def test_operation_matrix(op, name, roles, purpose, allowed):
    key = {"Project": "Atlas", "Department": "Engineering"}.get(LABELS.get(op), "Alice")
    assert decide(setup_authority(name, roles, purpose), op, key).allowed == (op in allowed)


def test_closed_inventory():
    assert set(RELATION_CLASSES) == set(schema.RELATIONSHIP_ENDPOINTS)
    for label in ("Employee", "Project", "Client", "Department", "Office", "Technology", "Skill"):
        assert {k for l, k in CLASSIFICATION if l == label} == set(getattr(schema, label).model_fields) - {"entity_type"}
    for edge, model in schema.RELATIONSHIP_PROPERTY_MODELS.items():
        assert {k for l, k in CLASSIFICATION if l == edge} == set(model.model_fields)
    assert {e for cols in COLLECTIONS.values() for e in cols.values()} == set(schema.RELATIONSHIP_ENDPOINTS) - {"RELATED_TO"}
    assert {op.value for op in Op} == {n for n in dir(AuthorizedGraphRetriever) if not n.startswith("_")}


def test_edge_properties_require_visible_links():
    pair = setup_authority()
    roster = decide(pair, Op.STAFFING, "Atlas")
    assert roster.relationship_field("assignments", "Erik", "role")
    for field in ("allocation_percentage", "start_date", "end_date"):
        assert roster.relationship_field("assignments", "Alice", field)
        assert not roster.relationship_field("assignments", "Erik", field)
    assert not roster.relationship_field("assignments", "Alice", "revision")
    assert not roster.relationship_field("assignments", "unpublished", "role")
    assert decide(pair, Op.SKILLS, "Alice").relationship_field("skills", "sql", "proficiency")
    assert decide(pair, Op.TECHNOLOGIES, "Alice").relationship_field("technologies", "db", "years_experience")
    assert decide(pair, Op.CONTEXT, "Atlas").relationship_field("requirements", "sql", "required_proficiency")


def test_identity_and_lifecycle():
    c, f = setup_authority()
    for changed in [replace(f, identity=PrincipalId("other", "Alice")), replace(f, valid_from=NOW + timedelta(seconds=1)),
                    replace(f, status=schema.EmploymentStatus.ON_LEAVE), replace(f, status=schema.EmploymentStatus.INACTIVE),
                    replace(f, status=schema.EmploymentStatus.TERMINATED), replace(f, memberships=frozenset()),
                    replace(f, current_projects=frozenset()), replace(f, business_date=date(2026, 1, 2)),
                    replace(f, restricted=frozenset({rm.EntityIdentity("Project", "Atlas")}))]:
        assert not decide((c, changed), Op.CONTEXT, "Atlas").allowed
    assert not decide((local_context(), f), Op.CONTEXT, "Atlas").allowed
    assert not decide((c, f), Op.CONTEXT, "Atlas", now=END).allowed
    assert not decide((replace(c, principal=replace(c.principal, employee_id=None)), f), Op.SKILLS, "Alice").allowed
    with pytest.raises(ValueError):
        replace(f, managed={"Atlas"})
    assert decide(setup_authority("Eva", (A, E)), Op.ORGANIZATION, "Alice").allowed
    assert not decide(setup_authority("Eva", (A, E)), Op.SKILLS, "Alice").allowed


def test_purpose_separation_and_derived_products():
    c, f = setup_authority("Bob", (E, P, H), DELIVERY)
    f = replace(f, memberships=frozenset({Assignment("Beacon", DAY, DAY)}))
    beacon = decide((c, f), Op.STAFFING, "Beacon")
    assert beacon.allowed and not beacon.detailed_assignment("Erik", "Beacon")
    assert not beacon.field("Employee", "Alice", "hire_date")
    assert not any(beacon.field("Project", "Beacon", k) for k in ("budget", "currency", "priority", "unknown"))
    hr = replace(f, purpose=HR)
    case = decide((c, hr), Op.ORGANIZATION, "Alice")
    assert case.field("Employee", "Alice", "hire_date")
    assert not case.field("Employee", "Alice", "termination_date")
    assert not case.field("Employee", "Erik", "employment_status")
    case = decide((c, replace(hr, termination_cases=frozenset({"Alice"}))), Op.ORGANIZATION, "Alice")
    assert case.field("Employee", "Alice", "termination_date")
    assert not decide((c, hr), Op.COVERAGE, "Atlas").allowed
    c, f = setup_authority("Clara", (E, D), PERSONNEL)
    assert not decide((c, f), Op.PROJECTS, "Alice").product(Product.WORKLOAD)
    approved = replace(f, products=frozenset({(Product.WORKLOAD, "Alice")}))
    assert decide((c, approved), Op.PROJECTS, "Alice").product(Product.WORKLOAD)
    assert not decide((c, approved), Op.PROJECTS, "Alice").includes("assignments", "Beacon")
    f = replace(f, supervised=frozenset())
    assert decide((c, f), Op.CONTEXT, "Atlas").allowed
    assert not decide((c, f), Op.COVERAGE, "Atlas").allowed
    assert not decide((c, f), Op.SKILLS, "Alice").allowed


def node(label, key, **data):
    return _organization_node(label, key, name=key, **data)


def data():
    project = node("Project", "Atlas", status="active")
    department = node("Department", "Engineering")
    assignment = {**_assignment("Alice"), "endpoint": project}
    return {
        g._EMPLOYEE_ANCHOR: [{"node": _employee("Alice")}],
        g._PROJECT_ANCHOR: [{"node": project}],
        g._DEPARTMENT_ANCHOR: [{"node": department}],
        g._PROJECT_CONTEXT_ANCHOR: [{"node": dict(project, description="Delivery", priority="high",
                                                   start_date="2026-01-01", end_date="2026-02-01")}],
        g._EMPLOYEE_PROJECTS: [assignment],
        g._EMPLOYEE_SKILLS: [dict(_related(node("Skill", "sql", category="Data")),
                                  proficiency="expert", years_experience=4)],
        g._EMPLOYEE_TECHNOLOGIES: [dict(_related(node("Technology", "db", category="Data")), years_experience=4)],
        g._EMPLOYEE_DEPARTMENT: [_related(department)],
        g._EMPLOYEE_BASE_OFFICE: [_related(node("Office", "office", city="Oslo", country="NO"))],
        g._DEPARTMENT_MEMBERS: [_related(_employee("Alice"))],
        g._DEPARTMENT_PROJECTS: [_related(project)],
        g._DIRECT_REPORTS: [_related(_employee("Erik"))],
        g._REPORTS_TO: [{"node": dict(_employee("Clara"), job_title="CEO")}],
        g._ASSIGNMENTS: [_assignment("Alice"), _assignment("Erik")],
        g._OWNERS: [_related(department)],
        g._PREREQUISITES: [_related(node("Project", "Beacon", status="active"))],
        g._PROJECT_CLIENTS: [_related(node("Client", "client", industry="Banking", country="SE"))],
        g._PROJECT_REQUIREMENTS: [dict(_related(node("Skill", "sql")), proficiency="expert")],
        g._REQUIREMENTS: [_requirement("sql")],
        g._SKILL_CANDIDATES: [_candidate("Erik", ("sql", "expert", 1))],
    }


def graph_session(rows=None):
    session, tx = Mock(), Mock()
    session.execute_read.side_effect = lambda callback: callback(tx)
    rows = data() if rows is None else rows

    def run(query, **params):
        if query == "SHOW CONSTRAINTS":
            return Mock(data=lambda: [
                {
                    "name": constraint_name(label, property_name),
                    "type": "UNIQUENESS",
                    "labelsOrTypes": [label],
                    "properties": [property_name],
                }
                for label, property_name in ENTITY_ID_FIELDS.items()
            ])
        return iter(rows.get(query, ()))

    tx.run.side_effect = run
    return session, tx


def reader(pair, rows=None, *, classify=None, clock=lambda: NOW):
    c, f = pair
    source = Mock()
    source.snapshot.return_value = f
    session, tx = graph_session(rows)
    api = fixture_reader(session, context=c, source=source, purpose=f.purpose, clock=clock,
                         classify=classify)
    return api, tx, source


def test_employee_reads_and_scoped_singletons():
    api, tx, _ = reader(setup_authority())
    assert api.resolve_entity("Employee", "Alice", match_by="id").value.status == rm.EntityResolutionStatus.FOUND
    assert api.get_employee_skills("Alice").value.skills[0].skill_id == "sql"
    assert api.get_employee_technologies("Alice").value.technologies[0].technology_id == "db"
    assert api.get_employee_projects("Alice").value.assignments[0].project.project_id == "Atlas"
    assert api.get_management_chain("Alice").value.hops[0].manager.employee_id == "Clara"
    assert api.get_employee_organization("Alice").value.office.office.city == "Oslo"
    assert api.get_department_organization("Engineering").value.members[0].employee.employee_id == "Alice"
    assert not api.get_project_dependencies("Atlas").value.prerequisites
    assignments = api.get_project_staffing("Atlas").value.assignments
    assert assignments[0].allocation_percentage == 25
    assert type(assignments[1]) is RosterEntry
    context = api.get_project_context("Atlas").value
    assert context.priority is None and not context.clients and context.requirements
    tx.run.reset_mock()
    with pytest.raises(AccessDenied):
        api.get_employee_skills("Erik")
    tx.run.assert_not_called()
    dm, _, _ = reader(setup_authority("Clara", (E, D), PERSONNEL))
    assert dm.get_direct_reports("Alice").value.reports[0].employee.employee_id == "Erik"
    bob = data()
    bob[g._EMPLOYEE_ANCHOR] = [{"node": _employee("Bob")}]
    dm, _, _ = reader(setup_authority("Clara", (E, D), PERSONNEL), bob)
    assert dm.get_employee_organization("Bob").value.office is None


@pytest.mark.parametrize("mandate", ["absent", "other_department", "exact"])
def test_unpublished_placement_requires_matching_mandate_in_both_directions(mandate):
    context, facts = setup_authority("Clara", (E, D), PERSONNEL)
    supervised = {"absent": (), "other_department": (("Other", "Alice"),),
                  "exact": (("Engineering", "Alice"),)}[mandate]
    facts = replace(facts, departments=frozenset(), led=facts.led | {"Other"},
                    supervised=frozenset(supervised))
    rows = data()
    rows[g._EMPLOYEE_BASE_OFFICE] = []
    api, _, _ = reader((context, facts), rows)
    employee = api.get_employee_organization("Alice")
    department = api.get_department_organization("Engineering")
    assert bool(employee.value.department) == (mandate == "exact")
    assert bool(department.value.members) == (mandate == "exact")
    if mandate == "exact":
        assert employee.provenance.classification is InformationClass.CONFIDENTIAL
        assert department.provenance.classification is InformationClass.CONFIDENTIAL


@pytest.mark.parametrize("published", [True, False])
def test_directory_links_require_department_publication(published):
    context, facts = setup_authority("Clara", (E, D), PERSONNEL)
    facts = replace(facts, supervised=frozenset(), owned=frozenset(),
                    departments=facts.departments if published else frozenset())
    rows = data()
    rows[g._DEPARTMENT_LEADER] = [_related(_employee("Alice"))]
    rows[g._DEPARTMENT_OFFICES] = rows[g._EMPLOYEE_BASE_OFFICE]
    api, _, _ = reader((context, facts), rows)
    result = api.get_department_organization("Engineering")
    assert bool(result.value.leader) == published
    assert bool(result.value.offices) == published
    assert bool(result.value.members) == published
    assert result.provenance.classification is InformationClass.INTERNAL
    employee = api.get_employee_organization("Alice")
    assert bool(employee.value.department) == published
    assert employee.provenance.classification is InformationClass.INTERNAL


def test_private_employee_placement_is_scoped_to_hr_and_excluded_from_directory_roster():
    context, facts = setup_authority("David", (E, H), HR)
    facts = replace(facts, directory=facts.directory - {"Alice"})
    api, _, _ = reader((context, facts))
    placement = api.get_employee_organization("Alice")
    assert placement.value.department and placement.provenance.classification is InformationClass.CONFIDENTIAL
    assert not api.get_department_organization("Engineering").value.members


def test_department_hidden_and_inactive_rows_do_not_consume_visible_slots():
    context, facts = setup_authority()
    rows = data()
    rows[g._DEPARTMENT_OFFICES] = [_related(node("Office", "office", city="Oslo", country="NO"))]
    facts = replace(facts, memberships=facts.memberships | {Assignment("Beacon", DAY, DAY)})

    def department():
        api, _, _ = reader((context, facts), rows)
        return api.get_department_organization("Engineering").value

    expected = department()
    assert len(expected.members) == len(expected.offices) == len(expected.projects) == 1
    for i in range(150):
        key = f"A{i:03}"
        rows[g._DEPARTMENT_MEMBERS].append(_related(_employee(key)))
        rows[g._DEPARTMENT_OFFICES].append(_related(node("Office", key, city="Oslo", country="NO")))
        rows[g._DEPARTMENT_PROJECTS].append(_related(node("Project", key, status="active")))
    rows[g._DEPARTMENT_PROJECTS].append(_related(node("Project", "Beacon", status="cancelled")))
    assert department() == expected


def test_self_visibility_does_not_publish_placement():
    context, facts = setup_authority()
    api, _, _ = reader((context, replace(facts, directory=facts.directory - {"Alice"})))
    assert api.get_employee_organization("Alice").value.department is None


@pytest.mark.parametrize("grant", ["wrong_pair", "exact", "membership", "management"])
def test_ownership_grants_in_both_directions(grant):
    if grant == "management":
        context, facts = setup_authority("Bob", (E, P), DELIVERY)
    else:
        context, facts = setup_authority("Alice" if grant == "membership" else "Clara", (E, D), PERSONNEL)
    if grant != "exact":
        facts = replace(facts, led=facts.led | {"Other"}, owned=frozenset({("Other", "Atlas")}))
    api, _, _ = reader((context, facts))
    expected = grant != "wrong_pair"
    assert bool(api.get_project_context("Atlas").value.owner) == expected
    assert bool(api.get_project_staffing("Atlas").value.owner) == expected
    assert bool(api.get_department_organization("Engineering").value.projects) == expected


@pytest.mark.parametrize("other_department", [False, True])
def test_team_assignment_requires_ownership_by_supervising_department(other_department, monkeypatch):
    context, facts = setup_authority("Clara", (E, D, P), PERSONNEL)
    workload = ApprovedSummary(Product.WORKLOAD, "Alice", 75)
    facts = replace(facts, memberships=frozenset({Assignment("Beacon", DAY, DAY)}),
                    managed=facts.managed | {"Beacon"}, products=frozenset({(Product.WORKLOAD, "Alice")}),
                    summaries=frozenset({workload}))
    if other_department:
        facts = replace(facts, led=facts.led | {"Other"}, owned=facts.owned | {("Other", "Beacon")})
    rows = data()
    classify = Mock(return_value=InformationClass.INTERNAL)
    api, _, _ = reader((context, facts), rows, classify=classify)
    baseline = api.get_employee_projects("Alice")
    assert baseline.summaries == (workload,)
    assert [a.project.project_id for a in baseline.value.assignments] == ["Atlas"]
    rows[g._EMPLOYEE_PROJECTS].insert(0, dict(_assignment("Alice"), role="Private role",
                                             endpoint=node("Project", "Beacon", status="active")))
    assert api.get_employee_projects("Alice") == baseline
    monkeypatch.setattr(g, "_RESULT_LIMIT", 1)
    assert api.get_employee_projects("Alice") == baseline
    assert "Private role" not in [call.args[0] for call in classify.call_args_list]
    decision = decide((context, facts), Op.PROJECTS, "Alice")
    assert decision.visible("Project", "Beacon")
    assert not decision.includes("assignments", "Beacon")
    assert not decision.detailed_assignment("Alice", "Beacon")
    assert all(not decision.relationship_field("assignments", "Beacon", field)
               for field in ("role", "allocation_percentage", "start_date", "end_date"))
    assert decision.detailed_assignment("Alice", "Atlas")
    # Membership still permits the independent narrow roster in the opposite direction.
    roster = decide((context, facts), Op.STAFFING, "Beacon")
    assert roster.relationship_field("assignments", "Alice", "role")
    assert not roster.detailed_assignment("Alice", "Beacon")
    delivery = decide((context, replace(facts, purpose=DELIVERY)), Op.PROJECTS, "Alice")
    assert delivery.detailed_assignment("Alice", "Beacon")


def test_role_classification_in_both_directions_preserves_highest_level():
    rows = data()
    rows[g._EMPLOYEE_PROJECTS][0]["role"] = "Special assignment"
    rows[g._ASSIGNMENTS][1]["role"] = "Special assignment"
    classifier = Mock(side_effect=lambda text: InformationClass.HIGHLY_CONFIDENTIAL
                      if text == "Special assignment" else InformationClass.INTERNAL)
    api, _, _ = reader(setup_authority(), rows, classify=classifier)
    assert api.get_employee_projects("Alice").provenance.classification is InformationClass.HIGHLY_CONFIDENTIAL
    assert api.get_project_staffing("Atlas").provenance.classification is InformationClass.HIGHLY_CONFIDENTIAL
    assert [call.args[0] for call in classifier.call_args_list] == ["Special assignment", "Engineer", "Special assignment"]


def test_role_classifier_stops_on_expiry_between_assignments():
    now = NOW

    def classify(text):
        nonlocal now
        now = END
        return InformationClass.INTERNAL

    classifier = Mock(side_effect=classify)
    api, _, _ = reader(setup_authority(), classify=classifier)
    api._clock = lambda: now
    with pytest.raises(AccessDenied):
        api.get_project_staffing("Atlas")
    classifier.assert_called_once_with("Engineer")


def test_context_classification_preserves_floor_and_runs_once_after_retry():
    api, _, _ = reader(setup_authority())
    assert api.get_project_context("Atlas").provenance.classification is InformationClass.HIGHLY_CONFIDENTIAL
    classifier = Mock(return_value=InformationClass.INTERNAL)
    api, tx, _ = reader(setup_authority(), classify=classifier)

    def retry(callback):
        callback(tx)
        return callback(tx)

    api._session.execute_read.side_effect = retry
    assert api.get_project_context("Atlas").provenance.classification is InformationClass.RESTRICTED
    classifier.assert_called_once_with("Delivery")
    manager, _, _ = reader(setup_authority("Bob", (E, P), DELIVERY), classify=classifier)
    assert manager.get_project_context("Atlas").provenance.classification is InformationClass.CONFIDENTIAL


def test_client_field_approvals_before_ranking():
    context, facts = setup_authority("Bob", (E, P), DELIVERY)
    rows = data()
    keys = [f"client-{i:03}" for i in range(101)]
    approvals = frozenset(("Atlas", key, field) for key in keys for field in ("client_id", "name"))
    approvals |= {("Atlas", keys[0], "industry"), ("Atlas", keys[1], "country")}
    rows[g._PROJECT_CLIENTS] = [
        _related(node("Client", key, industry="Banking" if key == keys[0] else None,
                      country="SE" if key == keys[1] else 42)) for key in reversed(keys)
    ]
    api, _, _ = reader((context, replace(facts, clients=approvals)), rows)
    result = api.get_project_context("Atlas").value
    assert result.clients_truncated and [c.client_id for c in result.clients] == keys[:100]
    assert result.clients[0].industry == "Banking" and result.clients[0].country is None
    assert result.clients[1].industry is None and result.clients[1].country == "SE"
    rows[g._PROJECT_CLIENTS][-1]["edge_count"] = 2
    result = api.get_project_context("Atlas").value
    assert not result.clients_truncated and [c.client_id for c in result.clients] == keys[1:]


def test_project_projections_and_eligibility_before_caps():
    c, f = setup_authority("Bob", (E, P), DELIVERY)
    rows = data()
    rows[g._ASSIGNMENTS] = [_assignment(str(i)) for i in range(150)] + rows[g._ASSIGNMENTS]
    rows[g._SKILL_CANDIDATES] = [_candidate(str(i), ("sql", "expert", 1)) for i in range(150)] + rows[g._SKILL_CANDIDATES]
    api, tx, source = reader((c, f), rows)
    result = api.get_project_staffing("Atlas").value
    assert len(result.assignments) == 2 and not result.truncated
    assert result.assignments[1].allocation_percentage == 25
    context = api.get_project_context("Atlas").value
    assert context.priority == "high" and context.clients[0].name == "client"
    assert context.clients[0].industry is context.clients[0].country is None
    matches = api.get_recorded_skill_coverage("Atlas").value
    assert [x.employee_id for x in matches.candidates] == ["Erik"] and not matches.truncated
    assert "expert" not in repr(matches)
    source.snapshot.return_value = replace(f, candidates=frozenset())
    with pytest.raises(AccessDenied):
        api.get_recorded_skill_coverage("Atlas")
    source.snapshot.return_value = replace(f, managed=f.managed | {"Beacon"},
                                           dependencies=frozenset({("Atlas", "Beacon")}))
    assert api.get_project_dependencies("Atlas").value.prerequisites[0].project.project_id == "Beacon"


def test_discovery_population_before_scan_and_duplicate_identity_checks():
    rows = data()
    scan = g._name_scan_query("Employee", scoped=True)
    name = {"node": dict(_employee("Alice"), name_overflow=False, title_overflow=False, labels_ok=True)}
    rows[scan] = [name]
    api, tx, _ = reader(setup_authority(), rows)
    assert api.suggest_entities("Employee", "Ad").value.candidates[0].identity.business_id == "Alice"
    assert scan.index("IN $eligible") < scan.index("LIMIT")
    assert "Alice" in tx.run.call_args.kwargs["eligible"]
    assert "MATCH (peer:Employee)" not in scan
    result = api.resolve_entity("Employee", "Ada Ng", match_by="full_name").value
    assert result.status == rm.EntityResolutionStatus.FOUND
    assert [item.identity.business_id for item in result.candidates] == ["Alice"]
    rows[scan].append({"node": dict(name["node"], first_name="Other")})
    duplicate_result = api.resolve_entity("Employee", "Ada Ng", match_by="full_name").value
    assert duplicate_result.status == rm.EntityResolutionStatus.INDETERMINATE
    assert not duplicate_result.candidates
    rows[g._EMPLOYEE_ANCHOR] *= 2
    with pytest.raises(AccessDenied):
        api.resolve_entity("Employee", "Alice", match_by="id")


def test_project_name_search_keeps_scope_and_rejects_in_scope_duplicates():
    scan = g._name_scan_query("Project", scoped=True)
    assert scan.index("IN $eligible") < scan.index("LIMIT")
    assert "node.status" in scan.split("LIMIT")[0]
    assert scan.index("LIMIT") < scan.index("MATCH (peer:Project")
    node = dict(id="Atlas", name="Atlas", status="active", labels_ok=True, name_overflow=False)
    api, tx, _ = reader(setup_authority(), {scan: [{"node": node}]})
    assert api.resolve_entity("Project", "Atlas", match_by="full_name").value.status == rm.EntityResolutionStatus.FOUND
    assert tx.run.call_args.kwargs["eligible"] == ["Atlas"]
    rows = {scan: [{"node": node}, {"node": dict(node, name="Other")}]}
    api, _, _ = reader(setup_authority(), rows)
    result = api.suggest_entities("Project", "At").value
    assert result.status == rm.EntitySuggestionsStatus.INDETERMINATE
    assert not result.candidates and not result.issues
    for status in ("completed", "cancelled"):
        inactive = {"node": dict(node, status=status)}
        rows[scan] = [inactive]
        assert not api.suggest_entities("Project", "At").value.candidates
    rows[scan] = [{"node": dict(node, duplicate=True)}]
    match = api.resolve_entity("Project", "Atlas", match_by="full_name").value
    assert match.status == rm.EntityResolutionStatus.INDETERMINATE
    assert not match.candidates
    rows = data()
    rows[g._PROJECT_ANCHOR] *= 2
    api, _, _ = reader(setup_authority(), rows)
    with pytest.raises(AccessDenied):
        api.resolve_entity("Project", "Atlas", match_by="id")


def test_enterprise_retriever_requires_verified_identity_constraints():
    context, facts = setup_authority()
    session, tx = Mock(), Mock()
    session.execute_read.side_effect = lambda callback: callback(tx)
    tx.run.return_value.data.return_value = []
    source = Mock()

    with pytest.raises(AccessDenied):
        fixture_reader(
            session, context=context, source=source, purpose=facts.purpose, clock=lambda: NOW,
        )

    source.snapshot.assert_not_called()
    tx.run.assert_called_once_with("SHOW CONSTRAINTS")


@pytest.mark.parametrize("operation", [Op.SKILLS, Op.RESOLVE, Op.SUGGEST, Op.CONTEXT])
@pytest.mark.parametrize("expires", ["grant", "identity"])
def test_expiry_after_transaction_callback(operation, expires):
    context, facts = setup_authority()
    expiry = NOW + timedelta(minutes=1)
    if expires == "grant":
        facts = replace(facts, valid_until=expiry)
    else:
        context = replace(context, principal=replace(context.principal, valid_until=expiry))
    classifier = Mock(return_value=InformationClass.INTERNAL)
    api, tx, _ = reader((context, facts), classify=classifier)
    now = NOW

    def finish_transaction(callback):
        nonlocal now
        result = callback(tx)
        now = expiry
        return result

    api._clock = lambda: now
    api._session.execute_read.side_effect = finish_transaction
    with pytest.raises(AccessDenied):
        if operation == Op.RESOLVE:
            api.resolve_entity("Employee", "Alice", match_by="id")
        elif operation == Op.SUGGEST:
            api.suggest_entities("Employee", "Ad")
        elif operation == Op.CONTEXT:
            api.get_project_context("Atlas")
        else:
            api.get_employee_skills("Alice")
    assert now == expiry
    classifier.assert_not_called()


def test_refresh_on_retry_and_expiry():
    c, f = setup_authority()
    api, tx, source = reader((c, f))
    source.snapshot.side_effect = [f, replace(f, memberships=frozenset())]

    def retry(callback):
        callback(tx)
        return callback(tx)

    api._session.execute_read.side_effect = retry
    with pytest.raises(AccessDenied):
        api.get_project_staffing("Atlas")
    assert source.snapshot.call_count == 2
    api, _, _ = reader((c, f))
    api._clock = Mock(side_effect=[NOW, END])
    with pytest.raises(AccessDenied):
        api.get_employee_skills("Alice")


def test_summaries_require_approval_and_never_grant_source_access():
    c, f = setup_authority("Clara", (E, D), PERSONNEL)
    workload = ApprovedSummary(Product.WORKLOAD, "Alice", 75)
    staffing = ApprovedSummary(Product.STAFFING_TOTAL, "Atlas", 2)
    skills = ApprovedSummary(Product.SKILL_DISTRIBUTION, "Engineering", 1, skill_id="sql")
    f = replace(f, summaries=frozenset({workload, staffing, skills}))
    api, _, source = reader((c, f))
    assert not api.get_employee_projects("Alice").summaries
    source.snapshot.return_value = replace(f, products=frozenset((s.product, s.anchor) for s in f.summaries))
    assert api.get_employee_projects("Alice").summaries == (workload,)
    roster = api.get_project_staffing("Atlas")
    assert roster.summaries == (staffing,) and not roster.value.assignments
    assert api.get_department_organization("Engineering").summaries == (skills,)
    with pytest.raises(AccessDenied):
        api.get_project_context("Beacon")
    with pytest.raises(ValueError):
        replace(f, summaries=frozenset({workload, replace(workload, value=20)}))


def test_history_does_not_restore_access():
    c, f = setup_authority()
    history = ApprovedSummary(Product.HISTORY, "Alice", HistoricalSummary("old", "Archive", schema.ProjectStatus.COMPLETED))
    f = replace(f, products=frozenset({(Product.HISTORY, "Alice")}), summaries=frozenset({history}))
    api, _, source = reader((c, f))
    assert api.get_employee_projects("Alice").summaries == (history,)
    with pytest.raises(AccessDenied):
        api.get_project_context("old")
    source.snapshot.return_value = replace(f, restricted=frozenset({rm.EntityIdentity("Project", "old")}))
    assert not api.get_employee_projects("Alice").summaries


@pytest.mark.parametrize("count", [100, 101])
def test_scoped_truncation_and_validation(count):
    c, f = setup_authority()
    visible = [f"v{i:03}" for i in range(count)]
    f = replace(f, directory=frozenset(visible + ["Erik"]))
    rows = data()
    rows[g._ASSIGNMENTS] = [
        _assignment("Alice", matches=2), dict(_assignment("Erik"), end_date="2025-01-01", start_date="2024-01-01"),
        *[_assignment(key) for key in reversed(visible)],
    ]
    api, _, _ = reader((c, f), rows)
    result = api.get_project_staffing("Atlas").value
    assert result.truncated == (count == 101)
    assert [a.employee.employee_id for a in result.assignments] == visible[:100]
    assert all(type(a) is RosterEntry for a in result.assignments)


def test_restricted_endpoints_and_lifecycle():
    c, f = setup_authority()
    rows = data()
    api, tx, source = reader((c, f), rows)
    assert decide((c, f), Op.SKILLS, "Alice").catalog_link("sql", "db")
    source.snapshot.return_value = replace(f, restricted=frozenset({
        rm.EntityIdentity("Employee", "Clara"), rm.EntityIdentity("Skill", "sql"),
    }))
    assert not api.get_management_chain("Alice").value.hops
    assert not api.get_employee_skills("Alice").value.skills
    rows[g._PROJECT_ANCHOR][0]["node"]["status"] = "cancelled"
    with pytest.raises(AccessDenied):
        api.get_project_staffing("Atlas")
    assert not api.get_department_organization("Engineering").value.projects
    assert not api.get_employee_projects("Alice").value.assignments
    source.snapshot.side_effect = OSError("private")
    tx.run.reset_mock()
    with pytest.raises(AccessDenied) as err:
        api.get_employee_skills("Alice")
    assert "private" not in str(err.value)
    tx.run.assert_not_called()


def test_local_context_cannot_construct_enterprise_reader():
    with pytest.raises(AccessDenied):
        AuthorizedGraphRetriever(Mock(), context=local_context(), source=Mock(), purpose=COLLAB)


def test_snapshot_refresh_for_discovery_and_self_service():
    c, f = setup_authority()
    api, tx, source = reader((c, f))
    assert api.resolve_entity("Project", "Atlas", match_by="id").value.candidates
    source.snapshot.return_value = replace(f, memberships=frozenset())
    tx.run.reset_mock()
    with pytest.raises(AccessDenied):
        api.resolve_entity("Project", "Atlas", match_by="id")
    tx.run.assert_not_called()
    assert not api.suggest_entities("Project", "At").value.candidates
    assert not tx.run.call_args.kwargs["eligible"]
    assert not api.get_employee_projects("Alice").value.assignments
    assert api.get_employee_skills("Alice").value.skills


def test_direct_reports_and_competing_departments():
    c, f = setup_authority("Clara", (E, D), PERSONNEL)
    reports = decide((c, f), Op.REPORTS, "Clara")
    assert reports.includes("reports", "Alice")
    assert not reports.includes("reports", "Bob")  # Published but outside the team.
    rows = data()
    rows[g._EMPLOYEE_DEPARTMENT].append(_related(node("Department", "private")))
    api, _, _ = reader((c, f), rows)
    assert api.get_employee_organization("Alice").value.department is None


def test_requirement_completeness_and_candidate_population():
    c, f = setup_authority("Clara", (E, D), PERSONNEL)
    rows = data()
    api, tx, _ = reader((c, f), rows)
    assert api.get_recorded_skill_coverage("Atlas").value.candidates
    rows[g._REQUIREMENTS].append(_requirement("other"))
    tx.run.reset_mock()
    with pytest.raises(AccessDenied):
        api.get_recorded_skill_coverage("Atlas")
    assert all(call.args[0] != g._SKILL_CANDIDATES for call in tx.run.call_args_list)


def test_employee_without_mapping_can_discover_only_published_directory_entries():
    context, facts = setup_authority()
    context = replace(context, principal=replace(context.principal, employee_id=None))
    facts = replace(facts, restricted=frozenset({rm.EntityIdentity("Employee", "Bob")}))
    pair = context, facts

    for op in (Op.RESOLVE, Op.SUGGEST):
        assert decide(pair, op, None).population() == facts.directory - {"Bob"}
    assert decide(pair, Op.RESOLVE, "Alice").allowed
    assert not decide(pair, Op.RESOLVE, "Unpublished").allowed
    directory = decide(pair, Op.ORGANIZATION, "Erik")
    assert directory.visible("Department", "Engineering")
    assert directory.visible("Office", "office")
    assert not directory.visible("Project", "Atlas")
    for op in (Op.PROJECTS, Op.SKILLS, Op.TECHNOLOGIES, Op.CHAIN):
        assert not decide(pair, op, "Alice").allowed


@pytest.mark.parametrize("role", [P, D, H, A])
def test_no_implicit_employee_grant(role):
    pair = setup_authority("Alice", (role,))
    assert not decide(pair, Op.ORGANIZATION, "Bob").allowed
    assert not decide(pair, Op.SKILLS, "Alice").allowed


def test_scope_and_order_are_independent_of_unrelated_rows():
    c, f = setup_authority()
    rows = data()
    api, _, _ = reader((c, f), rows)
    expected = api.get_project_staffing("Atlas")
    rows[g._ASSIGNMENTS].reverse()
    rows[g._ASSIGNMENTS].extend(_assignment(str(i)) for i in range(5000))
    rows[g._ASSIGNMENTS].append(_assignment("private", matches=2))
    assert api.get_project_staffing("Atlas") == expected
