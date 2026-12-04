"""Opt-in node ingestion checks for an explicitly isolated Neo4j environment."""

from datetime import date
import os
from uuid import uuid4

import pytest
from neo4j import GraphDatabase, Session

from graphrag.constraints import initialize_constraints
from graphrag.node_ingestion import ingest_nodes
from graphrag.synthetic_data.graph_mapping import ENTITY_ID_FIELDS
from graphrag.synthetic_data.schema import (
    Client,
    Department,
    Employee,
    Entity,
    Office,
    Project,
    ProjectPriority,
    ProjectStatus,
    Skill,
    Technology,
)

pytestmark = pytest.mark.neo4j_live

REQUIRED_ENV = (
    "GRAPHRAG_TEST_NEO4J_ISOLATED",
    "GRAPHRAG_TEST_NEO4J_URI",
    "GRAPHRAG_TEST_NEO4J_USERNAME",
    "GRAPHRAG_TEST_NEO4J_PASSWORD",
    "GRAPHRAG_TEST_NEO4J_DATABASE",
)
if os.getenv("GRAPHRAG_RUN_NEO4J_INTEGRATION") != "1" or any(
    not os.getenv(name) for name in REQUIRED_ENV
):
    pytest.skip(
        "requires explicit opt-in and isolated test-only Neo4j settings",
        allow_module_level=True,
    )
if os.environ["GRAPHRAG_TEST_NEO4J_ISOLATED"] != "1":
    pytest.skip("test Neo4j environment is not confirmed isolated", allow_module_level=True)


def _make_entities(prefix: str) -> list[Entity]:
    return [
        Employee(
            employee_id=f"{prefix}-employee", first_name="Initial", last_name="Person",
            email=f"{prefix}@example.invalid", job_title="Analyst",
            hire_date=date(2020, 1, 1), employment_status="terminated",
            termination_date=date(2024, 1, 1),
        ),
        Department(department_id=f"{prefix}-department", name="Department", description="Test"),
        Project(
            project_id=f"{prefix}-project", name="Project", description="Test",
            status=ProjectStatus.ACTIVE, priority=ProjectPriority.HIGH,
            start_date=date(2025, 1, 1), end_date=date(2026, 1, 1), budget=1.0, currency="USD",
        ),
        Skill(skill_id=f"{prefix}-skill", name="Skill", category="Test", description="Test"),
        Technology(
            technology_id=f"{prefix}-technology", name="Technology", category="Test", description="Test",
        ),
        Client(client_id=f"{prefix}-client", name="Client", industry="Test", country="Sweden"),
        Office(office_id=f"{prefix}-office", name="Office", city="Test", country="Sweden"),
    ]


def _assert_one_node_per_identity(session: Session, entities: list[Entity]) -> None:
    for entity in entities:
        label = entity.entity_type
        property_name = ENTITY_ID_FIELDS[label]
        identity = getattr(entity, property_name)
        result = session.run(
            f"MATCH (n:{label} {{{property_name}: $id}}) RETURN count(n) AS count",
            id=identity,
        ).single()
        assert result["count"] == 1


def test_node_id_byte_limit_prevents_partial_import_and_preserves_boundary_id():
    prefix = f"node-ingestion-test-{uuid4().hex}-"
    repetitions, remainder = divmod(7680 - len(prefix), 4)
    boundary_id = prefix + "\U0001f600" * repetitions + "x" * remainder
    oversized_id = boundary_id + "x"
    first_batch_id = prefix + "first"
    ids = [first_batch_id, oversized_id, boundary_id]

    def stored_ids(session):
        return [
            record["id"] for record in session.run(
                "MATCH (n:Department) WHERE n.department_id IN $ids RETURN n.department_id AS id",
                ids=ids,
            )
        ]

    with GraphDatabase.driver(
        os.environ["GRAPHRAG_TEST_NEO4J_URI"],
        auth=(os.environ["GRAPHRAG_TEST_NEO4J_USERNAME"], os.environ["GRAPHRAG_TEST_NEO4J_PASSWORD"]),
    ) as driver, driver.session(database=os.environ["GRAPHRAG_TEST_NEO4J_DATABASE"]) as session:
        initialize_constraints(session)
        assert stored_ids(session) == []
        try:
            first = Department(department_id=first_batch_id, name="First", description="Test")
            oversized = Department(department_id=oversized_id, name="Oversized", description="Test")
            with pytest.raises(ValueError, match="^Node entity identity validation failed$"):
                ingest_nodes(session, [first, oversized], batch_size=1)
            assert stored_ids(session) == []

            boundary = Department(department_id=boundary_id, name="Boundary", description="Test")
            assert ingest_nodes(session, [boundary], batch_size=1) == 1
            assert stored_ids(session) == [boundary_id]
        finally:
            session.run(
                "MATCH (n:Department) WHERE n.department_id IN $ids DETACH DELETE n", ids=ids,
            ).consume()


