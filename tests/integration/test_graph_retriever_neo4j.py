"""Opt-in live retrieval tests for a dedicated Neo4j instance."""

import os
from uuid import uuid4

import pytest
from neo4j import GraphDatabase

from graphrag.constraints import initialize_constraints
from graphrag.graph_retriever import get_project_staffing
from graphrag.retrieval_models import IssueCode, LookupStatus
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


def _run(graph, query):
    session, prefix = graph
    session.run(query, prefix=prefix).consume()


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
