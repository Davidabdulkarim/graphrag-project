"""Opt-in relationship ingestion checks for isolated test-only Neo4j."""

from datetime import date
import os
from typing import Callable
from uuid import uuid4

import pytest
from neo4j import GraphDatabase, Session
from neo4j.time import Date

from graphrag.constraints import initialize_constraints
from graphrag.ingestion import DatasetIngestionError, ingest_dataset
from graphrag.node_ingestion import ingest_nodes
from graphrag.relationship_ingestion import (
    RelationshipBatchIngestionError,
    _write_batch as write_relationship_batch,
    ingest_relationships,
)
from graphrag.synthetic_data.graph_mapping import ENTITY_ID_FIELDS
from graphrag.synthetic_data.schema import (
    RELATIONSHIP_ENDPOINTS,
    Client,
    Department,
    Employee,
    Entity,
    Office,
    Project,
    ProjectPriority,
    ProjectStatus,
    Relationship,
    Skill,
    Technology,
)
from graphrag.synthetic_data.config import EntityCounts, SyntheticDataConfig
from graphrag.synthetic_data.generator import SyntheticDataset, generate_initial_dataset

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
    pytest.skip("requires explicit opt-in and isolated test-only Neo4j settings", allow_module_level=True)
if os.environ["GRAPHRAG_TEST_NEO4J_ISOLATED"] != "1":
    pytest.skip("test Neo4j environment is not confirmed isolated", allow_module_level=True)


def _run_isolated(nodes: list[Entity], body: Callable[[Session], None]) -> None:
    """Run one test body with exact-identity prechecks and best-effort full cleanup."""
    driver = GraphDatabase.driver(
        os.environ["GRAPHRAG_TEST_NEO4J_URI"],
        auth=(os.environ["GRAPHRAG_TEST_NEO4J_USERNAME"], os.environ["GRAPHRAG_TEST_NEO4J_PASSWORD"]),
    )
    try:
        with driver.session(database=os.environ["GRAPHRAG_TEST_NEO4J_DATABASE"]) as session:
            initialize_constraints(session)
            for node in nodes:
                label = node.entity_type
                field = ENTITY_ID_FIELDS[label]
                identity = getattr(node, field)
                assert session.run(
                    f"MATCH (n:{label} {{{field}: $id}}) RETURN count(n) AS count", id=identity,
                ).single()["count"] == 0

            primary_error: BaseException | None = None
            try:
                body(session)
            except BaseException as exc:
                primary_error = exc
                raise
            finally:
                cleanup_errors: list[str] = []
                for node in nodes:
                    label = node.entity_type
                    field = ENTITY_ID_FIELDS[label]
                    try:
                        session.run(
                            f"MATCH (n:{label} {{{field}: $id}}) DETACH DELETE n",
                            id=getattr(node, field),
                        ).consume()
                    except Exception as exc:
                        cleanup_errors.append(f"{label} ({type(exc).__name__})")
                if cleanup_errors:
                    message = "Test relationship cleanup failed for: " + ", ".join(cleanup_errors)
                    if primary_error is not None:
                        primary_error.add_note(message)
                    else:
                        raise RuntimeError(message) from None
    finally:
        driver.close()


