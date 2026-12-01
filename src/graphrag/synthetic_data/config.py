"""Validated settings for reproducible synthetic dataset generation."""

from datetime import date
import os
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _resolve_output_path(value: str, field: str) -> Path:
    windows_path = value.replace("/", "\\") if os.name == "nt" else None
    if windows_path is not None and windows_path.startswith(("\\\\?\\", "\\\\.\\", "\\??\\", "\\\\??\\")):
        raise ValueError(f"{field} cannot use a Windows extended-length or device path")

    path = Path(value)
    if path.anchor and not path.is_absolute():
        raise ValueError(f"{field} must be project-root-relative or fully absolute")
    if windows_path is not None:
        # Inspect the original spelling, including names within a UNC anchor.
        components = windows_path.split("\\")
        if any(part not in (".", "..") and part.endswith((".", " ")) for part in components):
            raise ValueError(f"{field} cannot contain Windows path components ending in a dot or space")
    try:
        return (PROJECT_ROOT / path).resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"{field} could not be resolved as an output directory") from exc


class EntityCounts(BaseModel):
    """Requested number of each business entity in the combined dataset."""

    model_config = ConfigDict(extra="forbid")

    employees: int = Field(gt=0)
    departments: int = Field(gt=0)
    projects: int = Field(gt=0)
    skills: int = Field(gt=0)
    technologies: int = Field(gt=0)
    clients: int = Field(gt=0)
    offices: int = Field(gt=0)


class SyntheticDataConfig(BaseModel):
    """Generation controls; counts refer to the combined Dataset 1 + 2."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field(min_length=1)
    seed: int
    reference_date: date
    initial_entity_fraction: float = Field(default=0.8, gt=0, lt=1)
    counts: EntityCounts
    ground_truth_dir: str = Field(min_length=1)
    documents_dir: str = Field(min_length=1)

    @model_validator(mode="after")
    def outputs_are_separate(self) -> "SyntheticDataConfig":
        truth = _resolve_output_path(self.ground_truth_dir, "ground_truth_dir")
        documents = _resolve_output_path(self.documents_dir, "documents_dir")
        if truth == documents or truth in documents.parents or documents in truth.parents:
            raise ValueError("ground_truth_dir and documents_dir must be separate directories")
        return self


def load_synthetic_data_config(path: str | Path | None = None) -> SyntheticDataConfig:
    """Load and validate synthetic_data.yml (or an explicitly supplied file)."""

    config_path = Path(path) if path is not None else PROJECT_ROOT / "synthetic_data.yml"
    with config_path.open("r", encoding="utf-8") as stream:
        data = yaml.safe_load(stream)
    if not isinstance(data, dict):
        raise ValueError("synthetic_data.yml must contain a YAML mapping")
    return SyntheticDataConfig.model_validate(data)
