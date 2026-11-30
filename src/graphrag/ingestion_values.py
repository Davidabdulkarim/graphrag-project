"""Internal model and Neo4j value checks shared by both ingesters."""

from collections.abc import Sequence
from datetime import date, datetime
from enum import Enum
import math

from neo4j.time import Date

from graphrag.synthetic_data.graph_mapping import ENTITY_MODELS
from graphrag.synthetic_data.schema import Entity

MAX_NEO4J_INTEGER = (1 << 63) - 1
MIN_NEO4J_INTEGER = -(1 << 63)


def validate_raw_value(value: object, *, field: str) -> None:
    if isinstance(value, datetime):
        raise ValueError(f"{field} must not contain a time component")
    if isinstance(value, int) and not isinstance(value, bool):
        if not MIN_NEO4J_INTEGER <= value <= MAX_NEO4J_INTEGER:
            raise ValueError(f"{field} integer is outside Neo4j's signed 64-bit range")
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{field} must be a finite number")
    elif isinstance(value, dict):
        for key, nested in value.items():
            validate_raw_value(nested, field=f"{field}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, nested in enumerate(value):
            validate_raw_value(nested, field=f"{field}[{index}]")


def serialize_property(value: object, *, field: str) -> str | bool | int | float | Date | None:
    if value is None:
        return None
    if isinstance(value, Enum):
        value = value.value
    if isinstance(value, datetime):
        raise ValueError(f"{field} must not contain a time component")
    if isinstance(value, date):
        return Date.from_native(value)
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if not MIN_NEO4J_INTEGER <= value <= MAX_NEO4J_INTEGER:
            raise ValueError(f"{field} integer is outside Neo4j's signed 64-bit range")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field} must be a finite number")
        return value
    if isinstance(value, str):
        return value
    raise ValueError(f"{field} has unsupported property type {type(value).__name__}")


def validate_entities(entities: Sequence[Entity], *, prefix: str) -> list[Entity]:
    validated: list[Entity] = []
    for position, entity in enumerate(entities, start=1):
        trusted_type = next(
            (name for name, model in ENTITY_MODELS.items() if type(entity) is model), None
        )
        if trusted_type is None or getattr(entity, "entity_type", None) != trusted_type:
            label = trusted_type or "entity"
            raise ValueError(f"{prefix} preflight failed for {label} entity at position {position}")
        try:
            raw = {field: getattr(entity, field) for field in ENTITY_MODELS[trusted_type].model_fields}
            for field, value in raw.items():
                validate_raw_value(value, field=f"{trusted_type}.{field}")
            validated.append(ENTITY_MODELS[trusted_type].model_validate(raw))
        except (AttributeError, ValueError, TypeError) as exc:
            raise ValueError(
                f"{prefix} preflight failed for {trusted_type} entity at position {position}"
            ) from exc
    return validated
