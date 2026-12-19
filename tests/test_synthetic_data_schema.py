"""Validation tests for synthetic dataset configuration and graph schema."""

from datetime import date

import pytest
from pydantic import ValidationError

from graphrag.synthetic_data.config import load_synthetic_data_config
from graphrag.synthetic_data.schema import (
    Employee,
    EmploymentStatus,
    Project,
    ProjectPriority,
    ProjectStatus,
    Proficiency,
    Relationship,
)


def test_loads_development_configuration():
    config = load_synthetic_data_config()
    assert config.counts.employees == 50
    assert config.initial_entity_fraction == 0.8
    assert config.reference_date == date(2026, 11, 26)


def test_configuration_rejects_bad_counts(tmp_path):
    path = tmp_path / "synthetic_data.yml"
    path.write_text(
        "schema_version: '1'\nseed: 1\nreference_date: 2026-01-01\n"
        "counts: {employees: 0, departments: 1, projects: 1, skills: 1, technologies: 1, clients: 1, offices: 1}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValidationError, match=r"counts\.employees"):
        load_synthetic_data_config(path)


_CUSTOM_CONFIG_YAML = """\
schema_version: '1.0'
seed: 17
reference_date: 2026-01-02
counts: {employees: 3, departments: 1, projects: 1, skills: 1, technologies: 1, clients: 1, offices: 1}
"""


@pytest.mark.parametrize("key", ["seed", "reference_date", "schema_version", "counts", "employees"])
def test_duplicate_explicit_configuration_is_rejected(tmp_path, key):
    path = tmp_path / "custom.yml"
    text = _CUSTOM_CONFIG_YAML + f"{key}: private-marker\n"
    if key == "employees":
        text = _CUSTOM_CONFIG_YAML.replace("employees: 3", "employees: 3, employees: 4")
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="synthetic_data.yml contains a duplicate YAML setting") as error:
        load_synthetic_data_config(path)
    assert "private-marker" not in str(error.value)


@pytest.mark.parametrize("invalid", [b"seed: [private-marker", b"seed: private-marker\xff"])
def test_synthetic_parser_hides_input(tmp_path, invalid):
    path = tmp_path / "custom.yml"
    path.write_bytes(invalid)
    with pytest.raises(ValueError) as error:
        load_synthetic_data_config(path)
    assert str(error.value) == "synthetic_data.yml contains invalid YAML."
    assert error.value.__context__ is error.value.__cause__ is None


@pytest.mark.parametrize("field", ["seed: 17", "employees: 3"])
def test_boolean_is_not_a_seed_or_count(tmp_path, field):
    path = tmp_path / "custom.yml"
    path.write_text(_CUSTOM_CONFIG_YAML.replace(field, field.split(":")[0] + ": true"), encoding="utf-8")
    with pytest.raises(ValidationError):
        load_synthetic_data_config(path)


def test_explicit_synthetic_seed_overrides_merged_default(tmp_path):
    path = tmp_path / "custom.yml"
    path.write_text("<<: {seed: 100}\n" + _CUSTOM_CONFIG_YAML, encoding="utf-8")
    assert load_synthetic_data_config(path).seed == 17


@pytest.mark.parametrize("absolute", [False, True], ids=["relative", "absolute"])
def test_loads_custom_configuration(tmp_path, monkeypatch, absolute):
    config_directory = tmp_path / "configs"
    config_directory.mkdir()
    config_path = config_directory / "custom.yml"
    config_path.write_text(_CUSTOM_CONFIG_YAML, encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    config = load_synthetic_data_config(config_path if absolute else "configs/custom.yml")

    assert config.schema_version == "1.0"
    assert config.seed == 17
    assert config.reference_date == date(2026, 1, 2)
    assert config.counts.employees == 3
    assert config.initial_entity_fraction == 0.8


@pytest.mark.parametrize("key", ["ground_truth_dir", "documents_dir"])
def test_configuration_rejects_removed_output_key(tmp_path, key):
    config_path = tmp_path / "custom.yml"
    config_path.write_text(f"{_CUSTOM_CONFIG_YAML}{key}: unused\n", encoding="utf-8")

    with pytest.raises(ValidationError) as error:
        load_synthetic_data_config(config_path)

    assert [(item["loc"], item["type"]) for item in error.value.errors()] == [
        ((key,), "extra_forbidden"),
    ]


def test_config_requires_mapping(tmp_path):
    path = tmp_path / "synthetic_data.yml"
    path.write_text("- invalid\n", encoding="utf-8")
    with pytest.raises(ValueError, match="YAML mapping"):
        load_synthetic_data_config(path)


def test_employee_and_project_date_rules():
    with pytest.raises(ValidationError, match="termination_date"):
        Employee(
            employee_id="E1", first_name="A", last_name="B", email="a@fictional.invalid",
            job_title="Analyst", hire_date="2020-01-01", employment_status=EmploymentStatus.TERMINATED,
        )
    with pytest.raises(ValidationError, match="end_date"):
        Project(
            project_id="P1", name="Project", description="Test", status=ProjectStatus.ACTIVE,
            priority=ProjectPriority.HIGH, start_date="2026-05-02", end_date="2026-05-01",
            budget=10, currency="USD",
        )


def test_relationship_type_direction_and_properties_are_validated():
    edge = Relationship(
        relationship_type="HAS_SKILL", source_type="Employee", source_id="E1",
        target_type="Skill", target_id="S1",
        properties={"proficiency": "advanced", "years_experience": 4},
    )
    assert edge.properties["proficiency"] == Proficiency.ADVANCED.value
    assert edge.identity == ("E1", "HAS_SKILL", "S1")
    assert edge.revision == 1

    with pytest.raises(ValidationError, match="must connect"):
        Relationship(
            relationship_type="WORKS_IN", source_type="Department", source_id="D1",
            target_type="Employee", target_id="E1",
        )
    with pytest.raises(ValidationError):
        Relationship(
            relationship_type="HAS_SKILL", source_type="Employee", source_id="E1",
            target_type="Skill", target_id="S1",
            properties={"proficiency": "guru", "years_experience": -1},
        )
    with pytest.raises(ValidationError):
        Relationship(
            relationship_type="REPORTS_TO", source_type="Employee", source_id="E1",
            target_type="Employee", target_id="E2", properties={"role": "manager"},
        )


def test_work_assignment_validates_dates_allocation_and_revision():
    with pytest.raises(ValidationError):
        Relationship(
            relationship_type="WORKS_ON", source_type="Employee", source_id="E1",
            target_type="Project", target_id="P1", revision=0,
            properties={"role": "Engineer", "allocation_percentage": 120,
                        "start_date": "2026-02-01", "end_date": "2026-01-01"},
        )