def _full_graph(prefix: str) -> tuple[list[Entity], list[Relationship]]:
    employee_1 = Employee(employee_id=f"{prefix}-E1", first_name="A", last_name="B", email=f"{prefix}@a.test",
                         job_title="Analyst", hire_date=date(2020, 1, 1), employment_status="active")
    employee_2 = Employee(employee_id=f"{prefix}-E2", first_name="C", last_name="D", email=f"{prefix}@b.test",
                         job_title="Manager", hire_date=date(2020, 1, 1), employment_status="active")
    department = Department(department_id=f"{prefix}-D1", name="Department", description="Test")
    project = Project(project_id=f"{prefix}-P1", name="Project", description="Test", status=ProjectStatus.ACTIVE,
                      priority=ProjectPriority.HIGH, start_date=date(2025, 1, 1), end_date=date(2026, 1, 1),
                      budget=10.0, currency="USD")
    project_2 = Project(project_id=f"{prefix}-P2", name="Project 2", description="Test", status=ProjectStatus.ACTIVE,
                        priority=ProjectPriority.MEDIUM, start_date=date(2025, 1, 1), end_date=date(2026, 1, 1),
                        budget=20.0, currency="USD")
    skill = Skill(skill_id=f"{prefix}-S1", name="Skill", category="Engineering", description="Test")
    technology = Technology(technology_id=f"{prefix}-T1", name="Technology", category="Engineering", description="Test")
    client = Client(client_id=f"{prefix}-C1", name="Client", industry="Technology", country="Sweden")
    office = Office(office_id=f"{prefix}-O1", name="Office", city="Stockholm", country="Sweden")
    nodes: list[Entity] = [employee_1, employee_2, department, project, project_2, skill, technology, client, office]
    edges = [
        Relationship(relationship_type="WORKS_IN", source_type="Employee", source_id=employee_1.employee_id, target_type="Department", target_id=department.department_id),
        Relationship(relationship_type="REPORTS_TO", source_type="Employee", source_id=employee_1.employee_id, target_type="Employee", target_id=employee_2.employee_id),
        Relationship(relationship_type="WORKS_ON", source_type="Employee", source_id=employee_1.employee_id, target_type="Project", target_id=project.project_id,
                     properties={"role": "Engineer", "allocation_percentage": 50, "start_date": "2025-01-01", "end_date": "2025-12-31"}),
        Relationship(relationship_type="MANAGES", source_type="Employee", source_id=employee_1.employee_id, target_type="Project", target_id=project.project_id),
        Relationship(relationship_type="LEADS", source_type="Employee", source_id=employee_1.employee_id, target_type="Department", target_id=department.department_id),
        Relationship(relationship_type="HAS_SKILL", source_type="Employee", source_id=employee_1.employee_id, target_type="Skill", target_id=skill.skill_id,
                     properties={"proficiency": "advanced", "years_experience": 4}),
        Relationship(relationship_type="BASED_AT", source_type="Employee", source_id=employee_1.employee_id, target_type="Office", target_id=office.office_id),
        Relationship(relationship_type="HAS_EXPERIENCE_WITH", source_type="Employee", source_id=employee_1.employee_id, target_type="Technology", target_id=technology.technology_id,
                     properties={"years_experience": 3}),
        Relationship(relationship_type="REQUIRES_SKILL", source_type="Project", source_id=project.project_id, target_type="Skill", target_id=skill.skill_id,
                     properties={"required_proficiency": "intermediate"}),
        Relationship(relationship_type="USES_TECHNOLOGY", source_type="Project", source_id=project.project_id, target_type="Technology", target_id=technology.technology_id),
        Relationship(relationship_type="DEPENDS_ON", source_type="Project", source_id=project.project_id, target_type="Project", target_id=project_2.project_id),
        Relationship(relationship_type="DELIVERED_FOR", source_type="Project", source_id=project.project_id, target_type="Client", target_id=client.client_id),
        Relationship(relationship_type="OWNS", source_type="Department", source_id=department.department_id, target_type="Project", target_id=project.project_id),
        Relationship(relationship_type="LOCATED_AT", source_type="Department", source_id=department.department_id, target_type="Office", target_id=office.office_id),
        Relationship(relationship_type="RELATED_TO", source_type="Skill", source_id=skill.skill_id, target_type="Technology", target_id=technology.technology_id),
    ]
    return nodes, edges


def _relationship_count(session: Session, edge: Relationship) -> int:
    source_label, target_label = RELATIONSHIP_ENDPOINTS[edge.relationship_type]
    source_field, target_field = ENTITY_ID_FIELDS[source_label], ENTITY_ID_FIELDS[target_label]
    record = session.run(
        f"MATCH (s:{source_label} {{{source_field}: $source_id}})"
        f"-[r:{edge.relationship_type}]->"
        f"(t:{target_label} {{{target_field}: $target_id}}) RETURN count(r) AS count",
        source_id=edge.source_id, target_id=edge.target_id,
    ).single()
    return record["count"]


