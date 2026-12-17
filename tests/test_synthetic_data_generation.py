"""Tests for curated catalogs and deterministic initial dataset generation."""

from datetime import date, timedelta
import os
from pathlib import Path
import subprocess
import sys

import pytest

from graphrag.synthetic_data.catalogs import (
    DEPARTMENT_NAMES, INDUSTRIES, JOB_FAMILIES, JOB_TITLES, OFFICE_LOCATIONS,
    PROJECT_DOMAINS, skill_catalog, technology_catalog,
)
from graphrag.synthetic_data.config import EntityCounts, SyntheticDataConfig
from graphrag.synthetic_data.generator import (
    SyntheticDataset, generate_initial_dataset, initial_counts,
    validate_catalog_capacity, validate_organizational_dataset,
    validate_project_dataset, _assignment_fits,
)
from graphrag.synthetic_data.schema import Relationship


def config(seed=77):
    return SyntheticDataConfig(
        schema_version="1.0", seed=seed, reference_date="2026-06-01",
        initial_entity_fraction=0.8,
        counts=EntityCounts(employees=30, departments=5, projects=12, skills=20,
                            technologies=12, clients=8, offices=4),
    )


def canonical(dataset):
    return (
        [entity.model_dump(mode="json") for entity in dataset.entities],
        [edge.model_dump(mode="json") for edge in dataset.relationships],
    )


def test_curated_catalogs_cover_roles_and_domains_without_duplicate_names():
    assert len(JOB_FAMILIES) >= 5
    assert "CEO" in JOB_TITLES
    assert all(f"{family.name} Director" in JOB_TITLES for family in JOB_FAMILIES)
    assert all(family.titles and family.skills and family.technologies for family in JOB_FAMILIES)
    assert len(DEPARTMENT_NAMES) >= 50
    assert len(INDUSTRIES) >= 10
    assert len(OFFICE_LOCATIONS) >= 10
    assert len(PROJECT_DOMAINS) >= 8
    assert len(technology_catalog()) >= 120
    assert len({name for name, _ in skill_catalog()}) == len(skill_catalog())
    assert len({name for name, _ in technology_catalog()}) == len(technology_catalog())


def test_initial_counts_apply_configured_fraction_to_all_entity_types():
    assert initial_counts(config()) == {
        "employees": 24, "departments": 4, "projects": 10, "skills": 16,
        "technologies": 10, "clients": 6, "offices": 3,
    }


def test_initial_dataset_is_reproducible_and_has_unique_stable_ids():
    first = generate_initial_dataset(config())
    second = generate_initial_dataset(config())
    assert canonical(first) == canonical(second)
    ids = [next(getattr(entity, field) for field in type(entity).model_fields if field.endswith("_id"))
           for entity in first.entities]
    assert len(ids) == len(set(ids))
    assert {entity.entity_type for entity in first.entities} == {
        "Employee", "Department", "Project", "Skill", "Technology", "Client", "Office"
    }
    assert len(first.entities) == sum(initial_counts(config()).values())


def test_initial_dataset_is_reproducible_across_python_hash_seeds():
    script = """
import json
import sys

sys.path.insert(0, "src")

from graphrag.ingestion import _prepare_dataset
from graphrag.reconciliation import _snapshot
from graphrag.synthetic_data.config import load_synthetic_data_config
from graphrag.synthetic_data.generator import generate_initial_dataset

config = load_synthetic_data_config()
dataset = generate_initial_dataset(config)
print(json.dumps([
    _snapshot(*_prepare_dataset(dataset, config.reference_date, None, 500)).digest(),
    [entity.model_dump(mode="json") for entity in dataset.entities],
    [edge.model_dump(mode="json") for edge in dataset.relationships],
], sort_keys=True))
"""
    project_root = Path(__file__).resolve().parents[1]
    environment = {
        key: value for key, value in os.environ.items()
        if key.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL"}
    }
    datasets = [
        subprocess.check_output(
            [sys.executable, "-s", "-P", "-B", "-c", script],
            cwd=project_root,
            env={**environment, "PYTHONHASHSEED": hash_seed},
            timeout=30,
        )
        for hash_seed in ("1", "2")
    ]
    assert datasets[0] == datasets[1]


def test_seed_changes_generated_people_while_ids_remain_stable():
    left = generate_initial_dataset(config(seed=77))
    right = generate_initial_dataset(config(seed=78))
    left_people = [e for e in left.entities if e.entity_type == "Employee"]
    right_people = [e for e in right.entities if e.entity_type == "Employee"]
    assert [e.employee_id for e in left_people] == [e.employee_id for e in right_people]
    assert [e.first_name for e in left_people] != [e.first_name for e in right_people]