def test_node_ingestion_creates_updates_and_preserves_relationships():
    prefix = f"node-ingestion-test-{uuid4().hex}"
    initial = _make_entities(prefix)
    ids = {
        entity.entity_type: getattr(entity, ENTITY_ID_FIELDS[entity.entity_type])
        for entity in initial
    }
    driver = GraphDatabase.driver(
        os.environ["GRAPHRAG_TEST_NEO4J_URI"],
        auth=(
            os.environ["GRAPHRAG_TEST_NEO4J_USERNAME"],
            os.environ["GRAPHRAG_TEST_NEO4J_PASSWORD"],
        ),
    )
    try:
        with driver.session(database=os.environ["GRAPHRAG_TEST_NEO4J_DATABASE"]) as session:
            initialize_constraints(session)
            # Refuse cleanup or writes if any generated identity already exists.
            for label, property_name in ENTITY_ID_FIELDS.items():
                result = session.run(
                    f"MATCH (n:{label} {{{property_name}: $id}}) RETURN count(n) AS count",
                    id=ids[label],
                ).single()
                assert result["count"] == 0

            primary_error: BaseException | None = None
            try:
                assert ingest_nodes(session, initial, batch_size=2) == len(initial)
                _assert_one_node_per_identity(session, initial)
                session.run(
                    "MATCH (e:Employee {employee_id: $employee_id}), "
                    "(d:Department {department_id: $department_id}) "
                    "CREATE (e)-[:TEST_LINK]->(d)",
                    employee_id=ids["Employee"], department_id=ids["Department"],
                ).consume()
                session.run(
                    "MATCH (e:Employee {employee_id: $id}) "
                    "SET e.stale_test_property = 'remove-me'",
                    id=ids["Employee"],
                ).consume()

                updated = initial.copy()
                updated[0] = initial[0].model_copy(
                    update={
                        "first_name": "Updated",
                        "employment_status": "active",
                        "termination_date": None,
                    }
                )
                assert ingest_nodes(session, updated, batch_size=2) == len(updated)
                _assert_one_node_per_identity(session, updated)
                employee = session.run(
                    "MATCH (e:Employee {employee_id: $id}) "
                    "OPTIONAL MATCH (e)-[:TEST_LINK]->(linked) "
                    "RETURN properties(e) AS props, count(linked) AS links",
                    id=ids["Employee"],
                ).single()
                assert employee["props"]["employee_id"] == ids["Employee"]
                assert employee["props"]["first_name"] == "Updated"
                assert "termination_date" not in employee["props"]
                assert "stale_test_property" not in employee["props"]
                assert employee["links"] == 1
                relationship = session.run(
                    "MATCH (e:Employee {employee_id: $employee_id}) "
                    "-[r:TEST_LINK]->(d:Department {department_id: $department_id}) "
                    "RETURN count(r) AS count",
                    employee_id=ids["Employee"], department_id=ids["Department"],
                ).single()
                assert relationship["count"] == 1
            except BaseException as exc:
                primary_error = exc
                raise
            finally:
                # Attempt every exact identity cleanup, even if one operation fails.
                cleanup_errors: list[tuple[str, Exception]] = []
                for label, property_name in ENTITY_ID_FIELDS.items():
                    try:
                        session.run(
                            f"MATCH (n:{label} {{{property_name}: $id}}) DETACH DELETE n",
                            id=ids[label],
                        ).consume()
                    except Exception as exc:
                        cleanup_errors.append((label, exc))
                if cleanup_errors:
                    details = ", ".join(
                        f"{label} ({type(exc).__name__})"
                        for label, exc in cleanup_errors
                    )
                    message = f"Test node cleanup failed for: {details}"
                    if primary_error is not None:
                        primary_error.add_note(message)
                    else:
                        raise RuntimeError(message) from None
    finally:
        driver.close()