def _valid_dataset(prefix: str) -> tuple[SyntheticDataset, date]:
    reference_date = date(2026, 6, 1)
    config = SyntheticDataConfig(
        schema_version="1.0", seed=92, reference_date=reference_date,
        counts=EntityCounts(employees=30, departments=5, projects=12, skills=20,
                            technologies=12, clients=8, offices=4),
        ground_truth_dir="data/ground_truth", documents_dir="data/documents",
    )
    generated = generate_initial_dataset(config)
    new_ids = {
        (entity.entity_type, getattr(entity, ENTITY_ID_FIELDS[entity.entity_type])):
        f"{prefix}-{getattr(entity, ENTITY_ID_FIELDS[entity.entity_type])}"
        for entity in generated.entities
    }
    entities = [
        entity.model_copy(update={
            ENTITY_ID_FIELDS[entity.entity_type]: new_ids[
                (entity.entity_type, getattr(entity, ENTITY_ID_FIELDS[entity.entity_type]))
            ]
        })
        for entity in generated.entities
    ]
    relationships = [
        edge.model_copy(update={
            "source_id": new_ids[(edge.source_type, edge.source_id)],
            "target_id": new_ids[(edge.target_type, edge.target_id)],
        })
        for edge in generated.relationships
    ]
    return SyntheticDataset(entities, relationships), reference_date


def test_all_relationship_types_repeat_ingestion_direction_and_typed_properties():
    nodes, edges = _full_graph(f"relationship-all-{uuid4().hex}")

    def body(session: Session) -> None:
        assert ingest_nodes(session, nodes, batch_size=4) == len(nodes)
        assert ingest_relationships(session, nodes, edges, batch_size=4) == len(edges)
        assert ingest_relationships(session, nodes, edges, batch_size=4) == len(edges)
        for edge in edges:
            assert _relationship_count(session, edge) == 1

        for edge in edges:
            if edge.relationship_type not in {"WORKS_ON", "HAS_SKILL", "REQUIRES_SKILL", "HAS_EXPERIENCE_WITH"}:
                continue
            source_label, target_label = RELATIONSHIP_ENDPOINTS[edge.relationship_type]
            source_field, target_field = ENTITY_ID_FIELDS[source_label], ENTITY_ID_FIELDS[target_label]
            query = (
                f"MATCH (s:{source_label} {{{source_field}: $source}})"
                f"-[r:{edge.relationship_type}]->"
                f"(t:{target_label} {{{target_field}: $target}}) RETURN properties(r) AS props"
            )
            props = session.run(query, source=edge.source_id, target=edge.target_id).single()["props"]
            assert props["revision"] == edge.revision
            assert type(props["revision"]) is int
            if edge.relationship_type == "WORKS_ON":
                assert props["start_date"] == Date(2025, 1, 1)
                assert props["end_date"] == Date(2025, 12, 31)
                assert type(props["start_date"]) is Date and type(props["end_date"]) is Date
                assert props["allocation_percentage"] == 50.0 and type(props["allocation_percentage"]) is float
                assert props["role"] == "Engineer" and type(props["role"]) is str
            elif edge.relationship_type == "HAS_SKILL":
                assert props["proficiency"] == "advanced" and type(props["proficiency"]) is str
                assert props["years_experience"] == 4.0 and type(props["years_experience"]) is float
            elif edge.relationship_type == "REQUIRES_SKILL":
                assert props["required_proficiency"] == "intermediate"
                assert type(props["required_proficiency"]) is str
            else:
                assert props["years_experience"] == 3.0 and type(props["years_experience"]) is float

    _run_isolated(nodes, body)


