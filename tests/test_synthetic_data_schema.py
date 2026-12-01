"""Validation tests for synthetic dataset configuration and graph schema."""

from datetime import date
import os

import pytest
import yaml
from pydantic import ValidationError

from graphrag.synthetic_data import config as synthetic_config
from graphrag.synthetic_data.config import SyntheticDataConfig, load_synthetic_data_config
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
        "counts: {employees: 0, departments: 1, projects: 1, skills: 1, technologies: 1, clients: 1, offices: 1}\n"
        "ground_truth_dir: data/ground_truth\ndocuments_dir: data/documents\n",
        encoding="utf-8",
    )
    with pytest.raises(ValidationError, match=r"counts\.employees"):
        load_synthetic_data_config(path)


@pytest.fixture
def output_config(tmp_path, monkeypatch):
    project_root = tmp_path / "project"
    project_root.mkdir()
    monkeypatch.setattr(synthetic_config, "PROJECT_ROOT", project_root)
    return {
        "schema_version": "1",
        "seed": 1,
        "reference_date": date(2026, 1, 1),
        "counts": dict.fromkeys(
            ("employees", "departments", "projects", "skills", "technologies", "clients", "offices"), 1
        ),
        "ground_truth_dir": "data/ground_truth",
        "documents_dir": "data/documents",
    }


@pytest.mark.parametrize(
    ("truth", "documents"),
    [
        ("data/documents", "data/other/../documents"),
        ("data", "data/documents"),
        ("data/documents", "data"),
    ],
    ids=["parent-component-alias", "truth-is-parent", "documents-is-parent"],
)
def test_configuration_rejects_overlapping_output_paths(output_config, truth, documents):
    output_config.update(ground_truth_dir=truth, documents_dir=documents)

    with pytest.raises(ValidationError, match="ground_truth_dir and documents_dir must be separate directories"):
        SyntheticDataConfig.model_validate(output_config)


