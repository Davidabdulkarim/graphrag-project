"""Opt-in live retrieval tests for a dedicated Neo4j instance."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import os
from time import perf_counter, sleep
from types import SimpleNamespace
from uuid import uuid4

import pytest
from neo4j import GraphDatabase, ManagedTransaction
from neo4j.exceptions import Neo4jError

from graphrag import graph_retriever as retrieval
from graphrag import retrieval_models as rm
from graphrag.authorization import AccessDenied, AccessPurpose, AuthorizationFacts
from publication_fixture import fixture_reader
from graphrag.identity import AuthenticatedPrincipal, BusinessRole, ExecutionMode, PrincipalId, RequestContext
from graphrag.synthetic_data.schema import EmploymentStatus
from graphrag.constraints import initialize_constraints
from graphrag.graph_retriever import get_management_chain, get_project_staffing, get_recorded_skill_coverage
from graphrag.ingestion import ingest_dataset
from graphrag.llm.contracts import ToolCall
from graphrag.qa_evidence import EvidenceLedger, prepare_evidence
from graphrag.qa_tools import TargetIntent, dispatch_retrieval
from graphrag.retrieval_models import (
    ChainTermination, CoverageAssessment, DataIssue, EdgeEvidence, EntityIdentity, EntityMatchBasis,
    EntityResolutionStatus, EntitySuggestionsStatus, IssueCode, LookupStatus, RecordedSkillCoverageResult,
)
from graphrag.synthetic_data.config import load_synthetic_data_config
from graphrag.synthetic_data.generator import SyntheticDataset, generate_initial_dataset
from graphrag.synthetic_data.graph_mapping import ENTITY_ID_FIELDS, entity_identity
from graphrag.synthetic_data.schema import Department, Relationship, Skill, Technology


_TEST_SETTINGS = ("URI", "USERNAME", "PASSWORD", "DATABASE")
_ASSIGNMENT = (
    "{role: 'Engineer', allocation_percentage: 25.0, "
    "start_date: date('2026-01-01'), end_date: date('2026-02-01')}"
)


@pytest.fixture
def graph():
    if (
        os.getenv("GRAPHRAG_RUN_NEO4J_INTEGRATION") != "1"
        or os.getenv("GRAPHRAG_TEST_NEO4J_ISOLATED") != "1"
        or not all(os.getenv(f"GRAPHRAG_TEST_NEO4J_{name}") for name in _TEST_SETTINGS)
    ):
        pytest.skip("requires explicit opt-in and isolated test-only Neo4j settings")

    uri, user, password, database = (os.environ[f"GRAPHRAG_TEST_NEO4J_{name}"] for name in _TEST_SETTINGS)
    with GraphDatabase.driver(uri, auth=(user, password)) as driver, driver.session(database=database) as session:
        prefix = f"retrieval-{uuid4().hex}-"
        for label, field in ENTITY_ID_FIELDS.items():
            assert session.run(
                f"MATCH (n:{label}) WHERE n.{field} STARTS WITH $prefix RETURN count(n) AS count",
                prefix=prefix,
            ).single()["count"] == 0
        assert session.run(
            "MATCH (n {retrieval_fixture: $prefix}) RETURN count(n) AS count", prefix=prefix,
        ).single()["count"] == 0
        try:
            yield session, prefix
        finally:
            session.run("MATCH (n {retrieval_fixture: $prefix}) DETACH DELETE n", prefix=prefix).consume()
            assert session.run(
                "MATCH (n {retrieval_fixture: $prefix}) RETURN count(n) AS count", prefix=prefix,
            ).single()["count"] == 0


@pytest.fixture
def constrained_graph(graph):
    if os.getenv("GRAPHRAG_TEST_RETRIEVAL_UNCONSTRAINED") == "1":
        pytest.skip("running retrieval against the unconstrained test instance")
    initialize_constraints(graph[0])
    return graph


@pytest.fixture
def unconstrained_graph(graph):
    if os.getenv("GRAPHRAG_TEST_RETRIEVAL_UNCONSTRAINED") != "1":
        pytest.skip("requires a fresh unconstrained disposable instance")
    assert graph[0].run("SHOW CONSTRAINTS").data() == []
    return graph


def _run(graph, query, **params):
    session, prefix = graph
    session.run(query, prefix=prefix, **params).consume()


@pytest.mark.neo4j_live
def test_authorized_discovery_and_staffing_before_limits(constrained_graph):
    session, prefix = constrained_graph
    _run(constrained_graph, """
        CREATE (p:Project {project_id: $prefix + 'p', name: 'Atlas', status: 'active', retrieval_fixture: $prefix})
        WITH p UNWIND range(1000, 2001) AS ordinal
        CREATE (e:Employee {employee_id: $prefix + toString(ordinal), first_name: 'Ada',
                            last_name: 'Ng', job_title: 'Engineer', retrieval_fixture: $prefix})
        CREATE (e)-[:WORKS_ON """ + _ASSIGNMENT + """]->(p)
    """)
    with pytest.raises(Neo4jError):
        session.run(
            "CREATE (:Employee {employee_id: $id, first_name: 'Duplicate', last_name: 'Identity', "
            "job_title: 'Engineer', retrieval_fixture: $prefix})",
            id=prefix + "2001", prefix=prefix,
        ).consume()
    now = datetime(2026, 1, 1, tzinfo=UTC)
    end = now + timedelta(hours=1)
    identity = PrincipalId("integration", prefix)
    roles = frozenset({BusinessRole.EMPLOYEE, BusinessRole.PROJECT_MANAGER})
    principal = AuthenticatedPrincipal(identity, roles, now, end, prefix + "2001")
    purpose = AccessPurpose.DELIVERY
    projects = frozenset({prefix + "p"})
    facts = AuthorizationFacts(
        identity, purpose, now, end, now.date(), EmploymentStatus.ACTIVE, namespace="synthetic",
        directory=frozenset({prefix + "2001"}), current_projects=projects, managed=projects,
    )
    api = fixture_reader(
        session, context=RequestContext(ExecutionMode.ENTERPRISE, now, principal),
        source=SimpleNamespace(snapshot=lambda context, request: facts), purpose=purpose, clock=lambda: now,
    )
    names = api.suggest_entities("Employee", "Ada").value
    assert [row.identity.business_id for row in names.candidates] == [prefix + "2001"]
    projects_found = api.suggest_entities("Project", "Atlas").value
    assert [row.identity.business_id for row in projects_found.candidates] == [prefix + "p"]
    roster = api.get_project_staffing(prefix + "p").value
    assert [row.employee.employee_id for row in roster.assignments] == [prefix + "2001"]
    assert not roster.truncated


@pytest.mark.neo4j_live
@pytest.mark.neo4j_unconstrained
def test_authorized_retriever_rejects_unconstrained_database(unconstrained_graph):
    session, prefix = unconstrained_graph
    now = datetime(2026, 1, 1, tzinfo=UTC)
    end = now + timedelta(hours=1)
    identity = PrincipalId("integration", prefix)
    principal = AuthenticatedPrincipal(
        identity, frozenset({BusinessRole.EMPLOYEE}), now, end, prefix + "employee",
    )
    context = RequestContext(ExecutionMode.ENTERPRISE, now, principal)
    purpose = AccessPurpose.COLLABORATION
    facts = AuthorizationFacts(
        identity, purpose, now, end, now.date(), EmploymentStatus.ACTIVE, namespace="synthetic",
    )
    source = SimpleNamespace(snapshot=lambda *_: pytest.fail("Authority must not be queried"))

    with pytest.raises(AccessDenied):
        fixture_reader(
            session, context=context, source=source, purpose=purpose, clock=lambda: now,
        )


@contextmanager
def _imported_fixture(session, dataset: SyntheticDataset):
    """Reserve absent business identities and clean them up even after a partial import."""
    ids_by_label: dict[str, list[str]] = {}
    for entity in dataset.entities:
        label, identifier = entity_identity(entity)
        ids_by_label.setdefault(label, []).append(identifier)

    def matching_count(label, ids):
        field = ENTITY_ID_FIELDS[label]
        return session.run(
            f"MATCH (n:{label}) WHERE n.{field} IN $ids RETURN count(n) AS count", ids=ids,
        ).single()["count"]

    for label, ids in ids_by_label.items():
        if matching_count(label, ids):
            pytest.fail(f"Preexisting {label} identities in the isolated test database.", pytrace=False)

    primary_error = None
    try:
        yield
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        issues = []
        for label, ids in ids_by_label.items():
            field = ENTITY_ID_FIELDS[label]
            try:
                session.run(f"MATCH (n:{label}) WHERE n.{field} IN $ids DETACH DELETE n", ids=ids).consume()
            except Exception:
                issues.append(f"{label} delete failed.")
        for label, ids in ids_by_label.items():
            try:
                if matching_count(label, ids):
                    issues.append(f"{label} records remain.")
            except Exception:
                issues.append(f"{label} verification failed.")
        if issues:
            message = "Imported Neo4j fixture cleanup failed. " + " ".join(issues)
            if primary_error is None:
                pytest.fail(message, pytrace=False)
            primary_error.add_note(message)


@pytest.fixture
def cleanup_dataset():
    return SyntheticDataset(
        [
            Department(department_id="d", name="Finance", description="Fixture department"),
            Skill(skill_id="s", name="SQL", category="Data", description="Fixture skill"),
            Technology(technology_id="t", name="Database", category="Data", description="Fixture technology"),
        ],
        [],
    )


@pytest.mark.neo4j_offline
def test_imported_fixture_collision_does_not_arm_cleanup(cleanup_dataset):
    calls = []

    def run(query, *, ids):
        assert " IN $ids " in query and "DETACH DELETE" not in query
        calls.append(ids)
        return SimpleNamespace(single=lambda: {"count": int(ids == ["s"])})

    with pytest.raises(pytest.fail.Exception, match="Preexisting Skill identities"):
        with _imported_fixture(SimpleNamespace(run=run), cleanup_dataset):
            pytest.fail("A collision should prevent fixture use.")
    assert calls == [["d"], ["s"]]


@pytest.mark.neo4j_offline
def test_imported_fixture_cleans_partially_imported_nodes(cleanup_dataset):
    stored = {"unrelated"}

    def run(query, *, ids):
        assert " IN $ids " in query
        if "DETACH DELETE" in query:
            return SimpleNamespace(consume=lambda: stored.difference_update(ids))
        return SimpleNamespace(single=lambda: {"count": len(stored.intersection(ids))})

    original = RuntimeError("partial import")
    with pytest.raises(RuntimeError, match="partial import") as failure:
        with _imported_fixture(SimpleNamespace(run=run), cleanup_dataset):
            stored.update({"d", "t"})
            raise original
    assert failure.value is original
    assert stored == {"unrelated"}


@pytest.mark.parametrize("body_fails", [False, True])
@pytest.mark.neo4j_offline
def test_imported_fixture_continues_after_cleanup_errors(cleanup_dataset, body_fails):
    calls = []

    def run(query, *, ids):
        assert " IN $ids " in query
        (identifier,) = ids
        deleting = "DETACH DELETE" in query
        verifying = ("delete", identifier) in calls
        calls.append(("delete" if deleting else "read", identifier))
        if (deleting and identifier == "d") or (verifying and identifier == "s"):
            raise RuntimeError("raw cleanup failure")
        return SimpleNamespace(
            consume=lambda: None,
            single=lambda: {"count": int(verifying and identifier == "d")},
        )

    original = RuntimeError("primary failure")
    with pytest.raises(RuntimeError if body_fails else pytest.fail.Exception) as failure:
        with _imported_fixture(SimpleNamespace(run=run), cleanup_dataset):
            if body_fails:
                raise original
    message = (
        "Imported Neo4j fixture cleanup failed. Department delete failed. "
        "Department records remain. Skill verification failed."
    )
    if body_fails:
        assert failure.value is original
        assert failure.value.__notes__ == [message]
    else:
        assert str(failure.value) == message
    assert calls == [
        ("read", "d"), ("read", "s"), ("read", "t"),
        ("delete", "d"), ("delete", "s"), ("delete", "t"),
        ("read", "d"), ("read", "s"), ("read", "t"),
    ]


def _plan_nodes(plan):
    yield plan
    for child in plan.get("children", ()):
        yield from _plan_nodes(child)


def _profile_totals(plans):
    nodes = [node for plan in plans for node in _plan_nodes(plan)]
    operators = sorted({node["operatorType"].split("@")[0] for node in nodes})
    hits = [node.get("dbHits") for node in nodes]
    return operators, sum(hits) if all(type(n) is int and n >= 0 for n in hits) else "unavailable"


@pytest.mark.neo4j_offline
def test_profile_aggregates_complete_plans_only():
    leaf = {"operatorType": "NodeUniqueIndexSeek@neo4j", "dbHits": 3}
    root = {"operatorType": "ProduceResults", "children": [leaf], "dbHits": 0}
    assert _profile_totals([root, leaf]) == (["NodeUniqueIndexSeek", "ProduceResults"], 6)
    assert _profile_totals([root, {"operatorType": "Limit"}])[1] == "unavailable"


@pytest.fixture(autouse=True)
def profile_retrieval(request, monkeypatch):
    if os.getenv("GRAPHRAG_TEST_RETRIEVAL_PROFILE") != "1":
        yield
        return
    queries = {
        retrieval._PROJECT_ANCHOR: "project",
        retrieval._PROJECT_CONTEXT_ANCHOR: "project_context",
        retrieval._PREREQUISITES: "project_prerequisites",
        retrieval._DEPENDENTS: "project_dependents",
        retrieval._PROJECT_CLIENTS: "project_clients",
        retrieval._PROJECT_TECHNOLOGIES: "project_technologies",
        retrieval._PROJECT_REQUIREMENTS: "project_requirements",
        retrieval._EMPLOYEE_ANCHOR: "employee",
        retrieval._NAME_SCAN_QUERIES["Employee"]: "employee_names",
        retrieval._NAME_SCAN_QUERIES["Project"]: "project_names",
        retrieval._name_scan_query("Employee", scoped=True): "scoped_employee_names",
        retrieval._name_scan_query("Project", scoped=True): "scoped_project_names",
        retrieval._OWNERS: "owners",
        retrieval._MANAGERS: "managers",
        retrieval._ASSIGNMENTS: "assignments",
        retrieval._EMPLOYEE_PROJECTS: "employee_projects",
        retrieval._EMPLOYEE_SKILLS: "employee_skills",
        retrieval._EMPLOYEE_TECHNOLOGIES: "employee_technologies",
        retrieval._REPORTS_TO: "reports",
        retrieval._DIRECT_REPORTS: "direct_reports",
        retrieval._DEPARTMENT_ANCHOR: "department",
        retrieval._EMPLOYEE_DEPARTMENT: "employee_department",
        retrieval._EMPLOYEE_BASE_OFFICE: "employee_base_office",
        retrieval._DEPARTMENT_LEADER: "department_leader",
        retrieval._DEPARTMENT_MEMBERS: "department_members",
        retrieval._DEPARTMENT_OFFICES: "department_offices",
        retrieval._DEPARTMENT_PROJECTS: "department_projects",
        retrieval._REQUIREMENTS: "requirements",
        retrieval._SKILL_CANDIDATES: "candidates",
    }
    original = ManagedTransaction.run
    samples = []

    def run(tx, query, *args, **kwargs):
        if query not in queries:
            return original(tx, query, *args, **kwargs)
        start = perf_counter()
        result = original(tx, "PROFILE " + query, *args, **kwargs)
        records = list(result)
        plan = result.consume().profile
        samples.append((queries[query], len(records), (perf_counter() - start) * 1000, plan))
        return iter(records)

    monkeypatch.setattr(ManagedTransaction, "run", run)
    yield
    for name in sorted({sample[0] for sample in samples}):
        selected = [(rows, ms, plan) for query_name, rows, ms, plan in samples if query_name == name]
        operators, hits = _profile_totals(plan for _, _, plan in selected)
        print(
            f"PROFILE {request.node.name} {name} calls={len(selected)} "
            f"rows={sum(rows for rows, _, _ in selected)} db_hits={hits} "
            f"ms={sum(ms for _, ms, _ in selected):.1f} operators={','.join(operators)}"
        )


@pytest.mark.parametrize("valid_count", [100, 101])
@pytest.mark.neo4j_live
def test_staffing_returns_evidence_and_checks_edges_beyond_the_cutoff(constrained_graph, valid_count):
    _run(constrained_graph, """
        CREATE (p:Project {project_id: $prefix + 'p', name: 'Payroll', status: 'cancelled',
                           budget: 123, retrieval_fixture: $prefix})
        CREATE (:Department {department_id: $prefix + 'd', name: 'Finance',
                             retrieval_fixture: $prefix})-[:OWNS]->(p)
        WITH p UNWIND range(1000, 999 + $valid_count) AS ordinal
        CREATE (e:Employee {employee_id: $prefix + toString(ordinal), first_name: 'Ada',
                           last_name: 'Ng', job_title: 'Engineer', email: 'private@example.invalid',
                           retrieval_fixture: $prefix})
        CREATE (e)-[:WORKS_ON """ + _ASSIGNMENT + """]->(p)
        FOREACH (_ IN CASE WHEN ordinal = 999 + $valid_count THEN [1] ELSE [] END | CREATE (e)-[:MANAGES]->(p))
        WITH DISTINCT p
        CREATE (:Wrong {employee_id: $prefix + 'zz', retrieval_fixture: $prefix})-[:WORKS_ON]->(p)
    """, valid_count=valid_count)
    session, prefix = constrained_graph
    result = get_project_staffing(session, prefix + "p")
    assert result == get_project_staffing(session, prefix + "p")
    assert result.owner.department.name == "Finance"
    assert result.owner.evidence.relationship_type == "OWNS"
    assert result.manager.employee.employee_id == prefix + str(999 + valid_count)
    assert result.manager.evidence.relationship_type == "MANAGES"
    assert result.project.status == "cancelled"
    assert len(result.assignments) == 100
    assert result.truncated == (valid_count == 101)
    assert result.assignments[-1].employee.employee_id == prefix + "1099"
    assert result.assignments[0].start_date.isoformat() == "2026-01-01"
    assert {issue.code for issue in result.issues} == {IssueCode.MALFORMED_ENDPOINT}
    assert "private@example.invalid" not in repr(result)


@pytest.mark.neo4j_live
def test_staffing_reports_out_of_range_dates_and_rejects_strings(constrained_graph):
    _run(constrained_graph, """
        CREATE (p:Project {project_id: $prefix + 'p', name: 'Payroll', status: 'active', retrieval_fixture: $prefix})
        WITH p UNWIND ['unrepresentable', 'string'] AS kind
        CREATE (e:Employee {employee_id: $prefix + kind, first_name: 'Ada', last_name: 'Ng',
                            job_title: 'Engineer', retrieval_fixture: $prefix})
        CREATE (e)-[a:WORKS_ON {role: 'Engineer', allocation_percentage: 25.0,
                               end_date: date('2026-02-01')}]->(p)
        SET a.start_date = CASE WHEN kind = 'string' THEN '2026-01-01' ELSE date({year: 0, month: 1, day: 1}) END
    """)
    session, prefix = constrained_graph
    result = get_project_staffing(session, prefix + "p")
    assert result.lookup == LookupStatus.FOUND and not result.assignments
    assert next(issue.count for issue in result.issues if issue.code == IssueCode.MALFORMED_PROPERTIES) == 2


@pytest.mark.neo4j_live
def test_staffing_preserves_valid_assignments_with_unhydratable_properties(constrained_graph):
    _run(constrained_graph, """
        CREATE (p:Project {project_id: $prefix + 'p', name: 'Payroll', status: 'active', retrieval_fixture: $prefix})
        CREATE (:Department {department_id: $prefix + 'd', name: 'Finance',
                             retrieval_fixture: $prefix})-[:OWNS]->(p)
        WITH p
        UNWIND ['integer', 'float', 'role', 'allocation', 'endpoint', 'string', 'boolean', 'duplicate'] AS kind
        CREATE (e:Employee {employee_id: $prefix + kind, first_name: 'Ada', last_name: 'Ng',
                            job_title: 'Engineer', retrieval_fixture: $prefix})
        CREATE (e)-[a:WORKS_ON """ + _ASSIGNMENT + """]->(p)
        WITH p, e, a, kind, date({year: 10000, month: 1, day: 1}) AS bad
        FOREACH (_ IN CASE kind WHEN 'integer' THEN [1] ELSE [] END |
            SET a.allocation_percentage = 25 CREATE (e)-[:MANAGES]->(p))
        FOREACH (_ IN CASE kind WHEN 'role' THEN [1] ELSE [] END | SET a.role = bad)
        FOREACH (_ IN CASE kind WHEN 'allocation' THEN [1] ELSE [] END | SET a.allocation_percentage = bad)
        FOREACH (_ IN CASE kind WHEN 'endpoint' THEN [1] ELSE [] END | SET e.first_name = bad)
        FOREACH (_ IN CASE kind WHEN 'string' THEN [1] ELSE [] END | SET a.allocation_percentage = '25')
        FOREACH (_ IN CASE kind WHEN 'boolean' THEN [1] ELSE [] END | SET a.allocation_percentage = true)
        FOREACH (_ IN CASE kind WHEN 'duplicate' THEN [1] ELSE [] END |
            SET a.role = bad CREATE (e)-[:WORKS_ON {role: bad}]->(p))
    """)
    session, prefix = constrained_graph
    result = get_project_staffing(session, prefix + "p")
    assert result.lookup == LookupStatus.FOUND
    assert result.owner.department.department_id == prefix + "d"
    assert result.manager.employee.employee_id == prefix + "integer"
    assert [(item.employee.employee_id, item.allocation_percentage) for item in result.assignments] == [
        (prefix + "float", 25.0), (prefix + "integer", 25.0),
    ]
    assert {issue.code: issue.count for issue in result.issues} == {
        IssueCode.DUPLICATE_EDGE: 1, IssueCode.MALFORMED_PROPERTIES: 5,
    }


@pytest.mark.parametrize("field", ["name", "status"])
@pytest.mark.neo4j_live
def test_project_anchor_rejects_unhydratable_properties(constrained_graph, field):
    _run(constrained_graph, f"""
        CREATE (p:Project {{project_id: $prefix + 'p', name: 'Payroll', status: 'active', retrieval_fixture: $prefix}})
        SET p.{field} = date({{year: 10000, month: 1, day: 1}})
    """)
    session, prefix = constrained_graph
    assert get_project_staffing(session, prefix + "p").lookup == LookupStatus.MALFORMED_ANCHOR
    assert get_recorded_skill_coverage(session, prefix + "p").lookup == LookupStatus.MALFORMED_ANCHOR


@pytest.mark.neo4j_live
@pytest.mark.neo4j_unconstrained
def test_staffing_rejects_ambiguous_stored_identifiers(unconstrained_graph):
    _run(unconstrained_graph, """
        CREATE (:Project {project_id: $prefix + 'ambiguous', retrieval_fixture: $prefix}),
               (:Project:Extra {project_id: $prefix + 'ambiguous', retrieval_fixture: $prefix}),
               (p:Project {project_id: $prefix + 'p', name: 'Payroll', status: 'active',
                           retrieval_fixture: $prefix}),
               (e:Employee {employee_id: $prefix + 'e', first_name: 'Ada', last_name: 'Ng',
                            job_title: 'Engineer', retrieval_fixture: $prefix}),
               (:Employee:Extra {employee_id: $prefix + 'e', retrieval_fixture: $prefix})
        CREATE (e)-[:MANAGES]->(p), (e)-[:WORKS_ON """ + _ASSIGNMENT + """]->(p)
    """)
    session, prefix = unconstrained_graph
    assert get_project_staffing(session, prefix + "ambiguous").lookup == LookupStatus.AMBIGUOUS_ANCHOR
    result = get_project_staffing(session, prefix + "p")
    assert result.manager is None and not result.assignments
    assert IssueCode.AMBIGUOUS_IDENTITY in {issue.code for issue in result.issues}


@pytest.mark.parametrize("depth", [0, 2, 16, 17])
@pytest.mark.neo4j_live
def test_reporting_chain_preserves_direction_and_checks_depth(constrained_graph, depth):
    _run(constrained_graph, """
        UNWIND range(0, $depth) AS i
        CREATE (:Employee {employee_id: $prefix + toString(i), first_name: 'Ada', last_name: 'Ng',
                           job_title: CASE WHEN i = $depth THEN 'CEO' ELSE 'Engineer' END,
                           retrieval_fixture: $prefix})
    """, depth=depth)
    if depth:
        _run(constrained_graph, """
            UNWIND range(0, $depth - 1) AS i
            MATCH (n:Employee {employee_id: $prefix + toString(i)}),
                  (m:Employee {employee_id: $prefix + toString(i + 1)})
            CREATE (n)-[:REPORTS_TO]->(m)
        """, depth=depth)
    session, prefix = constrained_graph
    result = get_management_chain(session, prefix + "0")
    assert result.termination == (ChainTermination.DEPTH_LIMIT if depth > 16 else ChainTermination.REACHED_CEO)
    assert tuple(
        (hop.evidence.source.business_id, hop.evidence.target.business_id) for hop in result.hops
    ) == tuple((prefix + str(i), prefix + str(i + 1)) for i in range(min(depth, 16)))
    ceo = get_management_chain(session, prefix + str(depth))
    assert ceo.hops == () and ceo.termination == ChainTermination.REACHED_CEO
    if depth == 17:
        scoped = session.execute_read(
            retrieval._management_chain, prefix + "0", include=lambda _, key: key != prefix + "17",
        )
        assert scoped.hops == result.hops and scoped.termination is None


@pytest.mark.parametrize(
    ("extra_label", "edge_setup", "expected"),
    [
        ("Wrong", "CREATE (a)-[:REPORTS_TO]->(b)", ChainTermination.MALFORMED_MANAGER),
        ("Employee", "REMOVE b.employee_id CREATE (a)-[:REPORTS_TO]->(b)", ChainTermination.MALFORMED_MANAGER),
        ("Wrong", "CREATE (a)-[:REPORTS_TO]->(c), (a)-[:REPORTS_TO]->(b)", ChainTermination.AMBIGUOUS_MANAGER),
        ("Employee", "CREATE (a)-[:REPORTS_TO]->(b), (a)-[:REPORTS_TO]->(c)", ChainTermination.AMBIGUOUS_MANAGER),
        ("Employee", "CREATE (a)-[:REPORTS_TO]->(b), (a)-[:REPORTS_TO]->(b)", ChainTermination.AMBIGUOUS_MANAGER),
        ("Employee", "CREATE (a)-[:REPORTS_TO]->(a)", ChainTermination.CYCLE),
        ("Employee", "CREATE (b)-[:REPORTS_TO]->(a)", ChainTermination.MISSING_MANAGER),
        ("Employee", "SET a.job_title = 'CEO' CREATE (a)-[:REPORTS_TO]->(b)", ChainTermination.CEO_HAS_MANAGER),
    ],
)
@pytest.mark.neo4j_live
def test_reporting_chain_rejects_corruption(constrained_graph, extra_label, edge_setup, expected):
    _run(constrained_graph, f"""
        CREATE (a:Employee {{employee_id: $prefix + 'a', first_name: 'Ada', last_name: 'Ng',
                             job_title: 'Engineer', retrieval_fixture: $prefix}}),
               (b:{extra_label} {{employee_id: $prefix + 'b', first_name: 'Ben', last_name: 'Ng',
                                  job_title: 'CEO', retrieval_fixture: $prefix}}),
               (c:Employee {{employee_id: $prefix + 'c', first_name: 'Cora', last_name: 'Ng',
                             job_title: 'Lead', retrieval_fixture: $prefix}})
        {edge_setup}
    """)
    session, prefix = constrained_graph
    result = get_management_chain(session, prefix + "a")
    assert result.termination == expected and not result.hops


@pytest.mark.neo4j_live
def test_reporting_chain_preserves_prefix_with_unhydratable_properties(constrained_graph):
    _run(constrained_graph, """
        WITH date({year: 10000, month: 1, day: 1}) AS bad
        CREATE (a:Employee {employee_id: $prefix + 'a', first_name: 'Ada', last_name: 'Ng',
                            job_title: 'Engineer', retrieval_fixture: $prefix}),
               (b:Employee {employee_id: $prefix + 'b', first_name: 'Ben', last_name: 'Ng',
                            job_title: 'Lead', retrieval_fixture: $prefix}),
               (c:Employee {employee_id: bad, first_name: 'Cora', last_name: 'Ng',
                            job_title: 'CEO', retrieval_fixture: $prefix}),
               (d:Employee {employee_id: $prefix + 'd', first_name: bad, last_name: 'Ng',
                            job_title: 'Engineer', retrieval_fixture: $prefix}),
               (a)-[:REPORTS_TO]->(b), (b)-[:REPORTS_TO]->(c)
    """)
    session, prefix = constrained_graph
    result = get_management_chain(session, prefix + "a")
    assert result.lookup == LookupStatus.FOUND
    assert result.termination == ChainTermination.MALFORMED_MANAGER
    assert [hop.manager.employee_id for hop in result.hops] == [prefix + "b"]
    assert get_management_chain(session, prefix + "d").lookup == LookupStatus.MALFORMED_ANCHOR
    with session.begin_transaction() as tx:
        manager_token = tx.run(
            "MATCH (b:Employee {employee_id: $id}) RETURN elementId(b) AS token", id=prefix + "b",
        ).single(strict=True)["token"]
        row = tx.run(retrieval._REPORTS_TO, token=manager_token).single(strict=True)
        # A driver can leave a failed hydration marker inside a map for Python to reject.
        assert row["node"]["id"] is None

    _run(constrained_graph, """
        MATCH (a:Employee {employee_id: $prefix + 'a'})-[:REPORTS_TO]->()-[:REPORTS_TO]->(c)
        CREATE (a)-[:REPORTS_TO]->(c)
    """)
    result = get_management_chain(session, prefix + "a")
    assert result.termination == ChainTermination.AMBIGUOUS_MANAGER and not result.hops


@pytest.mark.neo4j_live
@pytest.mark.neo4j_unconstrained
def test_reporting_chain_rejects_manager_with_disconnected_identity_duplicate(unconstrained_graph):
    _run(unconstrained_graph, """
        CREATE (e:Employee {employee_id: $prefix + 'e', first_name: 'Ada', last_name: 'Ng',
                            job_title: 'Engineer', retrieval_fixture: $prefix}),
               (m:Employee {employee_id: $prefix + 'm', first_name: 'Ben', last_name: 'Ng',
                            job_title: 'CEO', retrieval_fixture: $prefix}),
               (:Employee:Extra {employee_id: $prefix + 'm', retrieval_fixture: $prefix})
        CREATE (e)-[:REPORTS_TO]->(m)
    """)
    session, prefix = unconstrained_graph
    result = get_management_chain(session, prefix + "e")
    assert result.termination == ChainTermination.AMBIGUOUS_IDENTITY and not result.hops


@pytest.mark.parametrize("valid_count", [100, 101, 1000])
@pytest.mark.neo4j_live
def test_coverage_assesses_full_scope_before_sorting_and_capping(constrained_graph, valid_count):
    _run(constrained_graph, """
        CREATE (p:Project {project_id: $prefix + 'p', name: 'Payroll', status: 'planned',
                           retrieval_fixture: $prefix}),
               (a:Skill {skill_id: $prefix + 'a', name: 'API', retrieval_fixture: $prefix}),
               (b:Skill {skill_id: $prefix + 'b', name: 'SQL', retrieval_fixture: $prefix})
        CREATE (p)-[:REQUIRES_SKILL {required_proficiency: 'expert'}]->(b),
               (p)-[:REQUIRES_SKILL {required_proficiency: 'intermediate'}]->(a)
        WITH a, b UNWIND range(1000, 999 + $valid_count) AS i
        CREATE (e:Employee {employee_id: $prefix + toString(i), first_name: 'Ada', last_name: 'Ng',
                            job_title: 'Engineer', employment_status: 'active', retrieval_fixture: $prefix})
        CREATE (e)-[:HAS_SKILL {proficiency: 'advanced'}]->(a), (e)-[:HAS_SKILL {proficiency: 'expert'}]->(b)
        WITH DISTINCT a, b
        UNWIND [
            {id: '00-low', status: 'active', level: 'beginner', other: true},
            {id: '01-partial', status: 'active', level: 'expert', other: false},
            {id: '02-inactive', status: 'inactive', level: 'expert', other: true},
            {id: 'z-duplicate', status: 'active', level: 'expert', other: true},
            {id: 'zz-invalid', status: 'active', level: 'unknown', other: true}
        ] AS candidate
        CREATE (e:Employee {employee_id: $prefix + candidate.id, first_name: 'Ada', last_name: 'Ng',
                            job_title: 'Engineer', employment_status: candidate.status, retrieval_fixture: $prefix})
        CREATE (e)-[:HAS_SKILL {proficiency: candidate.level}]->(a)
        FOREACH (_ IN CASE WHEN candidate.other THEN [1] ELSE [] END |
            CREATE (e)-[:HAS_SKILL {proficiency: 'expert'}]->(b))
        FOREACH (_ IN CASE WHEN candidate.id = 'z-duplicate' THEN [1] ELSE [] END |
            CREATE (e)-[:HAS_SKILL]->(a))
        WITH DISTINCT a
        CREATE (:Wrong {employee_id: $prefix + 'wrong', retrieval_fixture: $prefix})
               -[:HAS_SKILL {proficiency: 'expert'}]->(a),
               (:Employee {retrieval_fixture: $prefix})-[:HAS_SKILL {proficiency: 'expert'}]->(a)
    """, valid_count=valid_count)
    session, prefix = constrained_graph
    result = get_recorded_skill_coverage(session, prefix + "p")
    assert result.assessment == CoverageAssessment.ASSESSED
    assert result.truncated == (valid_count > 100)
    assert tuple(item.employee.employee_id for item in result.candidates) == tuple(
        prefix + str(i) for i in range(1000, 1100)
    )
    assert tuple(requirement.skill_id for requirement in result.requirements) == (prefix + "a", prefix + "b")
    first = result.candidates[0].skills[0]
    assert first.recorded_proficiency == "advanced" and first.requirement.required_proficiency == "intermediate"
    assert first.evidence.source.business_id == prefix + "1000"
    assert first.requirement.evidence.source.business_id == prefix + "p"
    assert first.evidence.target == first.requirement.evidence.target
    assert {issue.code for issue in result.issues} == {
        IssueCode.DUPLICATE_EDGE, IssueCode.MALFORMED_PROPERTIES, IssueCode.MALFORMED_ENDPOINT,
    }


@pytest.mark.parametrize("count", [0, 50, 51])
@pytest.mark.neo4j_live
def test_skill_requirement_edge_boundaries(constrained_graph, count):
    _run(constrained_graph, """
        CREATE (p:Project {project_id: $prefix + 'p', name: 'Payroll', status: 'planned',
                           retrieval_fixture: $prefix})
        WITH p UNWIND range(1, $count) AS i
        CREATE (s:Skill {skill_id: $prefix + toString(i), name: 'Skill', retrieval_fixture: $prefix}),
               (p)-[r:REQUIRES_SKILL {required_proficiency: 'intermediate'}]->(s)
        FOREACH (_ IN CASE WHEN $count = 51 AND i = 1 THEN [1] ELSE [] END |
            SET r.required_proficiency = date({year: 10000, month: 1, day: 1}))
    """, count=count)
    session, prefix = constrained_graph
    result = get_recorded_skill_coverage(session, prefix + "p")
    assert result.assessment == {
        0: CoverageAssessment.INDETERMINATE,
        50: CoverageAssessment.ASSESSED,
        51: CoverageAssessment.REQUIREMENT_LIMIT,
    }[count]
    assert len(result.requirements) == (50 if count == 50 else 0)
    assert not result.candidates and not result.truncated


@pytest.mark.neo4j_live
def test_coverage_inspects_requirements_before_endpoint_or_level_filtering(constrained_graph):
    _run(constrained_graph, """
        CREATE (p:Project {project_id: $prefix + 'p', name: 'Payroll', status: 'planned',
                           retrieval_fixture: $prefix}),
               (s:Skill {skill_id: $prefix + 's', name: 'SQL', retrieval_fixture: $prefix}),
               (p)-[:REQUIRES_SKILL {required_proficiency: 'intermediate'}]->(s),
               (p)-[:REQUIRES_SKILL]->(s),
               (p)-[:REQUIRES_SKILL {required_proficiency: 'expert'}]->
                   (:Wrong {skill_id: $prefix + 'wrong', retrieval_fixture: $prefix})
    """)
    session, prefix = constrained_graph
    result = get_recorded_skill_coverage(session, prefix + "p")
    assert result.assessment == CoverageAssessment.INDETERMINATE
    assert not result.requirements and not result.candidates
    assert {issue.code for issue in result.issues} == {
        IssueCode.DUPLICATE_EDGE, IssueCode.MALFORMED_ENDPOINT, IssueCode.MALFORMED_PROPERTIES,
    }


@pytest.mark.parametrize("target", ["skill", "relationship"])
@pytest.mark.neo4j_live
def test_coverage_reports_unhydratable_requirements(constrained_graph, target):
    _run(constrained_graph, """
        WITH date({year: 10000, month: 1, day: 1}) AS bad
        CREATE (p:Project {project_id: $prefix + 'p', name: 'Payroll', status: 'active', retrieval_fixture: $prefix}),
               (s:Skill {skill_id: $prefix + 's', name: 'SQL', retrieval_fixture: $prefix}),
               (p)-[r:REQUIRES_SKILL {required_proficiency: 'intermediate'}]->(s)
        FOREACH (_ IN CASE $target WHEN 'skill' THEN [1] ELSE [] END | SET s.name = bad)
        FOREACH (_ IN CASE $target WHEN 'relationship' THEN [1] ELSE [] END | SET r.required_proficiency = bad)
    """, target=target)
    session, prefix = constrained_graph
    result = get_recorded_skill_coverage(session, prefix + "p")
    assert result.assessment == CoverageAssessment.INDETERMINATE
    assert not result.requirements and not result.candidates
    assert {issue.code: issue.count for issue in result.issues} == {IssueCode.MALFORMED_PROPERTIES: 1}


@pytest.mark.neo4j_live
def test_coverage_preserves_valid_candidates_with_unhydratable_properties(constrained_graph):
    _run(constrained_graph, """
        CREATE (p:Project {project_id: $prefix + 'p', name: 'Payroll', status: 'active', retrieval_fixture: $prefix}),
               (s:Skill {skill_id: $prefix + 's', name: 'SQL', retrieval_fixture: $prefix}),
               (p)-[:REQUIRES_SKILL {required_proficiency: 'intermediate'}]->(s)
        WITH s, date({year: 10000, month: 1, day: 1}) AS bad
        UNWIND ['valid', 'single', 'duplicate', 'status'] AS kind
        CREATE (e:Employee {employee_id: $prefix + kind, first_name: 'Ada', last_name: 'Ng',
                            job_title: 'Engineer', employment_status: 'active', retrieval_fixture: $prefix}),
               (e)-[r:HAS_SKILL {proficiency: 'advanced'}]->(s)
        FOREACH (_ IN CASE kind WHEN 'single' THEN [1] WHEN 'duplicate' THEN [1] ELSE [] END |
            SET r.proficiency = bad)
        FOREACH (_ IN CASE kind WHEN 'duplicate' THEN [1] ELSE [] END |
            CREATE (e)-[:HAS_SKILL {proficiency: bad}]->(s))
        FOREACH (_ IN CASE kind WHEN 'status' THEN [1] ELSE [] END | SET e.employment_status = bad)
    """)
    session, prefix = constrained_graph
    result = get_recorded_skill_coverage(session, prefix + "p")
    assert result.assessment == CoverageAssessment.ASSESSED
    assert [candidate.employee.employee_id for candidate in result.candidates] == [prefix + "valid"]
    assert result.candidates[0].skills[0].recorded_proficiency == "advanced"
    assert {issue.code: issue.count for issue in result.issues} == {
        IssueCode.DUPLICATE_EDGE: 1, IssueCode.MALFORMED_PROPERTIES: 2,
    }
    with session.begin_transaction() as tx:
        skill_token = tx.run(
            "MATCH (s:Skill {skill_id: $id}) RETURN elementId(s) AS token", id=prefix + "s",
        ).single(strict=True)["token"]
        proficiencies = {
            row["employee"]["id"]: row["skills"][0]["proficiency"]
            for row in tx.run(retrieval._SKILL_CANDIDATES, skill_tokens=[skill_token])
        }
    assert proficiencies[prefix + "valid"] == "advanced"
    assert proficiencies[prefix + "single"] is None
    assert proficiencies[prefix + "duplicate"] is None


@pytest.mark.neo4j_live
@pytest.mark.neo4j_unconstrained
def test_coverage_never_combines_distinct_employees_with_the_same_id(unconstrained_graph):
    _run(unconstrained_graph, """
        CREATE (p:Project {project_id: $prefix + 'p', name: 'Payroll', status: 'planned',
                           retrieval_fixture: $prefix}),
               (a:Skill {skill_id: $prefix + 'a', name: 'API', retrieval_fixture: $prefix}),
               (b:Skill {skill_id: $prefix + 'b', name: 'SQL', retrieval_fixture: $prefix}),
               (p)-[:REQUIRES_SKILL {required_proficiency: 'expert'}]->(a),
               (p)-[:REQUIRES_SKILL {required_proficiency: 'expert'}]->(b)
        WITH a, b UNWIND ['split', 'split', 'full', 'full', 'unique'] AS id
        CREATE (e:Employee {employee_id: $prefix + id, first_name: 'Ada', last_name: 'Ng',
                            job_title: 'Engineer', employment_status: 'active', retrieval_fixture: $prefix})
        WITH a, b, id, collect(e) AS employees
        WITH a, b, id, employees[0] AS first, employees[1] AS second
        CREATE (first)-[:HAS_SKILL {proficiency: 'expert'}]->(a)
        FOREACH (_ IN CASE WHEN id = 'split' THEN [1] ELSE [] END |
            CREATE (second)-[:HAS_SKILL {proficiency: 'expert'}]->(b))
        FOREACH (_ IN CASE WHEN id <> 'split' THEN [1] ELSE [] END |
            CREATE (first)-[:HAS_SKILL {proficiency: 'expert'}]->(b))
    """)
    session, prefix = unconstrained_graph
    result = get_recorded_skill_coverage(session, prefix + "p")
    assert result.assessment == CoverageAssessment.ASSESSED
    assert [candidate.employee.employee_id for candidate in result.candidates] == [prefix + "unique"]
    assert {issue.code for issue in result.issues} == {IssueCode.AMBIGUOUS_IDENTITY}


@pytest.mark.neo4j_live
@pytest.mark.neo4j_unconstrained
def test_coverage_never_uses_evidence_at_a_duplicate_skill_node(unconstrained_graph):
    _run(unconstrained_graph, """
        CREATE (p:Project {project_id: $prefix + 'p', name: 'Payroll', status: 'planned',
                           retrieval_fixture: $prefix}),
               (s:Skill {skill_id: $prefix + 's', name: 'SQL', retrieval_fixture: $prefix}),
               (other:Skill {skill_id: $prefix + 's', name: 'SQL duplicate', retrieval_fixture: $prefix}),
               (e:Employee {employee_id: $prefix + 'e', first_name: 'Ada', last_name: 'Ng',
                            job_title: 'Engineer', employment_status: 'active', retrieval_fixture: $prefix}),
               (p)-[:REQUIRES_SKILL {required_proficiency: 'intermediate'}]->(s),
               (e)-[:HAS_SKILL {proficiency: 'expert'}]->(other)
    """)
    session, prefix = unconstrained_graph
    result = get_recorded_skill_coverage(session, prefix + "p")
    assert result.assessment == CoverageAssessment.INDETERMINATE and not result.candidates
    assert {issue.code for issue in result.issues} == {IssueCode.AMBIGUOUS_IDENTITY}


def _recorded_edge(edge: Relationship):
    return (edge.source_type, edge.source_id), edge.relationship_type, (edge.target_type, edge.target_id)


def _retrieved_edge(edge: EdgeEvidence):
    return (
        (edge.source.label, edge.source.business_id),
        edge.relationship_type,
        (edge.target.label, edge.target.business_id),
    )


def _assert_dataset_skill_coverage(
    coverage: RecordedSkillCoverageResult, dataset: SyntheticDataset, project_id: str, assigned_ids: set[str],
):
    requirements = sorted(
        (edge for edge in dataset.relationships if edge.relationship_type == "REQUIRES_SKILL"
         and edge.source_id == project_id),
        key=lambda edge: edge.target_id,
    )
    assert requirements
    recorded_skills = {
        (edge.source_id, edge.target_id): edge for edge in dataset.relationships if edge.relationship_type == "HAS_SKILL"
    }
    proficiency_order = ("beginner", "intermediate", "advanced", "expert")
    expected = {}
    for employee in dataset.entities:
        if employee.entity_type != "Employee" or employee.employment_status != "active":
            continue
        evidence = []
        for requirement in requirements:
            skill = recorded_skills.get((employee.employee_id, requirement.target_id))
            required_level = requirement.properties["required_proficiency"]
            if skill is None or proficiency_order.index(skill.properties["proficiency"]) < proficiency_order.index(
                required_level
            ):
                break
            evidence.append((
                requirement.target_id, required_level, skill.properties["proficiency"],
                _recorded_edge(requirement), _recorded_edge(skill),
            ))
        else:
            expected[employee.employee_id] = tuple(evidence)

    assert expected.keys() - assigned_ids, "the smoke fixture must include an unassigned qualifier"
    assert coverage.lookup == LookupStatus.FOUND and coverage.assessment == CoverageAssessment.ASSESSED
    assert not coverage.issues and not coverage.truncated
    assert tuple(
        (requirement.skill_id, requirement.required_proficiency, _retrieved_edge(requirement.evidence))
        for requirement in coverage.requirements
    ) == tuple(
        (edge.target_id, edge.properties["required_proficiency"], _recorded_edge(edge)) for edge in requirements
    )
    assert tuple(
        (candidate.employee.employee_id, tuple(
            (skill.requirement.skill_id, skill.requirement.required_proficiency, skill.recorded_proficiency,
             _retrieved_edge(skill.requirement.evidence), _retrieved_edge(skill.evidence))
            for skill in candidate.skills
        ))
        for candidate in coverage.candidates
    ) == tuple(sorted(expected.items()))


@pytest.fixture
def completed_dataset(constrained_graph):
    session, prefix = constrained_graph
    config = load_synthetic_data_config()
    generated = generate_initial_dataset(config)
    dataset = SyntheticDataset(
        [
            item.model_copy(update={field: prefix + getattr(item, field)})
            for item in generated.entities
            for field in [ENTITY_ID_FIELDS[item.entity_type]]
        ],
        [
            edge.model_copy(update={"source_id": prefix + edge.source_id, "target_id": prefix + edge.target_id})
            for edge in generated.relationships
        ],
    )
    with _imported_fixture(session, dataset):
        ingest_dataset(session, dataset, config.reference_date)
        yield session, prefix, dataset


@pytest.mark.neo4j_live
@pytest.mark.parametrize(
    "tool, result_type, label, relationship, direction, anchor_attr",
    [
        (
            "get_employee_projects", rm.EmployeeProjectsResult,
            "Employee", "WORKS_ON", "source", "employee",
        ),
        (
            "get_employee_skills", rm.EmployeeSkillsResult,
            "Employee", "HAS_SKILL", "source", "employee",
        ),
        (
            "get_employee_technologies", rm.EmployeeTechnologiesResult,
            "Employee", "HAS_EXPERIENCE_WITH", "source", "employee",
        ),
        (
            "get_management_chain", rm.ManagementChainResult,
            "Employee", "REPORTS_TO", "source", "employee",
        ),
        (
            "get_direct_reports", rm.DirectReportsResult,
            "Employee", "REPORTS_TO", "target", "manager",
        ),
        (
            "get_employee_organization", rm.EmployeeOrganizationResult,
            "Employee", "WORKS_IN", "source", "employee",
        ),
        (
            "get_project_staffing", rm.ProjectStaffingResult,
            "Project", "WORKS_ON", "target", "project",
        ),
        (
            "get_project_dependencies", rm.ProjectDependenciesResult,
            "Project", "DEPENDS_ON", "source", "project",
        ),
        (
            "get_project_context", rm.ProjectContextResult,
            "Project", "USES_TECHNOLOGY", "source", "project",
        ),
        (
            "get_recorded_skill_coverage", rm.RecordedSkillCoverageResult,
            "Project", "REQUIRES_SKILL", "source", "project",
        ),
        (
            "get_department_organization", rm.DepartmentOrganizationResult,
            "Department", "LEADS", "target", "department",
        ),
    ],
)
def test_cross_layer_evidence_against_completed_dataset(
    completed_dataset, tool, result_type, label,
    relationship, direction, anchor_attr,
):
    session, _, dataset = completed_dataset

    # Select an anchor with recorded evidence for the requested operation.
    anchor_ids = sorted({
        getattr(edge, f"{direction}_id")
        for edge in dataset.relationships
        if edge.relationship_type == relationship
        and getattr(edge, f"{direction}_type") == label
    })
    assert anchor_ids
    anchor_id = anchor_ids[0]

    expected_edges = {
        _recorded_edge(edge)
        for edge in dataset.relationships
        if edge.relationship_type == relationship
        and getattr(edge, f"{direction}_id") == anchor_id
        and getattr(edge, f"{direction}_type") == label
    }

    intent = TargetIntent(tool, label, "id", anchor_id)
    call = ToolCall(
        "cross-layer",
        tool,
        {"reference_kind": "id", "reference": anchor_id},
    )

    result = dispatch_retrieval(
        session, call, intent=intent, evidence=EvidenceLedger(),
    )

    assert type(result) is result_type
    assert result.lookup == LookupStatus.FOUND

    anchor = getattr(result, anchor_attr)
    assert anchor is not None
    assert getattr(anchor, ENTITY_ID_FIELDS[label]) == anchor_id

    payload = prepare_evidence(result).payload
    assert payload["lookup"] == LookupStatus.FOUND.value
    assert payload["issues"] == []

    anchors = [
        record["fact"]["identity"]
        for record in payload["records"]
        if record["collection"] == "anchor"
    ]
    assert len(anchors) == 1
    assert anchors[0]["label"] == label
    assert anchors[0]["business_id"] == anchor_id

    # Compare projected relationships against independently recorded data.
    projected_edges = set()
    for record in payload["records"]:
        fact = record["fact"]
        for key in ("edge", "requirement_edge", "recorded_edge"):
            if key not in fact:
                continue
            edge = fact[key]
            projected_edges.add((
                (edge["source"]["label"], edge["source"]["business_id"]),
                edge["relationship_type"],
                (edge["target"]["label"], edge["target"]["business_id"]),
            ))

    recorded_edges = {
        _recorded_edge(edge) for edge in dataset.relationships
    }
    assert projected_edges <= recorded_edges
    assert projected_edges & expected_edges


@pytest.mark.neo4j_live
def test_retrieval_against_completed_dataset(completed_dataset):
    session, prefix, dataset = completed_dataset
    project = next(entity for entity in dataset.entities if entity.entity_type == "Project")
    project_edges = [edge for edge in dataset.relationships if edge.target_id == project.project_id]
    assigned_ids = {edge.source_id for edge in project_edges if edge.relationship_type == "WORKS_ON"}
    staffing = get_project_staffing(session, project.project_id)
    assert not staffing.issues and not staffing.truncated
    assert staffing.owner.department.department_id == next(
        edge.source_id for edge in project_edges if edge.relationship_type == "OWNS"
    )
    assert staffing.manager.employee.employee_id == next(
        edge.source_id for edge in project_edges if edge.relationship_type == "MANAGES"
    )
    assert tuple(item.employee.employee_id for item in staffing.assignments) == tuple(sorted(assigned_ids))

    chain = get_management_chain(session, prefix + "EMP-000002")
    assert chain.termination == ChainTermination.REACHED_CEO
    assert chain.hops[-1].manager.employee_id == prefix + "EMP-000001"

    coverage = get_recorded_skill_coverage(session, project.project_id)
    _assert_dataset_skill_coverage(coverage, dataset, project.project_id, assigned_ids)


@pytest.mark.neo4j_live
def test_project_dependencies_and_project_context_against_completed_dataset(completed_dataset):
    session, _, dataset = completed_dataset
    for project in (entity for entity in dataset.entities if entity.entity_type == "Project"):
        identifier = project.project_id
        outgoing = [edge for edge in dataset.relationships if edge.source_id == identifier]
        incoming = [edge for edge in dataset.relationships if edge.target_id == identifier]

        def ids(edges, kind, field):
            return sorted(getattr(edge, field) for edge in edges if edge.relationship_type == kind)

        dependencies = retrieval.get_project_dependencies(session, identifier)
        context = retrieval.get_project_context(session, identifier)
        assert dependencies.lookup == context.lookup == LookupStatus.FOUND
        assert dependencies.project == context.project == retrieval.ProjectSummary(identifier, project.name, project.status)
        assert dependencies.issues == context.issues == ()
        assert not dependencies.prerequisites_truncated and not dependencies.dependents_truncated
        assert not context.clients_truncated and not context.technologies_truncated and not context.requirements_truncated
        assert [item.project.project_id for item in dependencies.prerequisites] == ids(outgoing, "DEPENDS_ON", "target_id")
        assert [item.project.project_id for item in dependencies.dependents] == ids(incoming, "DEPENDS_ON", "source_id")
        assert context.details == retrieval.ProjectDetails(
            project.description, project.priority, project.start_date, project.end_date,
        )
        assert [context.owner.department.department_id] == ids(incoming, "OWNS", "source_id")
        assert [item.client_id for item in context.clients] == ids(outgoing, "DELIVERED_FOR", "target_id")
        assert [item.technology_id for item in context.technologies] == ids(outgoing, "USES_TECHNOLOGY", "target_id")
        assert {item.skill_id: item.required_proficiency for item in context.requirements} == {
            edge.target_id: edge.properties["required_proficiency"]
            for edge in outgoing if edge.relationship_type == "REQUIRES_SKILL"
        }


@pytest.mark.neo4j_live
def test_project_dependencies_and_project_context_handle_malformed_records(constrained_graph):
    _run(constrained_graph, """
        CREATE (p:Project {project_id: $prefix + 'p', retrieval_fixture: $prefix, name: 'Project',
                          status: 'cancelled', description: point({x: 1, y: 2}), priority: 'high',
                          start_date: datetime('2026-01-01T00:00:00Z'), end_date: date('2026-02-01'),
                          budget: point({x: 1, y: 2}), currency: ['USD']}),
               (q:Project {project_id: $prefix + 'q', retrieval_fixture: $prefix, name: 'Neighbor', status: 'planned'}),
               (r:Project {project_id: $prefix + 'r', retrieval_fixture: $prefix, name: 'Indirect', status: 'active'}),
               (s:Skill {skill_id: $prefix + 's', retrieval_fixture: $prefix, name: 'Skill'}),
               (t:Technology {technology_id: $prefix + 't', retrieval_fixture: $prefix, name: 'Tech', category: 5}),
               (d:Department {department_id: $prefix + 'd', retrieval_fixture: $prefix, name: 'Owner'}),
               (bad {retrieval_fixture: $prefix}),
               (p)-[:DEPENDS_ON]->(q), (q)-[:DEPENDS_ON]->(p), (q)-[:DEPENDS_ON]->(r),
               (p)-[:DEPENDS_ON]->(p), (p)-[:DEPENDS_ON]->(p), (p)-[:DEPENDS_ON]->(bad),
               (p)-[:REQUIRES_SKILL {required_proficiency: ['advanced']}]->(s),
               (p)-[:USES_TECHNOLOGY]->(t), (d)-[:OWNS]->(p), (bad)-[:OWNS]->(p)
        WITH p
        UNWIND range(0, 100) AS i
        CREATE (c:Client {client_id: $prefix + 'client-' + right('00' + toString(i), 3),
                          name: 'Client', industry: 'Industry', country: 'Country', retrieval_fixture: $prefix}),
               (p)-[:DELIVERED_FOR]->(c)
    """)
    session, prefix = constrained_graph
    project_id = prefix + "p"
    dependencies = retrieval.get_project_dependencies(session, project_id)
    assert [item.project.project_id for item in dependencies.prerequisites] == [prefix + "q"]
    assert [item.project.project_id for item in dependencies.dependents] == [prefix + "q"]
    assert dependencies.prerequisites[0].evidence.source.business_id == project_id
    assert dependencies.dependents[0].evidence.target.business_id == project_id
    assert dependencies.issues == (
        DataIssue(IssueCode.DUPLICATE_EDGE, 1), DataIssue(IssueCode.INVALID_DEPENDENCY_EDGE, 1),
        DataIssue(IssueCode.MALFORMED_ENDPOINT, 1),
    )
    context = retrieval.get_project_context(session, project_id)
    assert context.details == retrieval.ProjectDetails(None, "high", None, None)
    assert [item.client_id for item in context.clients] == [f"{prefix}client-{i:03}" for i in range(100)]
    assert context.clients_truncated and not context.technologies_truncated and not context.requirements_truncated
    assert context.owner is None and context.technologies == context.requirements == ()
    assert context.issues == (
        DataIssue(IssueCode.CONFLICTING_EDGES, 1), DataIssue(IssueCode.MALFORMED_ENDPOINT, 1),
        DataIssue(IssueCode.MALFORMED_PROPERTIES, 4),
    )
    anchor = session.run(retrieval._PROJECT_CONTEXT_ANCHOR, id=project_id).single()["node"]
    assert anchor.keys() == {
        "token", "labels", "id", "name", "status", "description", "priority", "start_date", "end_date",
    }
    assert anchor["id"] == project_id

    _run(constrained_graph, """
        MATCH (c:Client {client_id: $prefix + 'client-000'})
        REMOVE c.country SET c.industry = 42
    """)
    local = retrieval.get_project_context(session, project_id)
    assert not local.clients_truncated and local.clients[0].client_id == prefix + "client-001"
    scoped = session.execute_read(retrieval._project_context, project_id, client_field=lambda *_: False)
    assert scoped.clients_truncated and scoped.clients[0].client_id == prefix + "client-000"
    assert scoped.clients[0].industry is scoped.clients[0].country is None


@pytest.mark.neo4j_live
@pytest.mark.neo4j_unconstrained
def test_project_dependencies_and_project_context_reject_duplicate_identities(unconstrained_graph):
    _run(unconstrained_graph, """
        CREATE (p:Project {project_id: $prefix + 'p', retrieval_fixture: $prefix, name: 'Project', status: 'active',
                           description: 'Delivery', priority: 'medium', start_date: date('2026-01-01'),
                           end_date: date('2026-01-02')}),
               (q:Project {project_id: $prefix + 'q', retrieval_fixture: $prefix, name: 'Neighbor', status: 'active'}),
               (:Project:Extra {project_id: $prefix + 'q', retrieval_fixture: $prefix}),
               (c:Client {client_id: $prefix + 'c', retrieval_fixture: $prefix, name: 'Client',
                          industry: 'Industry', country: 'Country'}),
               (:Client:Extra {client_id: $prefix + 'c', retrieval_fixture: $prefix}),
               (p)-[:DEPENDS_ON]->(q), (p)-[:DELIVERED_FOR]->(c)
    """)
    session, prefix = unconstrained_graph
    assert retrieval.get_project_dependencies(session, prefix + "q").lookup == LookupStatus.AMBIGUOUS_ANCHOR
    assert retrieval.get_project_context(session, prefix + "q").lookup == LookupStatus.AMBIGUOUS_ANCHOR
    dependencies = retrieval.get_project_dependencies(session, prefix + "p")
    assert dependencies.prerequisites == dependencies.dependents == ()
    assert dependencies.issues == (DataIssue(IssueCode.AMBIGUOUS_IDENTITY, 1),)
    context = retrieval.get_project_context(session, prefix + "p")
    assert context.clients == ()
    assert context.issues == (
        DataIssue(IssueCode.AMBIGUOUS_IDENTITY, 1), DataIssue(IssueCode.MISSING_OWNER, 1),
        DataIssue(IssueCode.MISSING_REQUIREMENTS, 1), DataIssue(IssueCode.MISSING_TECHNOLOGIES_USED, 1),
    )


@pytest.mark.neo4j_live
def test_organization_retrieval_against_completed_dataset(completed_dataset):
    session, _, dataset = completed_dataset
    for entity in dataset.entities:
        if entity.entity_type == "Employee":
            reports = retrieval.get_direct_reports(session, entity.employee_id)
            assert reports.lookup == LookupStatus.FOUND and not reports.issues
            assert reports.manager.employee_id == entity.employee_id
            expected_reports = sorted(
                _recorded_edge(edge) for edge in dataset.relationships
                if edge.target_id == entity.employee_id and edge.relationship_type == "REPORTS_TO"
            )
            assert [_retrieved_edge(item.evidence) for item in reports.reports] == expected_reports[:100]
            assert reports.truncated == (len(expected_reports) > 100)
            result = retrieval.get_employee_organization(session, entity.employee_id)
            assert result.lookup == LookupStatus.FOUND and not result.issues
            assert result.employee == reports.manager
            assert {_retrieved_edge(result.department.evidence), _retrieved_edge(result.office.evidence)} == {
                _recorded_edge(edge) for edge in dataset.relationships
                if edge.source_id == entity.employee_id and edge.relationship_type in {"WORKS_IN", "BASED_AT"}
            }
        elif entity.entity_type == "Department":
            result = retrieval.get_department_organization(session, entity.department_id)
            assert result.lookup == LookupStatus.FOUND and not result.issues
            assert result.department == retrieval.DepartmentSummary(entity.department_id, entity.name)
            assert _retrieved_edge(result.leader.evidence) == next(
                _recorded_edge(edge) for edge in dataset.relationships
                if edge.target_id == entity.department_id and edge.relationship_type == "LEADS"
            )
            for kind, collection, anchor_field, truncated in (
                ("WORKS_IN", result.members, "target_id", result.members_truncated),
                ("LOCATED_AT", result.offices, "source_id", result.offices_truncated),
                ("OWNS", result.projects, "source_id", result.projects_truncated),
            ):
                expected = sorted(
                    _recorded_edge(edge) for edge in dataset.relationships
                    if edge.relationship_type == kind and getattr(edge, anchor_field) == entity.department_id
                )
                assert [_retrieved_edge(item.evidence) for item in collection] == expected[:100]
                assert truncated == (len(expected) > 100)


@pytest.mark.neo4j_live
def test_direct_reports_rejects_competing_and_malformed_evidence(constrained_graph):
    _run(constrained_graph, """
        UNWIND ['anchor', 'valid', 'grandchild', 'reverse', 'conflict', 'duplicate', 'ceo', 'bad'] AS id
        CREATE (:Employee {employee_id: $prefix + id, first_name: 'Ada', last_name: 'Ng',
                           job_title: 'Engineer', retrieval_fixture: $prefix})
    """)
    _run(constrained_graph, """
        MATCH (a:Employee {employee_id: $prefix + 'anchor'}),
              (v:Employee {employee_id: $prefix + 'valid'}),
              (g:Employee {employee_id: $prefix + 'grandchild'}),
              (r:Employee {employee_id: $prefix + 'reverse'}),
              (c:Employee {employee_id: $prefix + 'conflict'}),
              (d:Employee {employee_id: $prefix + 'duplicate'}),
              (ceo:Employee {employee_id: $prefix + 'ceo'}),
              (b:Employee {employee_id: $prefix + 'bad'})
        CREATE (v)-[:REPORTS_TO]->(a), (g)-[:REPORTS_TO]->(v), (a)-[:REPORTS_TO]->(r),
               (c)-[:REPORTS_TO]->(a),
               (c)-[:REPORTS_TO]->(:Unexpected {retrieval_fixture: $prefix}),
               (d)-[:REPORTS_TO]->(a), (d)-[:REPORTS_TO]->(a),
               (ceo)-[:REPORTS_TO]->(a), (a)-[:REPORTS_TO]->(a), (b)-[:REPORTS_TO]->(a),
               (v)-[:WORKS_IN]->(:Department {department_id: $prefix + 'engineering', retrieval_fixture: $prefix}),
               (a)-[:WORKS_IN]->(:Department {department_id: $prefix + 'sales', retrieval_fixture: $prefix})
        SET ceo.job_title = 'CEO', b.first_name = date({year: 10000, month: 1, day: 1})
    """)
    session, prefix = constrained_graph
    result = retrieval.get_direct_reports(session, prefix + "anchor")
    assert [item.employee.employee_id for item in result.reports] == [prefix + "valid"]
    # The self-report also has a different manager via the reverse-direction edge.
    assert result.issues == (
        DataIssue(IssueCode.CONFLICTING_EDGES, 2), DataIssue(IssueCode.DUPLICATE_EDGE, 1),
        DataIssue(IssueCode.INVALID_REPORTING_EDGE, 2), DataIssue(IssueCode.MALFORMED_PROPERTIES, 1),
    )
    assert get_management_chain(session, prefix + "ceo").termination == ChainTermination.CEO_HAS_MANAGER


@pytest.mark.neo4j_live
@pytest.mark.parametrize(("membership", "leadership", "expected_issue"), [
    ("missing", "single", IssueCode.LEADER_MEMBERSHIP_MISMATCH),
    ("duplicate", "single", IssueCode.DUPLICATE_EDGE),
    ("conflicting", "single", IssueCode.CONFLICTING_EDGES),
    ("valid", "duplicate", IssueCode.DUPLICATE_EDGE),
    ("valid", "conflicting", IssueCode.CONFLICTING_EDGES),
    ("past_cap", "single", None),
])
def test_department_leadership_is_independent_of_roster(
    constrained_graph, membership, leadership, expected_issue,
):
    _run(constrained_graph, """
        CREATE (d:Department {department_id: $prefix + 'd', name: 'Engineering', retrieval_fixture: $prefix}),
               (e:Employee {employee_id: $prefix + 'z-leader', first_name: 'Ada', last_name: 'Ng',
                            job_title: 'Lead', retrieval_fixture: $prefix}),
               (d)-[:LOCATED_AT]->(:Office {office_id: $prefix + 'o', name: 'HQ', city: 'Oslo',
                                            country: 'Norway', retrieval_fixture: $prefix}),
               (e)-[:LEADS]->(d)
        FOREACH (_ IN CASE WHEN $membership <> 'missing' THEN [1] ELSE [] END | CREATE (e)-[:WORKS_IN]->(d))
        FOREACH (_ IN CASE WHEN $membership = 'duplicate' THEN [1] ELSE [] END | CREATE (e)-[:WORKS_IN]->(d))
        FOREACH (_ IN CASE WHEN $membership = 'conflicting' THEN [1] ELSE [] END |
            CREATE (e)-[:WORKS_IN]->(:Unexpected {retrieval_fixture: $prefix}))
        FOREACH (_ IN CASE WHEN $leadership = 'duplicate' THEN [1] ELSE [] END | CREATE (e)-[:LEADS]->(d))
        FOREACH (_ IN CASE WHEN $leadership = 'conflicting' THEN [1] ELSE [] END |
            CREATE (:Employee {employee_id: $prefix + 'other', first_name: 'Grace', last_name: 'Hopper',
                               job_title: 'Lead', retrieval_fixture: $prefix})-[:LEADS]->(d))
        FOREACH (i IN CASE WHEN $membership = 'past_cap' THEN range(1, 100) ELSE [] END |
            CREATE (:Employee {employee_id: $prefix + 'member-' + toString(i), first_name: 'Pat',
                               last_name: 'Lee', job_title: 'Engineer', retrieval_fixture: $prefix})-[:WORKS_IN]->(d))
    """, membership=membership, leadership=leadership)
    session, prefix = constrained_graph
    result = retrieval.get_department_organization(session, prefix + "d")
    assert result.projects == ()
    assert result.members_truncated == (membership == "past_cap")
    assert len(result.members) == {"valid": 1, "past_cap": 100}.get(membership, 0)
    issues = {expected_issue} if expected_issue else set()
    if leadership == "single":
        assert result.leader.employee.employee_id == prefix + "z-leader"
        assert _retrieved_edge(result.leader.evidence) == (
            ("Employee", prefix + "z-leader"), "LEADS", ("Department", prefix + "d"),
        )
        if membership in {"missing", "duplicate", "conflicting"}:
            issues.add(IssueCode.LEADER_MEMBERSHIP_MISMATCH)
    else:
        assert result.leader is None
    assert result.issues == tuple(DataIssue(code, 1) for code in sorted(issues))


@pytest.mark.neo4j_live
def test_organization_keeps_independent_locations_and_valid_owned_projects(constrained_graph):
    _run(constrained_graph, """
        CREATE (d:Department {department_id: $prefix + 'd', name: 'Engineering', retrieval_fixture: $prefix}),
               (shared:Office {office_id: $prefix + 'shared', name: 'HQ', city: 'Oslo',
                               country: 'Norway', retrieval_fixture: $prefix}),
               (e:Employee {employee_id: $prefix + 'e', first_name: 'Ada', last_name: 'Ng',
                            job_title: 'Engineer', retrieval_fixture: $prefix}),
               (other:Department {department_id: $prefix + 'other', name: 'Other', retrieval_fixture: $prefix}),
               (e)-[:WORKS_IN]->(d), (e)-[:WORKS_IN]->(other), (e)-[:BASED_AT]->(shared),
               (d)-[:LOCATED_AT]->(shared), (other)-[:LOCATED_AT]->(shared)
        WITH d
        UNWIND ['valid', 'conflict', 'bad'] AS id
        CREATE (d)-[:OWNS]->(p:Project {project_id: $prefix + id, name: id, status: 'cancelled',
                                        retrieval_fixture: $prefix})
        FOREACH (_ IN CASE WHEN id = 'conflict' THEN [1] ELSE [] END |
            CREATE (:Unexpected {retrieval_fixture: $prefix})-[:OWNS]->(p))
        FOREACH (_ IN CASE WHEN id = 'bad' THEN [1] ELSE [] END |
            SET p.status = date({year: 10000, month: 1, day: 1}))
    """)
    session, prefix = constrained_graph
    employee = retrieval.get_employee_organization(session, prefix + "e")
    assert employee.department is None
    assert employee.office.office.office_id == prefix + "shared"
    assert employee.issues == (DataIssue(IssueCode.CONFLICTING_EDGES, 1),)
    department = retrieval.get_department_organization(session, prefix + "d")
    assert department.leader is None and department.members == ()
    assert [item.office for item in department.offices] == [employee.office.office]
    assert [(item.project.project_id, item.project.status) for item in department.projects] == [
        (prefix + "valid", "cancelled"),
    ]
    assert department.issues == (
        DataIssue(IssueCode.CONFLICTING_EDGES, 2), DataIssue(IssueCode.MALFORMED_PROPERTIES, 1),
        DataIssue(IssueCode.MISSING_DEPARTMENT_LEADER, 1),
    )
    other = retrieval.get_department_organization(session, prefix + "other")
    assert [item.office for item in other.offices] == [employee.office.office]
    assert other.projects == ()


@pytest.mark.neo4j_live
@pytest.mark.neo4j_unconstrained
def test_organization_rejects_duplicate_anchors_and_disconnected_endpoint_peers(unconstrained_graph):
    _run(unconstrained_graph, """
        CREATE (m:Employee {employee_id: $prefix + 'manager', first_name: 'Ada', last_name: 'Ng',
                            job_title: 'Lead', retrieval_fixture: $prefix}),
               (e:Employee {employee_id: $prefix + 'employee', first_name: 'Pat', last_name: 'Lee',
                            job_title: 'CEO', retrieval_fixture: $prefix}),
               (:Employee:Extra {employee_id: $prefix + 'employee', retrieval_fixture: $prefix}),
               (d:Department {department_id: $prefix + 'd', name: 'Engineering', retrieval_fixture: $prefix}),
               (duplicate:Department {department_id: $prefix + 'duplicate', name: 'Other',
                                      retrieval_fixture: $prefix}),
               (:Department:Extra {department_id: $prefix + 'duplicate', retrieval_fixture: $prefix}),
               (o:Office {office_id: $prefix + 'o', name: 'HQ', city: 'Oslo', country: 'Norway',
                          retrieval_fixture: $prefix}),
               (:Office:Extra {office_id: $prefix + 'o', retrieval_fixture: $prefix}),
               (p:Project {project_id: $prefix + 'p', name: 'Project', status: 'active', retrieval_fixture: $prefix}),
               (:Project:Extra {project_id: $prefix + 'p', retrieval_fixture: $prefix}),
               (e)-[:REPORTS_TO]->(m), (e)-[:WORKS_IN]->(d), (e)-[:LEADS]->(d),
               (m)-[:WORKS_IN]->(duplicate), (m)-[:BASED_AT]->(o), (d)-[:LOCATED_AT]->(o), (d)-[:OWNS]->(p)
    """)
    session, prefix = unconstrained_graph
    assert retrieval.get_direct_reports(session, prefix + "employee").lookup == LookupStatus.AMBIGUOUS_ANCHOR
    assert retrieval.get_employee_organization(session, prefix + "employee").lookup == LookupStatus.AMBIGUOUS_ANCHOR
    assert retrieval.get_department_organization(session, prefix + "duplicate").lookup == LookupStatus.AMBIGUOUS_ANCHOR
    reports = retrieval.get_direct_reports(session, prefix + "manager")
    assert reports.reports == ()
    assert reports.issues == (
        DataIssue(IssueCode.AMBIGUOUS_IDENTITY, 1),
        DataIssue(IssueCode.INVALID_REPORTING_EDGE, 1),
    )
    employee = retrieval.get_employee_organization(session, prefix + "manager")
    assert employee.office is None and employee.department is None
    assert employee.issues == (DataIssue(IssueCode.AMBIGUOUS_IDENTITY, 2),)
    department = retrieval.get_department_organization(session, prefix + "d")
    assert department.leader is None and department.members == department.offices == department.projects == ()
    assert department.issues == (DataIssue(IssueCode.AMBIGUOUS_IDENTITY, 4),)


@pytest.mark.neo4j_live
def test_employee_projects_against_completed_dataset(completed_dataset):
    session, prefix, dataset = completed_dataset
    employee_id = prefix + "EMP-000002"
    expected = sorted(
        (edge for edge in dataset.relationships if edge.source_id == employee_id and edge.relationship_type == "WORKS_ON"),
        key=lambda edge: edge.target_id,
    )
    assert expected
    resolved = retrieval.resolve_entity(session, "Employee", employee_id, match_by="id")
    assert resolved.status == EntityResolutionStatus.FOUND
    result = retrieval.get_employee_projects(session, resolved.candidates[0].identity.business_id)
    assert result.lookup == LookupStatus.FOUND and result.employee == resolved.candidates[0].summary
    assert not result.issues and not result.truncated
    assert [_retrieved_edge(item.evidence) for item in result.assignments] == [_recorded_edge(edge) for edge in expected]
    projects = {entity.project_id: entity for entity in dataset.entities if entity.entity_type == "Project"}
    for item, edge in zip(result.assignments, expected, strict=True):
        project = projects[edge.target_id]
        assert item.project == retrieval.ProjectSummary(project.project_id, project.name, project.status)
        assert item.role == edge.properties["role"]
        assert item.allocation_percentage == edge.properties["allocation_percentage"]
        assert item.start_date.isoformat() == edge.properties["start_date"]
        assert item.end_date.isoformat() == edge.properties["end_date"]


@pytest.mark.neo4j_live
def test_employee_projects_uses_outgoing_assignments_and_guards_properties(constrained_graph):
    session, prefix = constrained_graph
    _run(constrained_graph, """
        CREATE (:Employee {employee_id: $prefix + 'e', first_name: 'Ada', last_name: 'Ng',
                           job_title: 'Engineer', retrieval_fixture: $prefix})
        WITH 1 AS ignored
        UNWIND ['valid', 'managed', 'reversed', 'bad-date', 'bad-allocation', 'duplicate', 'bad-status'] AS suffix
        CREATE (:Project {project_id: $prefix + suffix, name: suffix, status: 'cancelled',
                          retrieval_fixture: $prefix})
    """)
    empty = retrieval.get_employee_projects(session, prefix + "e")
    assert empty.lookup == LookupStatus.FOUND and empty.assignments == empty.issues == ()
    _run(constrained_graph, f"""
        MATCH (e:Employee {{employee_id: $prefix + 'e'}}),
              (p:Project {{project_id: $prefix + 'valid'}}),
              (m:Project {{project_id: $prefix + 'managed'}}),
              (r:Project {{project_id: $prefix + 'reversed'}}),
              (d:Project {{project_id: $prefix + 'bad-date'}}),
              (a:Project {{project_id: $prefix + 'bad-allocation'}}),
              (x:Project {{project_id: $prefix + 'duplicate'}}),
              (s:Project {{project_id: $prefix + 'bad-status'}})
        CREATE (e)-[:WORKS_ON {_ASSIGNMENT}]->(p), (e)-[:MANAGES]->(m), (r)-[:WORKS_ON]->(e),
               (e)-[bad_date:WORKS_ON {_ASSIGNMENT}]->(d), (e)-[bad_allocation:WORKS_ON {_ASSIGNMENT}]->(a),
               (e)-[:WORKS_ON]->(x), (e)-[:WORKS_ON]->(x), (e)-[:WORKS_ON {_ASSIGNMENT}]->(s)
        SET bad_date.end_date = date({{year: 10000, month: 1, day: 1}}),
            bad_allocation.allocation_percentage = date({{year: 10000, month: 1, day: 1}}),
            s.status = 'unknown'
    """)
    result = retrieval.get_employee_projects(session, prefix + "e")
    assert [item.project.project_id for item in result.assignments] == [prefix + "valid"]
    assert result.assignments[0].project.status == "cancelled"
    assert result.issues == (DataIssue(IssueCode.DUPLICATE_EDGE, 1), DataIssue(IssueCode.MALFORMED_PROPERTIES, 3))


@pytest.mark.neo4j_live
@pytest.mark.neo4j_unconstrained
def test_employee_projects_rejects_disconnected_duplicate_identity(unconstrained_graph):
    session, prefix = unconstrained_graph
    _run(unconstrained_graph, f"""
        CREATE (e:Employee {{employee_id: $prefix + 'e', first_name: 'Ada', last_name: 'Ng',
                             job_title: 'Engineer', retrieval_fixture: $prefix}}),
               (p:Project {{project_id: $prefix + 'p', name: 'Payroll', status: 'active', retrieval_fixture: $prefix}}),
               (:Project:Extra {{project_id: $prefix + 'p', retrieval_fixture: $prefix}}),
               (e)-[:WORKS_ON {_ASSIGNMENT}]->(p)
    """)
    result = retrieval.get_employee_projects(session, prefix + "e")
    assert result.lookup == LookupStatus.FOUND and result.assignments == ()
    assert result.issues == (DataIssue(IssueCode.AMBIGUOUS_IDENTITY, 1),)


@pytest.fixture(params=[
    ("Skill", "HAS_SKILL", retrieval.get_employee_skills, "skills"),
    ("Technology", "HAS_EXPERIENCE_WITH", retrieval.get_employee_technologies, "technologies"),
], ids=["employee_skills", "employee_technologies"])
def employee_experience(request):
    return request.param


@pytest.mark.neo4j_live
def test_employee_experience_against_completed_dataset(completed_dataset, employee_experience):
    session, prefix, dataset = completed_dataset
    label, relationship, read, collection = employee_experience
    employee_id = prefix + "EMP-000002"
    expected = sorted(
        (edge for edge in dataset.relationships if edge.source_id == employee_id and edge.relationship_type == relationship),
        key=lambda edge: edge.target_id,
    )
    assert expected
    resolved = retrieval.resolve_entity(session, "Employee", employee_id, match_by="id")
    assert resolved.status == EntityResolutionStatus.FOUND
    result = read(session, resolved.candidates[0].identity.business_id)
    assert result.lookup == LookupStatus.FOUND and result.employee == resolved.candidates[0].summary
    assert not result.issues and not result.truncated
    items = getattr(result, collection)
    assert [_retrieved_edge(item.evidence) for item in items] == [_recorded_edge(edge) for edge in expected]
    catalog = {getattr(entity, ENTITY_ID_FIELDS[label]): entity for entity in dataset.entities if entity.entity_type == label}
    for item, edge in zip(items, expected, strict=True):
        entity = catalog[edge.target_id]
        assert (getattr(item, ENTITY_ID_FIELDS[label]), item.name, item.category) == (edge.target_id, entity.name, entity.category)
        assert item.years_experience == edge.properties["years_experience"]
        if label == "Skill":
            assert item.proficiency is retrieval.Proficiency(edge.properties["proficiency"])


@pytest.mark.neo4j_live
def test_employee_experience_uses_direct_edges_and_guards_properties(constrained_graph, employee_experience):
    session, prefix = constrained_graph
    label, relationship, read, collection = employee_experience
    id_field = ENTITY_ID_FIELDS[label]
    _run(constrained_graph, f"""
        CREATE (e:Employee {{employee_id: $prefix + 'e', first_name: 'Ada', last_name: 'Ng',
                            job_title: 'Engineer', retrieval_fixture: $prefix}}),
               (p:Project {{project_id: $prefix + 'p', retrieval_fixture: $prefix}}),
               (related:Skill {{skill_id: $prefix + 'related', name: 'Related', category: 'Catalog',
                                retrieval_fixture: $prefix}}),
               (skill:Skill {{skill_id: $prefix + 'project-skill', retrieval_fixture: $prefix}}),
               (tech:Technology {{technology_id: $prefix + 'project-tech', retrieval_fixture: $prefix}}),
               (associated:Technology {{technology_id: $prefix + 'skill-tech', retrieval_fixture: $prefix}}),
               (e)-[:WORKS_ON]->(p), (p)-[:REQUIRES_SKILL]->(skill), (p)-[:USES_TECHNOLOGY]->(tech),
               (e)-[:HAS_SKILL {{proficiency: 'expert', years_experience: 3}}]->(related),
               (related)-[:RELATED_TO]->(associated)
        WITH e
        UNWIND [{{suffix: 'valid', years: 0.5, category: 'Catalog'}},
                {{suffix: 'bad-years', years: date({{year: 10000, month: 1, day: 1}}), category: 'Catalog'}},
                {{suffix: 'bad-category', years: 1, category: date({{year: 10000, month: 1, day: 1}})}}] AS sample
        CREATE (item:{label} {{{id_field}: $prefix + sample.suffix, name: sample.suffix,
                              category: sample.category, retrieval_fixture: $prefix}}),
               (e)-[:{relationship} {{years_experience: sample.years, proficiency: 'advanced'}}]->(item)
    """)
    result = read(session, prefix + "e")
    assert result.lookup == LookupStatus.FOUND
    expected = ["related", "valid"] if label == "Skill" else ["valid"]
    items = getattr(result, collection)
    assert [getattr(item, id_field) for item in items] == [prefix + suffix for suffix in expected]
    assert items[-1].years_experience == 0.5
    assert result.issues == (DataIssue(IssueCode.MALFORMED_PROPERTIES, 2),)


@pytest.mark.neo4j_live
@pytest.mark.neo4j_unconstrained
def test_employee_experience_rejects_disconnected_duplicate_identity(unconstrained_graph, employee_experience):
    session, prefix = unconstrained_graph
    label, relationship, read, collection = employee_experience
    id_field = ENTITY_ID_FIELDS[label]
    _run(unconstrained_graph, f"""
        CREATE (e:Employee {{employee_id: $prefix + 'e', first_name: 'Ada', last_name: 'Ng',
                             job_title: 'Engineer', retrieval_fixture: $prefix}}),
               (item:{label} {{{id_field}: $prefix + 'duplicate', name: 'Recorded', category: 'Catalog',
                              retrieval_fixture: $prefix}}),
               (:{label}:Extra {{{id_field}: $prefix + 'duplicate', retrieval_fixture: $prefix}}),
               (e)-[:{relationship} {{proficiency: 'advanced', years_experience: 1}}]->(item)
    """)
    result = read(session, prefix + "e")
    assert result.lookup == LookupStatus.FOUND and getattr(result, collection) == ()
    assert result.issues == (DataIssue(IssueCode.AMBIGUOUS_IDENTITY, 1),)


@pytest.mark.neo4j_live
def test_entity_resolution_exact_id_preserves_spelling_and_label_scope(constrained_graph):
    session, prefix = constrained_graph
    suffix = " \u00c9-1  "
    _run(constrained_graph, """
        CREATE (:Employee {employee_id: $prefix + $suffix, first_name: 'Ada',
                           last_name: 'Ng', job_title: 'Engineer', email: 'private@example.invalid',
                           retrieval_fixture: $prefix}),
               (:Project {project_id: $prefix + $suffix, name: 'Payroll', status: 'planned',
                          budget: 1200, retrieval_fixture: $prefix})
    """, suffix=suffix)
    identifier = prefix + suffix

    employee = retrieval.resolve_entity(session, "Employee", identifier, match_by="id")
    project = retrieval.resolve_entity(session, "Project", identifier, match_by="id")

    assert employee.status == project.status == EntityResolutionStatus.FOUND
    assert employee.candidates[0].identity == EntityIdentity("Employee", identifier)
    assert employee.candidates[0].display_name == "Ada Ng"
    assert "private@example.invalid" not in repr(employee)
    assert project.candidates[0].identity == EntityIdentity("Project", identifier)
    assert project.candidates[0].display_name == "Payroll"
    assert not hasattr(project.candidates[0].summary, "budget")
    for different_suffix in (suffix.lower(), suffix.rstrip(), " E\u0301-1  "):
        result = retrieval.resolve_entity(session, "Employee", prefix + different_suffix, match_by="id")
        assert result.status == EntityResolutionStatus.NOT_FOUND
        assert result.candidates == result.issues == ()


@pytest.mark.neo4j_live
def test_entity_resolution_exact_id_rejects_malformed_anchors(constrained_graph):
    session, prefix = constrained_graph
    _run(constrained_graph, """
        CREATE (:Project {project_id: $prefix + 'bad-status', name: 'Payroll',
                          status: date({year: 10000, month: 1, day: 1}), retrieval_fixture: $prefix}),
               (:Employee {employee_id: $prefix + 'missing-title', first_name: 'Ada', last_name: 'Ng',
                           retrieval_fixture: $prefix}),
               (:Project:Extra {project_id: $prefix + 'extra-label', name: 'Payroll', status: 'planned',
                                retrieval_fixture: $prefix})
    """)
    for entity_type, suffix, issue in (
        ("Project", "bad-status", IssueCode.MALFORMED_PROPERTIES),
        ("Employee", "missing-title", IssueCode.MALFORMED_PROPERTIES),
        ("Project", "extra-label", IssueCode.MALFORMED_ENDPOINT),
    ):
        result = retrieval.resolve_entity(session, entity_type, prefix + suffix, match_by="id")
        assert result.status == EntityResolutionStatus.INDETERMINATE
        assert result.candidates == ()
        assert result.issues == (DataIssue(issue, 1),)


@pytest.mark.neo4j_live
@pytest.mark.neo4j_unconstrained
def test_entity_resolution_exact_id_rejects_duplicate_even_with_extra_label(unconstrained_graph):
    session, prefix = unconstrained_graph
    _run(unconstrained_graph, """
        CREATE (:Employee {employee_id: $prefix + 'duplicate', first_name: 'Ada',
                           last_name: 'Ng', job_title: 'Engineer', retrieval_fixture: $prefix}),
               (:Employee:Extra {employee_id: $prefix + 'duplicate', first_name: 'Grace',
                                 last_name: 'Hopper', job_title: 'Engineer', retrieval_fixture: $prefix})
    """)
    result = retrieval.resolve_entity(session, "Employee", prefix + "duplicate", match_by="id")

    assert result.status == EntityResolutionStatus.INDETERMINATE
    assert result.candidates == ()
    assert result.issues == (DataIssue(IssueCode.AMBIGUOUS_IDENTITY, 1),)


@pytest.mark.neo4j_live
def test_entity_resolution_exact_id_handoff_against_completed_dataset(completed_dataset):
    session, prefix, dataset = completed_dataset
    project = next(entity for entity in dataset.entities if entity.entity_type == "Project")
    resolved_project = retrieval.resolve_entity(session, "Project", project.project_id, match_by="id")
    resolved_employee = retrieval.resolve_entity(session, "Employee", prefix + "EMP-000002", match_by="id")

    assert resolved_project.status == resolved_employee.status == EntityResolutionStatus.FOUND
    project_id = resolved_project.candidates[0].identity.business_id
    employee_id = resolved_employee.candidates[0].identity.business_id
    staffing = get_project_staffing(session, project_id)
    coverage = get_recorded_skill_coverage(session, project_id)
    chain = get_management_chain(session, employee_id)
    assert staffing.lookup == coverage.lookup == chain.lookup == LookupStatus.FOUND
    assert staffing.project == coverage.project == resolved_project.candidates[0].summary
    assert chain.employee == resolved_employee.candidates[0].summary


@pytest.mark.neo4j_live
def test_entity_resolution_names_normalize_unicode_and_keep_label_scope(constrained_graph):
    session, prefix = constrained_graph
    name = prefix + " Jos\u00e9 Ng"
    _run(constrained_graph, """
        CREATE (:Employee {employee_id: $prefix + 'employee', first_name: $prefix + ' Jos\u00e9',
                           last_name: 'Ng', job_title: 'Engineer', email: 'private@example.invalid',
                           retrieval_fixture: $prefix}),
               (:Project {project_id: $prefix + 'project', name: $name, status: 'planned',
                          budget: 1200, retrieval_fixture: $prefix})
    """, name=name)
    query = prefix.upper() + "\u00a0JOSE\u0301\tNG"
    for label, suffix in (("Employee", "employee"), ("Project", "project")):
        resolved = retrieval.resolve_entity(session, label, query, match_by="full_name")
        suggested = retrieval.suggest_entities(session, label, query)
        assert resolved.status == EntityResolutionStatus.FOUND
        assert suggested.status == EntitySuggestionsStatus.SUGGESTIONS
        assert resolved.candidates == suggested.candidates
        assert resolved.candidates[0].identity == EntityIdentity(label, prefix + suffix)
        assert resolved.candidates[0].display_name == name
        assert resolved.candidates[0].match_basis == EntityMatchBasis.NORMALIZED_FULL_NAME
        assert "private@example.invalid" not in repr(resolved)
        assert not hasattr(resolved.candidates[0].summary, "budget")


@pytest.mark.neo4j_live
def test_entity_resolution_names_handle_ambiguity_order_and_malformed_matches(constrained_graph):
    session, prefix = constrained_graph
    name = prefix + " Horizon"
    _run(constrained_graph, """
        CREATE (:Project {project_id: $prefix + 'z-full', name: $name, status: 'active', retrieval_fixture: $prefix}),
               (:Project {project_id: $prefix + 'y-full', name: toUpper($name), status: 'planned',
                          retrieval_fixture: $prefix}),
               (:Project {project_id: $prefix + 'a-prefix', name: $name + ' Data', status: 'planned',
                          retrieval_fixture: $prefix}),
               (:Project {project_id: $prefix + 'bad-status', name: $name,
                          status: date({year: 10000, month: 1, day: 1}), retrieval_fixture: $prefix}),
               (:Project {project_id: $prefix + 'unreadable-name', name: date({year: 10000, month: 1, day: 1}),
                          status: 'planned', retrieval_fixture: $prefix})
    """, name=name)

    resolved = retrieval.resolve_entity(session, "Project", name, match_by="full_name")
    suggested = retrieval.suggest_entities(session, "Project", name)

    assert resolved.status == EntityResolutionStatus.AMBIGUOUS
    assert suggested.status == EntitySuggestionsStatus.SUGGESTIONS
    assert [item.identity.business_id for item in resolved.candidates] == [prefix + "y-full", prefix + "z-full"]
    assert [item.identity.business_id for item in suggested.candidates] == [
        prefix + "y-full", prefix + "z-full", prefix + "a-prefix",
    ]
    assert suggested.candidates[-1].match_basis == EntityMatchBasis.TOKEN_PREFIX
    assert resolved.issues == suggested.issues == (DataIssue(IssueCode.MALFORMED_PROPERTIES, 1),)
    partial_token = retrieval.suggest_entities(session, "Project", prefix + " Hor")
    assert [item.identity.business_id for item in partial_token.candidates] == [
        prefix + "a-prefix", prefix + "y-full", prefix + "z-full",
    ]
    assert all(item.match_basis == EntityMatchBasis.TOKEN_PREFIX for item in partial_token.candidates)


@pytest.mark.neo4j_live
def test_entity_resolution_employee_scan_bounds_each_property_before_hydration(constrained_graph):
    session, prefix = constrained_graph
    boundary = "\U0001f600" * 1024
    oversized = boundary + "\U0001f600"
    literal_id = prefix + "oversized\x1c\x1d\x1e\x1f"
    _run(constrained_graph, """
        CREATE (:Employee {employee_id: $prefix + 'boundary', first_name: $boundary, last_name: $boundary,
                           job_title: $boundary, retrieval_fixture: $prefix}),
               (:Employee {employee_id: $literal_id, first_name: $oversized, last_name: 'Ng',
                           job_title: $oversized, retrieval_fixture: $prefix}),
               (:Employee:Extra {employee_id: $prefix + 'unreadable', first_name: $oversized,
                                 last_name: date({year: 10000, month: 1, day: 1}), retrieval_fixture: $prefix})
    """, boundary=boundary, oversized=oversized, literal_id=literal_id)
    rows = {row["node"]["id"]: row["node"] for row in session.run(
        retrieval._NAME_SCAN_QUERIES["Employee"], row_limit=1001,
    )}
    assert rows[prefix + "boundary"] == {
        "id": prefix + "boundary", "labels_ok": True, "first_name": boundary, "last_name": boundary,
        "job_title": boundary, "name_overflow": False, "title_overflow": False,
    }
    assert rows[literal_id] == {
        "id": literal_id, "labels_ok": True, "first_name": None, "last_name": "Ng",
        "job_title": None, "name_overflow": True, "title_overflow": True,
    }
    assert rows[prefix + "unreadable"] == {
        "id": prefix + "unreadable", "labels_ok": False, "first_name": None, "last_name": None,
        "job_title": None, "name_overflow": False, "title_overflow": False,
    }
    exact = retrieval.resolve_entity(session, "Employee", literal_id, match_by="id")
    assert exact.status == EntityResolutionStatus.FOUND
    assert exact.candidates[0].identity == EntityIdentity("Employee", literal_id)
    assert exact.candidates[0].summary.first_name == exact.candidates[0].summary.job_title == oversized


@pytest.mark.parametrize("name_kind", ["padded", "late-token"])
@pytest.mark.neo4j_live
def test_entity_resolution_project_scan_bounds_names_and_status_before_hydration(constrained_graph, name_kind):
    session, prefix = constrained_graph
    boundary = "\U0001f600" * 1024
    name = "Stra\u00dfe"
    oversized = "\u00a0" * 1024 + "STRASSE" if name_kind == "padded" else "Noise " * 200 + "STRASSE"
    _run(constrained_graph, """
        CREATE (:Project {project_id: $prefix + 'boundary', name: $boundary, status: 'completed',
                          retrieval_fixture: $prefix}),
               (:Project {project_id: $prefix + 'safe', name: $name, status: 'planned', retrieval_fixture: $prefix}),
               (:Project {project_id: $prefix + 'overflow', name: $oversized, status: 'active',
                          retrieval_fixture: $prefix}),
               (:Project {project_id: $prefix + 'invalid-status', name: $name, status: $invalid,
                          retrieval_fixture: $prefix})
    """, boundary=boundary, name=name, oversized=oversized, invalid="x" * 1025)
    rows = {row["node"]["id"]: row["node"] for row in session.run(
        retrieval._NAME_SCAN_QUERIES["Project"], row_limit=1001,
    )}
    assert rows[prefix + "boundary"] == {
        "id": prefix + "boundary", "labels_ok": True, "name": boundary, "status": "completed", "name_overflow": False,
    }
    assert rows[prefix + "overflow"] == {
        "id": prefix + "overflow", "labels_ok": True, "name": None, "status": "active", "name_overflow": True,
    }
    assert rows[prefix + "invalid-status"]["status"] is None

    resolved = retrieval.resolve_entity(session, "Project", "Strasse", match_by="full_name")
    suggested = retrieval.suggest_entities(session, "Project", "Strasse")
    for result in (resolved, suggested):
        assert result.status == "search_limit"
        assert result.candidates == result.issues == ()
        assert not result.truncated
    exact = retrieval.resolve_entity(session, "Project", prefix + "overflow", match_by="id")
    assert exact.status == EntityResolutionStatus.FOUND
    assert exact.candidates[0].display_name == oversized


@pytest.mark.neo4j_live
@pytest.mark.neo4j_unconstrained
def test_entity_resolution_name_scan_preserves_valid_utf8_ids(unconstrained_graph):
    session, prefix = unconstrained_graph
    boundary = prefix + "\u00e9" * ((7680 - len(prefix)) // 2) + "x" * ((7680 - len(prefix)) % 2)
    too_many_bytes = boundary + "\u00e9"
    too_many_chars = prefix + "x" * (7681 - len(prefix))
    _run(unconstrained_graph, """
        CREATE (:Project {project_id: $boundary, name: 'Payroll', status: 'planned', retrieval_fixture: $prefix}),
               (:Project {project_id: $too_many_bytes, name: 'Payroll', status: 'planned',
                          retrieval_fixture: $prefix}),
               (:Project {project_id: $too_many_chars, name: 'Other', status: 'planned', retrieval_fixture: $prefix})
    """, boundary=boundary, too_many_bytes=too_many_bytes, too_many_chars=too_many_chars)
    rows = {row["node"]["id"]: row["node"] for row in session.run(
        retrieval._NAME_SCAN_QUERIES["Project"], row_limit=1001,
    )}
    assert rows[boundary]["name"] == rows[too_many_bytes]["name"] == "Payroll"
    assert rows[None]["name"] == "Other"
    result = retrieval.resolve_entity(session, "Project", "Payroll", match_by="full_name")
    assert result.status == EntityResolutionStatus.INDETERMINATE
    assert [candidate.identity.business_id for candidate in result.candidates] == [boundary]
    assert result.issues == (DataIssue(IssueCode.MALFORMED_ENDPOINT, 1),)


@pytest.mark.parametrize("count", [10, 11])
@pytest.mark.neo4j_live
def test_entity_resolution_names_cap_only_usable_candidates(constrained_graph, count):
    session, prefix = constrained_graph
    name = prefix + " Horizon"
    _run(constrained_graph, """
        UNWIND reverse(range(100, 99 + $count)) AS ordinal
        CREATE (:Project {project_id: $prefix + toString(ordinal), name: $name, status: 'planned',
                          retrieval_fixture: $prefix})
    """, name=name, count=count)
    _run(constrained_graph, """
        CREATE (:Project {project_id: $prefix + 'zz-bad', name: $name, retrieval_fixture: $prefix})
    """, name=name)

    resolved = retrieval.resolve_entity(session, "Project", name, match_by="full_name")
    suggested = retrieval.suggest_entities(session, "Project", name)

    assert resolved.status == EntityResolutionStatus.AMBIGUOUS
    assert suggested.status == EntitySuggestionsStatus.SUGGESTIONS
    assert resolved.candidates == suggested.candidates
    assert [item.identity.business_id for item in resolved.candidates] == [prefix + str(i) for i in range(100, 110)]
    assert resolved.truncated == suggested.truncated == (count == 11)
    assert resolved.issues == suggested.issues == (DataIssue(IssueCode.MALFORMED_PROPERTIES, 1),)


@pytest.mark.parametrize("count", [1000, 1001])
@pytest.mark.neo4j_live
def test_entity_resolution_names_bound_entire_label_and_leave_exact_id_available(constrained_graph, count):
    session, prefix = constrained_graph
    if session.run("MATCH (node:Project) RETURN count(node) AS count").single()["count"] != 0:
        pytest.fail("name scan limit test requires an empty Project label in the isolated database")
    name = prefix + " Horizon"
    _run(constrained_graph, """
        CREATE (:Project {project_id: $prefix + 'target', name: $name, status: 'planned', retrieval_fixture: $prefix})
    """, name=name)
    _run(constrained_graph, """
        UNWIND range(1, $count - 1) AS ordinal
        CREATE (:Project {project_id: $prefix + toString(ordinal), retrieval_fixture: $prefix})
    """, count=count)
    assert len(list(session.run(retrieval._NAME_SCAN_QUERIES["Project"], row_limit=1001))) == count

    resolved = retrieval.resolve_entity(session, "Project", name, match_by="full_name")
    suggested = retrieval.suggest_entities(session, "Project", name)
    exact = retrieval.resolve_entity(session, "Project", prefix + "target", match_by="id")

    assert exact.status == EntityResolutionStatus.FOUND
    if count == 1001:
        assert resolved.status == EntityResolutionStatus.SEARCH_LIMIT
        assert suggested.status == EntitySuggestionsStatus.SEARCH_LIMIT
        assert resolved.candidates == suggested.candidates == ()
    else:
        assert resolved.status == EntityResolutionStatus.FOUND
        assert suggested.status == EntitySuggestionsStatus.SUGGESTIONS
        assert resolved.candidates[0].identity == suggested.candidates[0].identity == exact.candidates[0].identity
    assert resolved.issues == suggested.issues == ()
    assert not resolved.truncated and not suggested.truncated


@pytest.mark.neo4j_live
@pytest.mark.neo4j_unconstrained
def test_scoped_project_name_scan_limit_and_global_duplicates(unconstrained_graph):
    session, prefix = unconstrained_graph
    _run(unconstrained_graph, """
        UNWIND range(1, 1002) AS i
        CREATE (:Project {project_id: $prefix + toString(i), retrieval_fixture: $prefix,
                         name: CASE WHEN i = 1 OR i > 1000 THEN 'Atlas' ELSE 'Other' END,
                         status: CASE i WHEN 1 THEN 'planned' WHEN 1001 THEN 'completed'
                                        WHEN 1002 THEN 'cancelled' ELSE 'active' END})
        """)
    # The authority still lists two projects whose graph status has changed.
    eligible = frozenset(prefix + str(i) for i in range(1, 1003))

    def search(reader, text):
        return session.execute_read(reader, "Project", retrieval._validate_name(text), eligible=eligible)

    resolved = search(retrieval._resolve_full_name, "Atlas")
    assert resolved.status == EntityResolutionStatus.FOUND
    assert resolved.candidates[0].identity.business_id == prefix + "1"
    assert [c.identity for c in search(retrieval._suggest_by_name, "At").candidates] == [resolved.candidates[0].identity]

    _run(unconstrained_graph, """
        CREATE (:Project:Extra {project_id: $prefix + '1', name: 'Other', status: 'completed',
                                retrieval_fixture: $prefix})
    """)
    resolved_after_peer = search(retrieval._resolve_full_name, "Atlas")
    suggested_after_peer = search(retrieval._suggest_by_name, "At")
    assert resolved_after_peer.status == EntityResolutionStatus.INDETERMINATE
    assert suggested_after_peer.status == EntitySuggestionsStatus.INDETERMINATE
    assert not resolved_after_peer.candidates and not suggested_after_peer.candidates
    assert session.execute_read(
        retrieval._resolve_exact_id, "Project", prefix + "1",
    ).status == EntityResolutionStatus.INDETERMINATE

    _run(unconstrained_graph, """
        MATCH (p:Project {project_id: $prefix + '1001'}) SET p.status = 'active'
    """)
    assert search(retrieval._resolve_full_name, "Atlas").status == EntityResolutionStatus.SEARCH_LIMIT
    assert search(retrieval._suggest_by_name, "At").status == EntitySuggestionsStatus.SEARCH_LIMIT


@pytest.mark.neo4j_live
@pytest.mark.neo4j_unconstrained
def test_entity_resolution_names_reject_duplicates_outside_the_name_match(unconstrained_graph):
    session, prefix = unconstrained_graph
    _run(unconstrained_graph, """
        UNWIND ['different-name', 'unreadable-name', 'extra-label', 'overflow-name', 'safe'] AS suffix
        CREATE (:Employee {employee_id: $prefix + suffix, first_name: $prefix + ' Ada',
                           last_name: 'Ng', job_title: 'Engineer', retrieval_fixture: $prefix})
    """)
    _run(unconstrained_graph, """
        CREATE (:Employee {employee_id: $prefix + 'different-name', first_name: 'Grace',
                           last_name: 'Hopper', job_title: 'Engineer', retrieval_fixture: $prefix}),
               (:Employee {employee_id: $prefix + 'unreadable-name', first_name: ['Ada'],
                           last_name: 'Ng', job_title: 'Engineer', retrieval_fixture: $prefix}),
               (:Employee:Extra {employee_id: $prefix + 'extra-label', first_name: $prefix + ' Ada',
                                 last_name: 'Ng', retrieval_fixture: $prefix}),
               (:Employee {employee_id: $prefix + 'overflow-name', first_name: $oversized,
                           last_name: 'Ng', job_title: 'Engineer', retrieval_fixture: $prefix})
    """, oversized="\u00a0" * 1024 + prefix + " Ada")
    name = prefix + " Ada Ng"

    resolved = retrieval.resolve_entity(session, "Employee", name, match_by="full_name")
    suggested = retrieval.suggest_entities(session, "Employee", name)

    assert resolved.status == EntityResolutionStatus.INDETERMINATE
    assert suggested.status == EntitySuggestionsStatus.SUGGESTIONS
    assert resolved.candidates == suggested.candidates
    assert [item.identity.business_id for item in resolved.candidates] == [prefix + "safe"]
    assert resolved.issues == suggested.issues == (DataIssue(IssueCode.AMBIGUOUS_IDENTITY, 4),)


@pytest.mark.neo4j_live
def test_entity_resolution_full_name_handoff_against_completed_dataset(completed_dataset):
    session, prefix, dataset = completed_dataset
    project = next(entity for entity in dataset.entities if entity.entity_type == "Project")
    employee_id = prefix + "EMP-000002"
    session.run("""
        MATCH (p:Project {project_id: $project_id}), (e:Employee {employee_id: $employee_id})
        SET p.name = $prefix + ' Horizon', e.first_name = $prefix + ' Ada', e.last_name = 'Ng'
    """, project_id=project.project_id, employee_id=employee_id, prefix=prefix).consume()

    resolved_project = retrieval.resolve_entity(session, "Project", prefix + " HORIZON", match_by="full_name")
    resolved_employee = retrieval.resolve_entity(session, "Employee", prefix + " ADA NG", match_by="full_name")

    assert resolved_project.status == resolved_employee.status == EntityResolutionStatus.FOUND
    project_id = resolved_project.candidates[0].identity.business_id
    employee_id = resolved_employee.candidates[0].identity.business_id
    staffing = get_project_staffing(session, project_id)
    coverage = get_recorded_skill_coverage(session, project_id)
    chain = get_management_chain(session, employee_id)
    assert staffing.lookup == coverage.lookup == chain.lookup == LookupStatus.FOUND
    assert staffing.project == coverage.project == resolved_project.candidates[0].summary
    assert chain.employee == resolved_employee.candidates[0].summary


@pytest.mark.neo4j_live
def test_managed_read_timeout_reaches_server(constrained_graph, monkeypatch):
    uri, user, password, database = (os.environ[f"GRAPHRAG_TEST_NEO4J_{name}"] for name in _TEST_SETTINGS)
    monkeypatch.setattr(retrieval, "_TRANSACTION_TIMEOUT", 0.1)
    failures = []

    def work(tx):
        tx.run("RETURN 1").consume()
        sleep(3)
        try:
            tx.run("RETURN 2").consume()
        except Neo4jError as error:
            failures.append(error.code)
            raise

    with GraphDatabase.driver(uri, auth=(user, password), max_transaction_retry_time=0) as driver:
        with driver.session(database=database) as session:
            with pytest.raises(retrieval.RetrievalError, match=r"^Timeout probe failed \(database\)$"):
                retrieval._read(session, "Timeout probe", work)
    assert len(failures) == 1
    assert failures[0].endswith(".TransactionTimedOutClientConfiguration")


def _reporting_graph(graph, employees, edges):
    _run(
        graph,
        """
        UNWIND $employees AS employee
        CREATE (:Employee {
            employee_id: $prefix + employee,
            first_name: 'Ada',
            last_name: 'Ng',
            job_title: 'Engineer',
            retrieval_fixture: $prefix
        })
        """,
        employees=list(employees),
    )

    _run(
        graph,
        """
        UNWIND $edges AS edge
        MATCH (source:Employee {
            employee_id: $prefix + edge[0]
        })
        MATCH (target:Employee {
            employee_id: $prefix + edge[1]
        })
        CREATE (source)-[:REPORTS_TO]->(target)
        """,
        edges=[list(edge) for edge in edges],
    )


def _reporting_authority(
    graph,
    purpose,
    *,
    team=(),
    hr=(),
    published=(),
    restricted=(),
    expiry=None,
    clock=None,
    session_override=None,
):
    session, prefix = graph

    now = datetime(2026, 1, 1, tzinfo=UTC)
    end = now + timedelta(hours=1)
    deadline = now + timedelta(minutes=1)

    identity = PrincipalId("integration", prefix)

    principal = AuthenticatedPrincipal(
        identity,
        frozenset({
            BusinessRole.EMPLOYEE,
            BusinessRole.DEPARTMENT_MANAGER,
            BusinessRole.HR_SPECIALIST,
        }),
        now,
        deadline if expiry == "identity" else end,
        prefix + "caller",
    )

    department = prefix + "department"

    facts = AuthorizationFacts(
        identity,
        purpose,
        now,
        deadline if expiry == "grant" else end,
        now.date(),
        EmploymentStatus.ACTIVE,
        namespace="synthetic",
        directory=frozenset(
            prefix + employee
            for employee in ("a", *published)
        ),
        departments=frozenset({department}),
        led=frozenset({department}),
        supervised=frozenset(
            (department, prefix + employee)
            for employee in ("a", *team)
        ),
        hr_population=frozenset(
            prefix + employee
            for employee in ("a", *hr)
        ),
        restricted=frozenset(
            EntityIdentity("Employee", prefix + employee)
            for employee in restricted
        ),
    )

    return fixture_reader(
        session if session_override is None else session_override,
        context=RequestContext(
            ExecutionMode.ENTERPRISE,
            now,
            principal,
        ),
        source=SimpleNamespace(
            snapshot=lambda context, request: facts
        ),
        purpose=purpose,
        clock=clock if clock is not None else lambda: now,
    )


@pytest.mark.neo4j_live
@pytest.mark.parametrize("edges,expected", [
    pytest.param((("a", "b"), ("b", "c"), ("c", "b")), ("b", "c"), id="cycle-after-prefix"),
    pytest.param((("a", "b"), ("a", "c")), (), id="two-managers"),
    pytest.param((("a", "b"), ("a", "d")), (), id="hidden-competitor"),
    pytest.param((("a", "b"), ("a", "b")), (), id="duplicate-edge"),
])
def test_reporting_chain_relationship_cardinality(constrained_graph, edges, expected):
    _, prefix = constrained_graph
    _reporting_graph(constrained_graph, ("a", "b", "c", "d", "caller"), edges)
    api = _reporting_authority(constrained_graph, AccessPurpose.PERSONNEL, team=("b", "c"))
    response = api.get_management_chain(prefix + "a")
    assert tuple(h.manager.employee_id for h in response.value.hops) == tuple(prefix + key for key in expected)
    assert tuple((h.evidence.source.business_id, h.evidence.target.business_id)
                 for h in response.value.hops) == tuple(
        (prefix + start, prefix + end) for start, end in zip(("a", *expected), expected)
    )
    assert not response.value.truncated
    assert "termination" not in prepare_evidence(response).payload


@pytest.mark.neo4j_live
@pytest.mark.parametrize("purpose,expected", [
    (AccessPurpose.PERSONNEL, ("b", "c")),
    (AccessPurpose.HR, ("b",)),
])
def test_reporting_chain_uses_only_active_purpose(constrained_graph, purpose, expected):
    _, prefix = constrained_graph
    _reporting_graph(constrained_graph, ("a", "b", "c", "d", "caller"), (("a", "b"), ("b", "c"), ("c", "d")))
    api = _reporting_authority(constrained_graph, purpose, team=("b",), hr=("c", "d"), published=("b", "c", "d"))
    path = api.get_management_chain(prefix + "a").value
    assert tuple(h.manager.employee_id for h in path.hops) == tuple(prefix + key for key in expected)
    assert not path.truncated


@pytest.mark.neo4j_live
@pytest.mark.parametrize("restricted", [False, True], ids=["published-next-hop", "restricted-next-hop"])
def test_reporting_chain_depth_disclosure(constrained_graph, restricted):
    _, prefix = constrained_graph
    managers = tuple(f"manager-{i}" for i in range(1, 17))
    edges = zip(("a", *managers), (*managers, "next"))
    _reporting_graph(constrained_graph, ("a", "caller", *managers, "next"), edges)
    api = _reporting_authority(constrained_graph, AccessPurpose.HR, hr=managers, published=("next",),
                               restricted=("next",) if restricted else ())
    response = api.get_management_chain(prefix + "a")
    assert tuple(h.manager.employee_id for h in response.value.hops) == tuple(prefix + key for key in managers)
    assert response.value.truncated is (not restricted)
    payload = prepare_evidence(response).payload
    assert "termination" not in payload
    assert payload["source_truncated"]["hops"] is (not restricted)


@pytest.mark.neo4j_live
@pytest.mark.parametrize("purpose,expiry,phase", [
    (AccessPurpose.HR, "grant", "traversal"),
    (AccessPurpose.PERSONNEL, "identity", "transaction"),
])
def test_reporting_chain_expiry(constrained_graph, purpose, expiry, phase):
    session, prefix = constrained_graph

    _reporting_graph(
        constrained_graph,
        ("a", "b", "c", "caller"),
        (("a", "b"), ("b", "c")),
    )

    now = datetime(2026, 1, 1, tzinfo=UTC)
    deadline = now + timedelta(minutes=1)

    visited = []

    class TransactionProxy:
        def __init__(self, transaction):
            self._transaction = transaction

        def __getattr__(self, name):
            return getattr(self._transaction, name)

        def run(self, query, *args, **kwargs):
            nonlocal now

            result = self._transaction.run(
                query, *args, **kwargs
            )

            if query == retrieval._REPORTS_TO:
                visited.append(query)

                if phase == "traversal":
                    now = deadline

            return result

    class SessionProxy:
        def __getattr__(self, name):
            return getattr(session, name)

        def execute_read(self, callback, *args, **kwargs):
            nonlocal now

            previous_count = len(visited)

            result = session.execute_read(
                lambda tx: callback(
                    TransactionProxy(tx), *args, **kwargs
                )
            )

            if (
                phase == "transaction"
                and len(visited) > previous_count
            ):
                now = deadline

            return result

    api = _reporting_authority(
        constrained_graph,
        purpose,
        team=("b", "c"),
        hr=("b", "c"),
        expiry=expiry,
        clock=lambda: now,
        session_override=SessionProxy(),
    )

    assert now < deadline

    with pytest.raises(AccessDenied):
        api.get_management_chain(prefix + "a")

    assert now == deadline
    assert visited


@pytest.mark.neo4j_live
def test_reporting_chain_external_edges_do_not_change_evidence(constrained_graph):
    _, prefix = constrained_graph
    _reporting_graph(constrained_graph, ("a", "b", "c", "d", "caller"), (("a", "b"),))
    api = _reporting_authority(constrained_graph, AccessPurpose.HR, published=("b",))
    baseline = api.get_management_chain(prefix + "a")
    baseline_payload = prepare_evidence(baseline).payload

    assert tuple(
        hop.manager.employee_id
        for hop in baseline.value.hops
    ) == (prefix + "b",)

    assert not baseline.value.truncated

    scenarios = (
        ("c",),
        ("a",),
        ("b",),
        ("c", "d"),
        ("c", "c"),
        (),
    )

    for targets in scenarios:
        _run(
            constrained_graph,
            """
            MATCH (source:Employee {
                employee_id: $prefix + 'b'
            })-[relationship:REPORTS_TO]->()
            DELETE relationship
            """,
        )

        _run(
            constrained_graph,
            """
            UNWIND $targets AS target_id
            MATCH (source:Employee {
                employee_id: $prefix + 'b'
            })
            MATCH (target:Employee {
                employee_id: $prefix + target_id
            })
            CREATE (source)-[:REPORTS_TO]->(target)
            """,
            targets=list(targets),
        )

        response = api.get_management_chain(prefix + "a")

        assert response.value == baseline.value
        assert response.provenance == baseline.provenance
        assert prepare_evidence(response).payload == baseline_payload