def _work_batch_graph(prefix: str) -> tuple[list[Entity], list[Employee], list[Relationship]]:
    department = Department(department_id=f"{prefix}-D", name="Department", description="Test")
    employees = [Employee(employee_id=f"{prefix}-E{i}", first_name="A", last_name="B", email=f"{prefix}-{i}@test.invalid",
                          job_title="Analyst", hire_date=date(2020, 1, 1), employment_status="active")
                 for i in range(1, 6)]
    edges = [Relationship(relationship_type="WORKS_IN", source_type="Employee", source_id=employee.employee_id,
                          target_type="Department", target_id=department.department_id, revision=1)
             for employee in employees]
    return [department, *employees], employees, edges


def test_partial_commit_batch_atomicity_and_full_replay_after_endpoint_repair():
    prefix = f"relationship-batch-{uuid4().hex}"
    nodes, employees, edges = _work_batch_graph(prefix)
    missing_employee = employees[2]

    def body(session: Session) -> None:
        ingest_nodes(session, [node for node in nodes if node is not missing_employee])
        # Seed a preexisting edge in the failing batch. It must keep its snapshot.
        session.run(
            "MATCH (e:Employee {employee_id: $employee}), (d:Department {department_id: $department}) "
            "CREATE (e)-[:WORKS_IN {revision: 9, marker: 'keep'}]->(d)",
            employee=employees[3].employee_id, department=nodes[0].department_id,
        ).consume()

        with pytest.raises(RelationshipBatchIngestionError) as error:
            ingest_relationships(session, nodes, edges, batch_size=2)
        assert error.value.relationship_type == "WORKS_IN"
        assert error.value.batch_number == 2
        assert error.value.failure_kind == "endpoint validation"
        # Batch one committed. Neither edge in batch two was created or modified,
        # and batch three was never processed.
        assert [_relationship_count(session, edge) for edge in edges] == [1, 1, 0, 1, 0]
        snapshot = session.run(
            "MATCH (:Employee {employee_id: $employee})-[r:WORKS_IN]->() RETURN properties(r) AS props",
            employee=employees[3].employee_id,
        ).single()["props"]
        assert snapshot == {"revision": 9, "marker": "keep"}

        session.run(
            "MATCH (:Employee {employee_id: $employee})-[r:WORKS_IN]->() "
            "SET r.revision = 8, r.stale_test_property = 'remove-on-replay'",
            employee=employees[0].employee_id,
        ).consume()
        assert ingest_nodes(session, [missing_employee]) == 1
        assert ingest_relationships(session, nodes, edges, batch_size=2) == 5
        assert [_relationship_count(session, edge) for edge in edges] == [1, 1, 1, 1, 1]
        replayed_snapshot = session.run(
            "MATCH (:Employee {employee_id: $employee})-[r:WORKS_IN]->() RETURN properties(r) AS props",
            employee=employees[0].employee_id,
        ).single()["props"]
        assert replayed_snapshot == {"revision": 1}

    _run_isolated(nodes, body)


def test_real_transaction_rollback_after_write_before_commit():
    nodes, edges = _full_graph(f"relationship-rollback-{uuid4().hex}")
    edge = edges[0]

    class FailAfterWriteSession:
        def __init__(self, session: Session, failure: RuntimeError) -> None:
            self.session = session
            self.failure = failure

        def execute_write(self, callback, *args):
            def write_then_fail(transaction, *callback_args):
                # Complete the production callback, then verify its write is
                # visible inside the transaction before aborting the commit.
                callback(transaction, *callback_args)
                rows = callback_args[2]
                visible = transaction.run(
                    "MATCH (:Employee {employee_id: $source})-[:WORKS_IN]->"
                    "(:Department {department_id: $target}) RETURN count(*) AS count",
                    source=rows[0]["source_id"], target=rows[0]["target_id"],
                ).single()["count"]
                assert visible == 1
                raise self.failure
            return self.session.execute_write(write_then_fail, *args)

    def body(session: Session) -> None:
        ingest_nodes(session, nodes)
        controlled_failure = RuntimeError("controlled test failure after write")
        with pytest.raises(RelationshipBatchIngestionError) as error:
            ingest_relationships(FailAfterWriteSession(session, controlled_failure), nodes, [edge])  # type: ignore[arg-type]
        assert error.value.__cause__ is controlled_failure
        assert _relationship_count(session, edge) == 0

    _run_isolated(nodes, body)