def test_organizational_relationships_obey_ceo_department_and_office_rules():
    graph = generate_initial_dataset(config())
    type_counts = {}
    for edge in graph.relationships:
        type_counts[edge.relationship_type] = type_counts.get(edge.relationship_type, 0) + 1
    employees = [e for e in graph.entities if e.entity_type == "Employee"]
    ceos = [e for e in employees if e.job_title == "CEO"]
    assert len(ceos) == 1
    assert type_counts["REPORTS_TO"] == len(employees) - 1
    assert type_counts["WORKS_IN"] == len(employees)
    assert type_counts["BASED_AT"] == len(employees)
    validate_organizational_dataset(graph, initial_counts(config()))


def test_validator_rejects_duplicate_relationships_missing_references_and_cycles():
    graph = generate_initial_dataset(config())
    with pytest.raises(ValueError, match="duplicate relationship"):
        validate_organizational_dataset(SyntheticDataset(graph.entities, graph.relationships + [graph.relationships[0]]))

    missing = graph.relationships[0].model_copy(update={"target_id": "missing-office"})
    with pytest.raises(ValueError, match="missing endpoint"):
        validate_organizational_dataset(SyntheticDataset(graph.entities, [missing, *graph.relationships[1:]]))

    reports = [edge for edge in graph.relationships if edge.relationship_type == "REPORTS_TO"]
    e2, e3 = "EMP-000002", "EMP-000003"
    replacements = []
    for edge in graph.relationships:
        if edge.relationship_type == "REPORTS_TO" and edge.source_id == e2:
            replacements.append(edge.model_copy(update={"target_id": e3}))
        elif edge.relationship_type == "REPORTS_TO" and edge.source_id == e3:
            replacements.append(edge.model_copy(update={"target_id": e2}))
        else:
            replacements.append(edge)
    with pytest.raises(ValueError, match="cycle"):
        validate_organizational_dataset(SyntheticDataset(graph.entities, replacements))


def test_impossible_org_counts_are_rejected():
    bad = config()
    bad.counts.employees = 4
    bad.counts.departments = 4
    with pytest.raises(ValueError, match="employee count"):
        generate_initial_dataset(bad)


def test_curated_catalogs_cover_production_targets_and_reject_insufficient_capacity():
    production = SyntheticDataConfig(
        schema_version="1.0", seed=1, reference_date="2026-01-01",
        counts=EntityCounts(employees=1000, departments=50, projects=2000, skills=200,
                            technologies=100, clients=150, offices=10),
    )
    validate_catalog_capacity(production)
    for key, requested in (("departments", 51), ("offices", 11),
                           ("skills", len(skill_catalog()) + 1),
                           ("technologies", len(technology_catalog()) + 1)):
        counts = production.counts.model_copy(update={key: requested})
        unsupported = production.model_copy(update={"counts": counts})
        with pytest.raises(ValueError, match=f"configured {key} count"):
            validate_catalog_capacity(unsupported)


def test_projects_have_all_relationships_competencies_and_workload_invariants():
    graph = generate_initial_dataset(config())
    edge_types = {edge.relationship_type for edge in graph.relationships}
    assert {
        "WORKS_ON", "MANAGES", "HAS_SKILL", "HAS_EXPERIENCE_WITH", "REQUIRES_SKILL",
        "USES_TECHNOLOGY", "DEPENDS_ON", "DELIVERED_FOR", "OWNS", "RELATED_TO",
    } <= edge_types
    employees = [entity for entity in graph.entities if entity.entity_type == "Employee"]
    for employee in employees:
        assert 3 <= sum(edge.relationship_type == "HAS_SKILL" and edge.source_id == employee.employee_id
                        for edge in graph.relationships) <= 10
    projects = [entity for entity in graph.entities if entity.entity_type == "Project"]
    for project in projects:
        relations = [edge for edge in graph.relationships if edge.target_type == "Project" and edge.target_id == project.project_id]
        manager = next(edge for edge in relations if edge.relationship_type == "MANAGES")
        assert any(edge.relationship_type == "WORKS_ON" and edge.source_id == manager.source_id for edge in relations)
        assert len([edge for edge in relations if edge.relationship_type == "OWNS"]) == 1
    validate_project_dataset(graph, config().reference_date)