def test_relative_outputs_use_project_root_with_custom_yaml(output_config, tmp_path, monkeypatch):
    config_directory = tmp_path / "configs"
    config_directory.mkdir()
    output_config["documents_dir"] = str(synthetic_config.PROJECT_ROOT / "data" / "ground_truth")
    (config_directory / "custom.yml").write_text(yaml.safe_dump(output_config), encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    with pytest.raises(ValidationError, match="ground_truth_dir and documents_dir must be separate directories"):
        load_synthetic_data_config("configs/custom.yml")


def test_configuration_preserves_distinct_missing_output_paths(output_config):
    output_config["ground_truth_dir"] = "data/./other/../ground_truth"

    config = SyntheticDataConfig.model_validate(output_config)

    assert config.ground_truth_dir == output_config["ground_truth_dir"]
    assert config.documents_dir == output_config["documents_dir"]
    assert not (synthetic_config.PROJECT_ROOT / "data").exists()


def test_configuration_rejects_output_directory_symlink_alias(output_config):
    target = synthetic_config.PROJECT_ROOT / "data" / "documents"
    target.mkdir(parents=True)
    link = target.with_name("ground_truth")
    try:
        link.symlink_to(target, target_is_directory=True)
    except (NotImplementedError, OSError):
        pytest.skip("directory symlink creation is unavailable")

    with pytest.raises(ValidationError, match="ground_truth_dir and documents_dir must be separate directories"):
        SyntheticDataConfig.model_validate(output_config)


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows path semantics")
@pytest.mark.parametrize("field", ["ground_truth_dir", "documents_dir"])
@pytest.mark.parametrize(
    "path",
    [r"{drive}data\output", r"\data\output", "/data/output"],
    ids=["drive-relative", "backslash-rooted", "slash-rooted"],
)
def test_configuration_rejects_ambiguous_windows_output_paths(output_config, field, path):
    output_config[field] = path.format(drive=synthetic_config.PROJECT_ROOT.drive)

    with pytest.raises(ValidationError, match=rf"{field} must be project-root-relative or fully absolute"):
        SyntheticDataConfig.model_validate(output_config)


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows path semantics")
@pytest.mark.parametrize("field", ["ground_truth_dir", "documents_dir"])
@pytest.mark.parametrize(
    "path",
    [
        r"\\?\C:\data\output",
        "//?/UNC/example.invalid/share/output",
        r"/\./PIPE/output",
        r"\??\C:\data\output",
        r"\\??\C:\data\output",
    ],
    ids=["extended-drive", "extended-unc", "device", "nt-prefix", "unc-shaped-nt-prefix"],
)
def test_configuration_rejects_windows_namespace_paths_before_resolution(output_config, monkeypatch, field, path):
    output_config[field] = path
    resolved_paths = []

    def record_resolution(path, *, strict):
        resolved_paths.append(path)
        return path

    with monkeypatch.context() as patch:
        patch.setattr(type(synthetic_config.PROJECT_ROOT), "resolve", record_resolution)
        with pytest.raises(ValidationError, match=rf"{field} cannot use a Windows extended-length or device path"):
            SyntheticDataConfig.model_validate(output_config)

    expected_paths = []
    if field == "documents_dir":
        expected_paths.append(synthetic_config.PROJECT_ROOT / output_config["ground_truth_dir"])
    assert resolved_paths == expected_paths


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows path semantics")
def test_configuration_rejects_extended_windows_alias_of_missing_output(output_config):
    output_path = synthetic_config.PROJECT_ROOT / "missing" / "output"
    assert not output_path.exists()
    output_config.update(ground_truth_dir=str(output_path), documents_dir=f"\\\\?\\{output_path}")

    with pytest.raises(ValidationError, match="documents_dir cannot use a Windows extended-length or device path"):
        SyntheticDataConfig.model_validate(output_config)


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows path semantics")
def test_configuration_accepts_standard_unc_output_path(output_config, monkeypatch):
    unc_path = r"\\example.invalid\share\output"
    output_config["documents_dir"] = unc_path
    resolved_paths = []

    def record_resolution(path, *, strict):
        resolved_paths.append(path)
        return path

    path_type = type(synthetic_config.PROJECT_ROOT)
    with monkeypatch.context() as patch:
        patch.setattr(path_type, "resolve", record_resolution)
        config = SyntheticDataConfig.model_validate(output_config)

    assert config.documents_dir == unc_path
    assert resolved_paths[-1] == path_type(unc_path)


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows path semantics")
def test_configuration_accepts_distinct_relative_and_absolute_windows_paths(output_config, tmp_path):
    output_config["documents_dir"] = str(tmp_path / "external" / "documents")

    config = SyntheticDataConfig.model_validate(output_config)

    assert config.ground_truth_dir == output_config["ground_truth_dir"]
    assert config.documents_dir == output_config["documents_dir"]


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows path semantics")
def test_configuration_rejects_windows_alias_with_different_case_and_slashes(output_config):
    output_config["ground_truth_dir"] = r"DATA\DOCUMENTS"

    with pytest.raises(ValidationError, match="ground_truth_dir and documents_dir must be separate directories"):
        SyntheticDataConfig.model_validate(output_config)


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows path semantics")
@pytest.mark.parametrize("field", ["ground_truth_dir", "documents_dir"])
@pytest.mark.parametrize("absolute", [False, True], ids=["relative", "absolute"])
@pytest.mark.parametrize(
    "path",
    ["data/missing.", "data/missing ", r"data\missing.\output", "data/missing /output"],
    ids=["final-dot", "final-space", "intermediate-dot", "intermediate-space"],
)
def test_configuration_rejects_windows_output_components_with_trailing_dots_or_spaces(
    output_config, field, absolute, path,
):
    project_root = synthetic_config.PROJECT_ROOT
    assert not (project_root / "data").exists()
    output_config[field] = f"{project_root}{os.sep}{path}" if absolute else path

    with pytest.raises(ValidationError, match=rf"{field} cannot contain Windows path components"):
        SyntheticDataConfig.model_validate(output_config)


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows path semantics")
@pytest.mark.parametrize(
    "path", [r"\\example.invalid.\share\output", r"\\example.invalid\share \output"],
    ids=["server-dot", "share-space"],
)
def test_configuration_rejects_windows_unc_components_before_resolution(output_config, monkeypatch, path):
    output_config["ground_truth_dir"] = path

    def unexpected_resolution(*args, **kwargs):
        pytest.fail("Invalid UNC path reached filesystem resolution")

    with monkeypatch.context() as patch:
        patch.setattr(type(synthetic_config.PROJECT_ROOT), "resolve", unexpected_resolution)
        with pytest.raises(ValidationError, match="ground_truth_dir cannot contain Windows path components"):
            SyntheticDataConfig.model_validate(output_config)


@pytest.mark.skipif(os.name != "posix", reason="requires native POSIX path semantics")
def test_configuration_accepts_posix_output_components_with_trailing_dots_or_spaces(output_config):
    output_config.update(ground_truth_dir="data/ground_truth.", documents_dir="data/documents ")

    config = SyntheticDataConfig.model_validate(output_config)

    assert config.ground_truth_dir == output_config["ground_truth_dir"]
    assert config.documents_dir == output_config["documents_dir"]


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
