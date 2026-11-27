"""Validation entry point for complete synthetic graph datasets."""

from datetime import date

from graphrag.synthetic_data.generator import (
    SyntheticDataset,
    validate_organizational_dataset,
    validate_project_dataset,
)

def validate_synthetic_dataset(
    dataset: SyntheticDataset,
    reference_date: date,
    expected_counts: dict[str, int] | None = None,
) -> None:
    """Validate graph identities, references, and existing domain invariants."""

    validate_organizational_dataset(dataset, expected_counts)
    validate_project_dataset(dataset, reference_date)