@pytest.mark.parametrize(
    ("first_end_day", "expected"),
    [(2, True), (3, False)],
    ids=["adjacent", "overlap-on-inclusive-end"],
)
def test_assignment_fits_across_assignment_changeover(first_end_day, expected):
    january_1 = date(2026, 1, 1)
    january_3 = date(2026, 1, 3)
    january_4 = date(2026, 1, 4)
    workloads = {
        "employee": [
            (january_1, date(2026, 1, first_end_day), 60.0),
            (january_3, january_4, 60.0),
        ],
    }

    assert _assignment_fits("employee", january_1, january_4, 30.0, workloads) is expected


@pytest.mark.parametrize(
    ("allocation", "expected"),
    [(40.0, True), (40.0000005, True), (40.000002, False)],
    ids=["exactly-100", "within-tolerance", "above-tolerance"],
)
def test_assignment_fits_at_allocation_limit(allocation, expected):
    january_3 = date(2026, 1, 3)
    january_4 = date(2026, 1, 4)
    workloads = {"employee": [(date(2026, 1, 1), january_3, 60.0)]}

    assert _assignment_fits("employee", january_3, january_4, allocation, workloads) is expected


def test_assignment_fits_on_latest_representable_date():
    workloads = {"employee": [(date.max, date.max, 60.0)]}

    assert _assignment_fits("employee", date.max, date.max, 40.0, workloads)


def test_project_dependency_cycle_and_overlapping_allocation_are_rejected():
    graph = generate_initial_dataset(config())
    dependency = next(edge for edge in graph.relationships if edge.relationship_type == "DEPENDS_ON")
    back_edge = dependency.model_copy(update={"source_id": dependency.target_id, "target_id": dependency.source_id})
    with pytest.raises(ValueError, match="dependencies contain a cycle"):
        validate_project_dataset(SyntheticDataset(graph.entities, [*graph.relationships, back_edge]), config().reference_date)

    workload = {"EMP-000001": [(config().reference_date, config().reference_date + timedelta(days=4), 60)]}
    assert not _assignment_fits("EMP-000001", config().reference_date + timedelta(days=2),
                                config().reference_date + timedelta(days=8), 50, workload)
    assert _assignment_fits("EMP-000001", config().reference_date + timedelta(days=5),
                            config().reference_date + timedelta(days=8), 50, workload)

    project_by_id = {entity.project_id: entity for entity in graph.entities if entity.entity_type == "Project"}
    work_edges = [edge for edge in graph.relationships if edge.relationship_type == "WORKS_ON"]
    employee_by_id = {entity.employee_id: entity for entity in graph.entities if entity.entity_type == "Employee"}
    overload = None
    for existing in work_edges:
        first_project = project_by_id[existing.target_id]
        for target_project in project_by_id.values():
            if target_project.project_id == first_project.project_id or target_project.status.value == "cancelled":
                continue
            overlaps = first_project.start_date <= target_project.end_date and target_project.start_date <= first_project.end_date
            already_assigned = any(edge.target_id == target_project.project_id and edge.source_id == existing.source_id
                                   for edge in work_edges)
            is_manager = any(edge.relationship_type == "MANAGES" and edge.target_id == target_project.project_id
                             and edge.source_id == existing.source_id for edge in graph.relationships)
            if (overlaps and not already_assigned and not is_manager
                    and employee_by_id[existing.source_id].hire_date <= target_project.start_date):
                overload = Relationship(
                    relationship_type="WORKS_ON", source_type="Employee", source_id=existing.source_id,
                    target_type="Project", target_id=target_project.project_id,
                    properties={"role": "Additional contributor", "allocation_percentage": 100,
                                "start_date": target_project.start_date, "end_date": target_project.end_date},
                )
                break
        if overload:
            break
    assert overload is not None
    with pytest.raises(ValueError, match="exceeds 100%"):
        validate_project_dataset(SyntheticDataset(graph.entities, [*graph.relationships, overload]), config().reference_date)


def test_cancelled_project_assignments_are_excluded_from_workload():
    graph = generate_initial_dataset(config())
    cancelled = next(project for project in graph.entities
                     if project.entity_type == "Project" and project.status.value == "cancelled")
    altered = []
    for edge in graph.relationships:
        if edge.relationship_type == "WORKS_ON" and edge.target_id == cancelled.project_id:
            properties = dict(edge.properties)
            properties["allocation_percentage"] = 100
            altered.append(edge.model_copy(update={"properties": properties}))
        else:
            altered.append(edge)
    validate_project_dataset(SyntheticDataset(graph.entities, altered), config().reference_date)
