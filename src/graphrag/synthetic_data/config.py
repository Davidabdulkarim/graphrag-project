"""Validated settings for reproducible synthetic dataset generation."""

from datetime import date
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from graphrag.config import _read_yaml_document

PROJECT_ROOT = Path(__file__).resolve().parents[3]


class EntityCounts(BaseModel):
    """Requested number of each business entity in the combined dataset."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, strict=True)

    employees: int = Field(gt=0)
    departments: int = Field(gt=0)
    projects: int = Field(gt=0)
    skills: int = Field(gt=0)
    technologies: int = Field(gt=0)
    clients: int = Field(gt=0)
    offices: int = Field(gt=0)


class SyntheticDataConfig(BaseModel):
    """Generation controls; counts refer to the combined Dataset 1 + 2."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    schema_version: str = Field(min_length=1)
    seed: int = Field(strict=True)
    reference_date: date
    initial_entity_fraction: float = Field(default=0.8, gt=0, lt=1)
    counts: EntityCounts


def load_synthetic_data_config(path: str | Path | None = None) -> SyntheticDataConfig:
    """Load and validate synthetic_data.yml (or an explicitly supplied file)."""

    config_path = Path(path) if path is not None else PROJECT_ROOT / "synthetic_data.yml"
    with config_path.open("r", encoding="utf-8") as stream:
        data = _read_yaml_document(stream, synthetic=True)
    if not isinstance(data, dict):
        raise ValueError("synthetic_data.yml must contain a YAML mapping")
    return SyntheticDataConfig.model_validate(data)
