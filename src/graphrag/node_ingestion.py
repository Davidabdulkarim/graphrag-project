"""Idempotent batched ingestion of validated entity nodes into Neo4j."""

from collections.abc import Sequence
from datetime import date, datetime
from enum import Enum
import math
from typing import TypeAlias, TypedDict

from neo4j import ManagedTransaction, Session
from neo4j.time import Date
from pydantic import ValidationError

from graphrag.synthetic_data.graph_mapping import (
    ENTITY_ID_FIELDS,
    ENTITY_MODELS,
    entity_identity,
    validate_entity_identities,
)
from graphrag.synthetic_data.schema import Entity

MAX_NEO4J_INTEGER = (1 << 63) - 1
MIN_NEO4J_INTEGER = -(1 << 63)
Neo4jProperty: TypeAlias = str | bool | int | float | Date


class NodeRow(TypedDict):
    """Parameterized row passed to one node batch query."""

    id: str
    properties: dict[str, Neo4jProperty]


class NodeBatchIngestionError(RuntimeError):
    """A failed node batch, without exposing node property values."""

    def __init__(self, entity_type: str, batch_number: int) -> None:
        self.entity_type = entity_type
        self.batch_number = batch_number
        super().__init__(
            f"Node ingestion failed for {entity_type} batch {batch_number}"
        )


def _serialize_property(value: object, *, entity_type: str, field: str) -> Neo4jProperty | None:
    """Convert a supported model value to a Neo4j property value."""

    if value is None:
        return None
    if isinstance(value, Enum):
        value = value.value
    if isinstance(value, datetime):
        raise ValueError(f"{entity_type}.{field} must not contain a time component")
    if isinstance(value, date):
        return Date.from_native(value)
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if not MIN_NEO4J_INTEGER <= value <= MAX_NEO4J_INTEGER:
            raise ValueError(
                f"{entity_type}.{field} integer is outside Neo4j's signed 64-bit range"
            )
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{entity_type}.{field} must be a finite number")
        return value
    if isinstance(value, str):
        return value
    raise ValueError(
        f"{entity_type}.{field} has unsupported property type {type(value).__name__}"
    )


def _validate_raw_property(value: object, *, entity_type: str, field: str) -> None:
    """Check raw values that Pydantic could otherwise coerce before writing."""

    if isinstance(value, datetime):
        raise ValueError(f"{entity_type}.{field} must not contain a time component")
    if isinstance(value, int) and not isinstance(value, bool):
        if not MIN_NEO4J_INTEGER <= value <= MAX_NEO4J_INTEGER:
            raise ValueError(
                f"{entity_type}.{field} integer is outside Neo4j's signed 64-bit range"
            )
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{entity_type}.{field} must be a finite number")


def _serialize_entity(entity: Entity) -> NodeRow:
    """Serialize one entity, preserving its mapped identity in the property map."""

    entity_type, entity_id = entity_identity(entity)
    model_type = ENTITY_MODELS[entity_type]
    id_field = ENTITY_ID_FIELDS[entity_type]
    raw_model = {
        field: getattr(entity, field)
        for field in model_type.model_fields
    }
    # Check raw values before Pydantic can coerce them, then revalidate instances
    # altered via model_copy(update=...), which does not validate updates.
    for field, value in raw_model.items():
        _validate_raw_property(value, entity_type=entity_type, field=field)
    validated_entity = model_type.model_validate(raw_model)
    raw_properties = validated_entity.model_dump(mode="python", exclude={"entity_type"})
    properties: dict[str, Neo4jProperty] = {}
    for field, value in raw_properties.items():
        serialized = _serialize_property(value, entity_type=entity_type, field=field)
        if serialized is not None:
            properties[field] = serialized
    if not isinstance(entity_id, str) or properties.get(id_field) != entity_id:
        raise ValueError(f"{entity_type}.{id_field} must be a string entity identifier")
    return {"id": entity_id, "properties": properties}


def _write_batch(
    transaction: ManagedTransaction,
    query: str,
    rows: list[NodeRow],
) -> int:
    """Execute one deterministic batch; safe to rerun by managed transaction."""

    transaction.run(query, rows=rows).consume()
    return len(rows)


def ingest_nodes(
    session: Session,
    entities: Sequence[Entity],
    *,
    batch_size: int = 500,
) -> int:
    """Ingest prevalidated entities in bounded, idempotent type batches.

    Callers must run full dataset/domain validation before calling this function.
    Entity identity and every serialized property are preflighted before writes.
    Each entity-type batch commits independently; a failed batch can be retried
    by replaying the same input.
    """

    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise ValueError("batch_size must be a positive integer")

    trusted_types: list[str] = []
    for position, entity in enumerate(entities, start=1):
        trusted_type = next(
            (label for label, model in ENTITY_MODELS.items() if type(entity) is model),
            None,
        )
        if trusted_type is None or getattr(entity, "entity_type", None) != trusted_type:
            label = trusted_type or "entity"
            raise ValueError(
                f"Node preflight failed for {label} entity at position {position}"
            )
        trusted_types.append(trusted_type)

    try:
        validate_entity_identities(entities)
    except ValueError as exc:
        raise ValueError("Node entity identity validation failed") from exc

    grouped: dict[str, list[NodeRow]] = {label: [] for label in ENTITY_ID_FIELDS}
    for position, (entity_type, entity) in enumerate(zip(trusted_types, entities), start=1):
        try:
            grouped[entity_type].append(_serialize_entity(entity))
        except (ValidationError, ValueError) as exc:
            raise ValueError(
                f"Node preflight failed for {entity_type} entity at position {position}"
            ) from exc

    written = 0
    for entity_type, rows in grouped.items():
        id_field = ENTITY_ID_FIELDS[entity_type]
        query = (
            f"UNWIND $rows AS row "
            f"MERGE (n:{entity_type} {{{id_field}: row.id}}) "
            "SET n = row.properties"
        )
        for offset in range(0, len(rows), batch_size):
            batch = rows[offset : offset + batch_size]
            batch_number = offset // batch_size + 1
            try:
                written += session.execute_write(_write_batch, query, batch)
            except Exception as exc:
                raise NodeBatchIngestionError(entity_type, batch_number) from exc
    return written
