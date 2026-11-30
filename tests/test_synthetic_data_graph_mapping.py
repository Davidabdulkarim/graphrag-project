"""Tests for synthetic graph identity mapping and dataset validation."""

from typing import get_args

import pytest

from graphrag.synthetic_data.config import EntityCounts, SyntheticDataConfig
from graphrag.synthetic_data.generator import SyntheticDataset, generate_initial_dataset
from graphrag.synthetic_data.graph_mapping import (
    ENTITY_ID_FIELDS,
    ENTITY_MODELS,
    RELATIONSHIP_TYPES,
    entity_identity,
    validate_entity_identities,
    validate_graph_references,
)
from graphrag.synthetic_data.schema import Department, Entity, RelationshipType
from graphrag.synthetic_data.validation import validate_synthetic_dataset


def small_config() -> SyntheticDataConfig:
    return SyntheticDataConfig(
        schema_version="1.0",
        seed=77,
        reference_date="2026-06-01",
        counts=EntityCounts(
            employees=30,
            departments=5,
            projects=12,
            skills=20,
            technologies=12,
            clients=8,
            offices=4,
        ),
        ground_truth_dir="data/ground_truth",
        documents_dir="data/documents",
    )


def test_mapping_covers_every_schema_entity_and_relationship_type():
    schema_entity_types = set(get_args(get_args(Entity)[0]))
    assert set(ENTITY_MODELS.values()) == schema_entity_types
    assert set(ENTITY_ID_FIELDS) == {model.__name__ for model in schema_entity_types}
    assert set(ENTITY_MODELS) == set(ENTITY_ID_FIELDS)
    assert RELATIONSHIP_TYPES == set(RelationshipType.__args__)
    assert {model.model_fields[field].annotation for model, field in (
        (ENTITY_MODELS[name], id_field) for name, id_field in ENTITY_ID_FIELDS.items()
    )} == {str}


def test_entity_identity_is_scoped_by_node_label():
    employee = ENTITY_MODELS["Employee"](employee_id="same", first_name="A", last_name="B",
                                          email="a@b.invalid", job_title="Analyst",
                                          hire_date="2020-01-01", employment_status="active")
    department = ENTITY_MODELS["Department"](department_id="same", name="D", description="Desc")

    assert entity_identity(employee) == ("Employee", "same")
    assert entity_identity(department) == ("Department", "same")


def test_generated_dataset_passes_graph_and_domain_validation():
    config = small_config()
    dataset = generate_initial_dataset(config)

    validate_synthetic_dataset(dataset, config.reference_date)


def test_graph_validation_rejects_duplicate_entity_identity():
    dataset = generate_initial_dataset(small_config())
    with pytest.raises(ValueError, match="duplicate entity identity"):
        validate_graph_references(dataset.entities + [dataset.entities[0]], dataset.relationships)


def test_graph_validation_rejects_duplicate_raw_entity_id_across_types():
    dataset = generate_initial_dataset(small_config())
    employee = next(entity for entity in dataset.entities if entity.entity_type == "Employee")
    department = next(entity for entity in dataset.entities if entity.entity_type == "Department")
    duplicate_id_department = department.model_copy(update={"department_id": employee.employee_id})

    with pytest.raises(ValueError, match="duplicate entity ID"):
        validate_graph_references(
            [*dataset.entities, duplicate_id_department], dataset.relationships,
        )


def test_focused_entity_identity_validation_preserves_global_raw_id_rule():
    employee = ENTITY_MODELS["Employee"](
        employee_id="same", first_name="A", last_name="B", email="a@b.invalid",
        job_title="Analyst", hire_date="2020-01-01", employment_status="active",
    )
    department = ENTITY_MODELS["Department"](
        department_id="same", name="D", description="Desc",
    )

    with pytest.raises(ValueError, match="duplicate entity ID: same"):
        validate_entity_identities([employee, department])