def test_duplicate_relationship_failure_kind_counts_and_properties_are_unchanged():
    nodes, edges = _full_graph(f"relationship-duplicate-{uuid4().hex}")
    edge = edges[13]

    def body(session: Session) -> None:
        ingest_nodes(session, nodes)
        source_label, target_label = RELATIONSHIP_ENDPOINTS[edge.relationship_type]
        source_field, target_field = ENTITY_ID_FIELDS[source_label], ENTITY_ID_FIELDS[target_label]
        session.run(
            f"MATCH (s:{source_label} {{{source_field}: $source}}), (t:{target_label} {{{target_field}: $target}}) "
            f"CREATE (s)-[:{edge.relationship_type} {{revision: 3, marker: 'first'}}]->(t), "
            f"(s)-[:{edge.relationship_type} {{revision: 5, marker: 'second'}}]->(t)",
            source=edge.source_id, target=edge.target_id,
        ).consume()
        before = session.run(
            f"MATCH (s:{source_label} {{{source_field}: $source}})-[r:{edge.relationship_type}]->"
            f"(t:{target_label} {{{target_field}: $target}}) RETURN properties(r) AS props ORDER BY props.revision",
            source=edge.source_id, target=edge.target_id,
        ).value("props")
        with pytest.raises(RelationshipBatchIngestionError) as error:
            ingest_relationships(session, nodes, [edge])
        assert error.value.failure_kind == "duplicate relationship"
        after = session.run(
            f"MATCH (s:{source_label} {{{source_field}: $source}})-[r:{edge.relationship_type}]->"
            f"(t:{target_label} {{{target_field}: $target}}) RETURN properties(r) AS props ORDER BY props.revision",
            source=edge.source_id, target=edge.target_id,
        ).value("props")
        assert _relationship_count(session, edge) == 2
        assert after == before == [{"revision": 3, "marker": "first"}, {"revision": 5, "marker": "second"}]

    _run_isolated(nodes, body)


def test_dataset_orchestration_reports_create_then_update_counts():
    dataset, reference_date = _valid_dataset(f"orchestration-{uuid4().hex}")

    def body(session: Session) -> None:
        first = ingest_dataset(session, dataset, reference_date, batch_size=100)
        assert first.nodes_processed == len(dataset.entities)
        assert first.nodes_created == len(dataset.entities)
        assert first.relationships_processed == len(dataset.relationships)
        assert first.relationships_created == len(dataset.relationships)

        updated_entities = dataset.entities.copy()
        employee_index = next(i for i, node in enumerate(updated_entities) if node.entity_type == "Employee")
        employee = updated_entities[employee_index]
        updated_name = f"{employee.first_name} Updated"
        updated_entities[employee_index] = employee.model_copy(update={"first_name": updated_name})
        updated_edges = dataset.relationships.copy()
        skill_index = next(i for i, edge in enumerate(updated_edges) if edge.relationship_type == "HAS_SKILL")
        skill_edge = updated_edges[skill_index]
        updated_years = float(skill_edge.properties["years_experience"]) + 1.0
        updated_revision = skill_edge.revision + 1
        updated_edges[skill_index] = skill_edge.model_copy(update={
            "properties": {**skill_edge.properties, "years_experience": updated_years},
            "revision": updated_revision,
        })
        def persisted_name():
            return session.run(
                "MATCH (e:Employee {employee_id: $id}) RETURN e.first_name AS name",
                id=employee.employee_id,
            ).single()["name"]

        def persisted_skill_properties():
            return session.run(
                "MATCH (:Employee {employee_id: $source})-[r:HAS_SKILL]->"
                "(:Skill {skill_id: $target}) RETURN r.years_experience AS years, r.revision AS revision",
                source=skill_edge.source_id, target=skill_edge.target_id,
            ).single().data()

        assert persisted_name() == employee.first_name
        assert persisted_skill_properties() == {
            "years": skill_edge.properties["years_experience"], "revision": skill_edge.revision,
        }
        updated = SyntheticDataset(updated_entities, updated_edges)
        second = ingest_dataset(session, updated, reference_date, batch_size=100)
        assert second.nodes_processed == len(dataset.entities)
        assert second.nodes_created == 0
        assert second.relationships_processed == len(dataset.relationships)
        assert second.relationships_created == 0
        assert persisted_name() == updated_name
        assert persisted_skill_properties() == {"years": updated_years, "revision": updated_revision}
        for node in updated_entities:
            field = ENTITY_ID_FIELDS[node.entity_type]
            assert session.run(
                f"MATCH (n:{node.entity_type} {{{field}: $id}}) RETURN count(n) AS count",
                id=getattr(node, field),
            ).single()["count"] == 1
        assert all(_relationship_count(session, edge) == 1 for edge in dataset.relationships)

    _run_isolated(dataset.entities, body)


