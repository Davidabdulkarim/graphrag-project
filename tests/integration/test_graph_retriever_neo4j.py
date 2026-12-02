"""Opt-in live retrieval tests for a dedicated Neo4j instance."""

import os
from uuid import uuid4

import pytest
from neo4j import GraphDatabase

from graphrag.constraints import initialize_constraints
from graphrag.graph_retriever import get_management_chain, get_project_staffing, get_recorded_skill_coverage
from graphrag.retrieval_models import ChainTermination, CoverageAssessment, IssueCode, LookupStatus
from graphrag.synthetic_data.graph_mapping import ENTITY_ID_FIELDS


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


def test_staffing_returns_evidence_and_checks_edges_beyond_the_cutoff(constrained_graph):
    _run(constrained_graph, """
        CREATE (p:Project {project_id: $prefix + 'p', name: 'Payroll', status: 'cancelled',
                           budget: 123, retrieval_fixture: $prefix})
        CREATE (:Department {department_id: $prefix + 'd', name: 'Finance',
                             retrieval_fixture: $prefix})-[:OWNS]->(p)
        WITH p UNWIND range(1000, 1100) AS ordinal
        CREATE (e:Employee {employee_id: $prefix + toString(ordinal), first_name: 'Ada',
                           last_name: 'Ng', job_title: 'Engineer', email: 'private@example.invalid',
                           retrieval_fixture: $prefix})
        CREATE (e)-[:WORKS_ON """ + _ASSIGNMENT + """]->(p)
        FOREACH (_ IN CASE WHEN ordinal = 1100 THEN [1] ELSE [] END | CREATE (e)-[:MANAGES]->(p))
        WITH DISTINCT p
        CREATE (:Wrong {employee_id: $prefix + 'zz', retrieval_fixture: $prefix})-[:WORKS_ON]->(p)
    """)
    session, prefix = constrained_graph
    result = get_project_staffing(session, prefix + "p")
    assert result == get_project_staffing(session, prefix + "p")
    assert result.owner.department.name == "Finance"
    assert result.owner.evidence.relationship_type == "OWNS"
    assert result.manager.employee.employee_id == prefix + "1100"
    assert result.manager.evidence.relationship_type == "MANAGES"
    assert result.project.status == "cancelled"
    assert len(result.assignments) == 100
    assert result.truncated
    assert result.assignments[-1].employee.employee_id == prefix + "1099"
    assert result.assignments[0].start_date.isoformat() == "2026-01-01"
    assert {issue.code for issue in result.issues} == {IssueCode.MALFORMED_ENDPOINT}
    assert "private@example.invalid" not in repr(result)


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
    assert get_management_chain(session, prefix + str(depth)).hops == ()
    assert get_management_chain(session, prefix + str(depth)).termination == ChainTermination.REACHED_CEO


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


@pytest.mark.parametrize("valid_count", [100, 101])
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
    assert result.truncated == (valid_count == 101)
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
def test_skill_requirement_edge_boundaries(constrained_graph, count):
    _run(constrained_graph, """
        CREATE (p:Project {project_id: $prefix + 'p', name: 'Payroll', status: 'planned',
                           retrieval_fixture: $prefix})
        WITH p UNWIND range(1, $count) AS i
        CREATE (s:Skill {skill_id: $prefix + toString(i), name: 'Skill', retrieval_fixture: $prefix}),
               (p)-[:REQUIRES_SKILL {required_proficiency: 'intermediate'}]->(s)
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