@pytest.mark.parametrize("byte_count", [7679, 7680, 7681])
@pytest.mark.parametrize("character", ["a", "\u00e9", "\u754c", "\U0001f600"])
def test_mapped_ids_obey_the_inclusive_utf8_byte_limit(byte_count, character):
    repetitions, remainder = divmod(byte_count, len(character.encode("utf-8")))
    identifier = character * repetitions + "a" * remainder
    department = Department(department_id=identifier, name="D", description="Desc")

    if byte_count <= 7680:
        assert validate_entity_identities([department]) == {("Department", identifier): department}
    else:
        with pytest.raises(ValueError, match=r"^Department\.department_id exceeds the 7,680-byte UTF-8 limit$"):
            validate_entity_identities([department])


@pytest.mark.parametrize("label", ENTITY_ID_FIELDS)
def test_utf8_limit_applies_to_every_mapped_entity_id(label):
    dataset = generate_initial_dataset(small_config())
    entity = next(entity for entity in dataset.entities if entity.entity_type == label)
    field = ENTITY_ID_FIELDS[label]
    oversized = entity.model_copy(update={field: "a" * 7681})

    with pytest.raises(ValueError, match=rf"^{label}\.{field} exceeds the 7,680-byte UTF-8 limit$"):
        validate_entity_identities([oversized])


def test_graph_identity_validation_rejects_invalid_unicode():
    invalid_id = "private-identifier\ud800"
    department = Department(department_id="D", name="D", description="Desc")
    department = department.model_copy(update={"department_id": invalid_id})

    with pytest.raises(ValueError, match=r"^Department\.department_id must be valid UTF-8$"):
        validate_entity_identities([department])


@pytest.mark.parametrize("endpoint", ["source_id", "target_id"])
def test_graph_reference_validation_rejects_invalid_unicode_before_membership(endpoint):
    dataset = generate_initial_dataset(small_config())
    edge = dataset.relationships[0].model_copy(update={endpoint: "private-identifier\ud800"})

    with pytest.raises(ValueError, match=rf"^{edge.relationship_type}\.{endpoint} must be valid UTF-8$"):
        validate_graph_references(dataset.entities, [edge])


def test_graph_validation_rejects_duplicate_relationship_identity():
    dataset = generate_initial_dataset(small_config())
    edge = dataset.relationships[0]
    duplicate = edge.model_copy(update={"properties": {"different": "mutable data"}})

    with pytest.raises(ValueError, match="duplicate relationship"):
        validate_graph_references(dataset.entities, [*dataset.relationships, duplicate])


def test_graph_validation_rejects_missing_endpoint():
    dataset = generate_initial_dataset(small_config())
    edge = dataset.relationships[0].model_copy(update={"target_id": "missing"})

    with pytest.raises(ValueError, match="missing endpoint"):
        validate_graph_references(dataset.entities, [edge, *dataset.relationships[1:]])


def test_graph_validation_rejects_endpoint_type_mismatch():
    dataset = generate_initial_dataset(small_config())
    edge = dataset.relationships[0].model_copy(update={"source_type": "Skill"})

    with pytest.raises(ValueError, match="must connect"):
        validate_graph_references(dataset.entities, [edge, *dataset.relationships[1:]])


def test_graph_validation_checks_endpoint_identity_with_declared_type():
    dataset = generate_initial_dataset(small_config())
    edge = next(edge for edge in dataset.relationships if edge.relationship_type == "LOCATED_AT")
    employee = next(entity for entity in dataset.entities if entity.entity_type == "Employee")
    # The relationship still declares Department -> Office, but its target ID
    # belongs to an existing Employee instead of an Office.
    wrong_type = edge.model_copy(update={"target_id": employee.employee_id})

    with pytest.raises(ValueError, match="missing endpoint"):
        validate_graph_references(
            dataset.entities,
            [wrong_type if current is edge else current for current in dataset.relationships],
        )