def test_orchestration_relationship_failure_reports_confirmed_nodes_and_replays():
    dataset, reference_date = _valid_dataset(f"orchestration-replay-{uuid4().hex}")

    class FailLaterRelationshipBatch:
        def __init__(self, session: Session) -> None:
            self.session = session
            self.relationship_batches = 0
            self.controlled = RuntimeError("controlled failure after transactional write")

        def execute_write(self, callback, *args):
            if callback is write_relationship_batch:
                self.relationship_batches += 1
                if self.relationship_batches == 2:
                    def write_then_fail(transaction, *callback_args):
                        callback(transaction, *callback_args)
                        rows = callback_args[2]
                        first = rows[0]
                        assert transaction.run(
                            "MATCH (:Employee {employee_id: $source})-[r:WORKS_IN]->"
                            "(:Department {department_id: $target}) RETURN count(r) AS count",
                            source=first["source_id"], target=first["target_id"],
                        ).single()["count"] == 1
                        raise self.controlled
                    return self.session.execute_write(write_then_fail, *args)
            return self.session.execute_write(callback, *args)

    def body(session: Session) -> None:
        proxy = FailLaterRelationshipBatch(session)
        with pytest.raises(DatasetIngestionError) as error:
            ingest_dataset(proxy, dataset, reference_date, batch_size=5)  # type: ignore[arg-type]
        assert error.value.stage == "relationships"
        assert error.value.commit_outcome == "unknown"
        assert error.value.record_type == "WORKS_IN"
        assert error.value.batch_number == 2
        assert error.value.__cause__.__cause__ is proxy.controlled
        assert error.value.confirmed.nodes_processed == len(dataset.entities)
        assert error.value.confirmed.nodes_created == len(dataset.entities)
        assert error.value.confirmed.relationships_processed == 5
        assert error.value.confirmed.relationships_created == 5
        assert proxy.relationship_batches == 2
        work_edges = [edge for edge in dataset.relationships if edge.relationship_type == "WORKS_IN"]
        assert [_relationship_count(session, edge) for edge in work_edges] == [1] * 5 + [0] * (len(work_edges) - 5)
        assert all(
            session.run(
                f"MATCH (n:{entity.entity_type} "
                f"{{{ENTITY_ID_FIELDS[entity.entity_type]}: $id}}) RETURN count(n) AS count",
                id=getattr(entity, ENTITY_ID_FIELDS[entity.entity_type]),
            ).single()["count"] == 1
            for entity in dataset.entities
        )

        replay = ingest_dataset(session, dataset, reference_date, batch_size=5)
        assert replay.nodes_processed == len(dataset.entities)
        assert replay.nodes_created == 0
        assert replay.relationships_processed == len(dataset.relationships)
        assert replay.relationships_created == len(dataset.relationships) - 5
        assert all(_relationship_count(session, edge) == 1 for edge in dataset.relationships)

    _run_isolated(dataset.entities, body)
