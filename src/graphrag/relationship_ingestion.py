"""Idempotent, batched ingestion of validated directed Neo4j relationships."""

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
    RELATIONSHIP_TYPES,
    validate_graph_references,
)
from graphrag.synthetic_data.schema import (
    Entity,
    Relationship,
    RELATIONSHIP_ENDPOINTS,
    RELATIONSHIP_PROPERTY_MODELS,
)

MAX_NEO4J_INTEGER = (1 << 63) - 1
MIN_NEO4J_INTEGER = -(1 << 63)
Neo4jProperty: TypeAlias = str | bool | int | float | Date


class RelationshipRow(TypedDict):
    source_id: str
    target_id: str
    properties: dict[str, Neo4jProperty]


class RelationshipBatchIngestionError(RuntimeError):
    """A failed relationship batch, without endpoint or property values."""

    def __init__(
        self, relationship_type: str, batch_number: int, *, failure_kind: str = "database"
    ) -> None:
        self.relationship_type = relationship_type
        self.batch_number = batch_number
        self.failure_kind = failure_kind
        super().__init__(
            f"Relationship ingestion {failure_kind} failure for {relationship_type} "
            f"batch {batch_number}"
        )


class MissingRelationshipEndpointError(RuntimeError):
    """Raised when a database endpoint is absent or ambiguous."""

    def __init__(self, relationship_type: str, batch_number: int) -> None:
        self.relationship_type = relationship_type
        self.batch_number = batch_number
        super().__init__(
            f"Relationship endpoint validation failed for {relationship_type} "
            f"batch {batch_number}"
        )


class DuplicateRelationshipError(RuntimeError):
    """Raised when an input relationship matches multiple stored edges."""

    def __init__(self, relationship_type: str, batch_number: int) -> None:
        self.relationship_type = relationship_type
        self.batch_number = batch_number
        super().__init__(
            f"Duplicate database relationships found for {relationship_type} "
            f"batch {batch_number}"
        )


class RelationshipProcessingCountError(RuntimeError):
    """Raised when Cypher processes a different row count than submitted."""

    def __init__(self, relationship_type: str, batch_number: int) -> None:
        self.relationship_type = relationship_type
        self.batch_number = batch_number
        super().__init__(
            f"Relationship processing count mismatch for {relationship_type} "
            f"batch {batch_number}"
        )


def _validate_raw_value(value: object, *, field: str) -> None:
    """Reject values that model validation could otherwise coerce or truncate."""

    if isinstance(value, datetime):
        raise ValueError(f"{field} must not contain a time component")
    if isinstance(value, int) and not isinstance(value, bool):
        if not MIN_NEO4J_INTEGER <= value <= MAX_NEO4J_INTEGER:
            raise ValueError(f"{field} integer is outside Neo4j's signed 64-bit range")
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{field} must be a finite number")
    elif isinstance(value, dict):
        for key, nested in value.items():
            _validate_raw_value(nested, field=f"{field}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, nested in enumerate(value):
            _validate_raw_value(nested, field=f"{field}[{index}]")


def _serialize_property(value: object, *, field: str) -> Neo4jProperty:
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


def _validate_entities(entities: Sequence[Entity]) -> list[Entity]:
    validated: list[Entity] = []
    for position, entity in enumerate(entities, start=1):
        trusted_type = next(
            (name for name, model in ENTITY_MODELS.items() if type(entity) is model),
            None,
        )
        if trusted_type is None or getattr(entity, "entity_type", None) != trusted_type:
            raise ValueError(f"Relationship preflight failed for entity at position {position}")
        model = ENTITY_MODELS[trusted_type]
        try:
            raw = {field: getattr(entity, field) for field in model.model_fields}
            for field, value in raw.items():
                _validate_raw_value(value, field=field)
            validated.append(model.model_validate(raw))
        except (ValidationError, ValueError, TypeError) as exc:
            raise ValueError(
                f"Relationship preflight failed for {trusted_type} entity at position {position}"
            ) from exc
    return validated


def _serialize_relationship(relationship: Relationship, trusted_type: str) -> RelationshipRow:
    """Serialize a relationship already validated once during preflight."""

    property_model = RELATIONSHIP_PROPERTY_MODELS.get(trusted_type)
    date_fields = {
        name for name, field in (property_model.model_fields.items() if property_model else ())
        if field.annotation is date
    }
    properties: dict[str, Neo4jProperty] = {}
    for field, value in relationship.properties.items():
        if field in date_fields and isinstance(value, str):
            value = date.fromisoformat(value)
        properties[field] = _serialize_property(value, field=f"{trusted_type}.{field}")
    properties["revision"] = _serialize_property(
        relationship.revision, field=f"{trusted_type}.revision"
    )
    return {
        "source_id": relationship.source_id,
        "target_id": relationship.target_id,
        "properties": properties,
    }


def _preflight(
    entities: Sequence[Entity], relationships: Sequence[Relationship]
) -> dict[str, list[RelationshipRow]]:
    validated_entities = _validate_entities(entities)
    trusted_types: list[str] = []
    validated_relationships: list[Relationship] = []
    for position, relationship in enumerate(relationships, start=1):
        if type(relationship) is not Relationship:
            raise ValueError(
                f"Relationship preflight failed for relationship at position {position}"
            )
        raw_type = getattr(relationship, "relationship_type", None)
        trusted_type = raw_type if isinstance(raw_type, str) and raw_type in RELATIONSHIP_TYPES else None
        if trusted_type is None:
            raise ValueError(
                f"Relationship preflight failed for relationship at position {position}"
            )
        try:
            raw = {field: getattr(relationship, field) for field in Relationship.model_fields}
            if isinstance(raw["revision"], bool) or not isinstance(raw["revision"], int):
                raise ValueError("revision must be an integer")
            for field, value in raw.items():
                _validate_raw_value(value, field=field)
            validated = Relationship.model_validate(raw)
            # Recheck the validated value before it can become a Cypher identifier.
            if validated.relationship_type not in RELATIONSHIP_TYPES:
                raise ValueError("unmapped relationship type")
            trusted_types.append(trusted_type)
            validated_relationships.append(validated)
        except (ValidationError, ValueError, TypeError) as exc:
            raise ValueError(
                f"Relationship preflight failed for {trusted_type} relationship "
                f"at position {position}"
            ) from exc

    try:
        validate_graph_references(validated_entities, validated_relationships)
    except (ValueError, TypeError) as exc:
        raise ValueError("Relationship graph reference validation failed") from exc

    grouped: dict[str, list[RelationshipRow]] = {kind: [] for kind in RELATIONSHIP_ENDPOINTS}
    for position, (trusted_type, relationship) in enumerate(
        zip(trusted_types, validated_relationships), start=1
    ):
        try:
            grouped[trusted_type].append(_serialize_relationship(relationship, trusted_type))
        except (ValidationError, ValueError, TypeError) as exc:
            raise ValueError(
                f"Relationship preflight failed for {trusted_type} relationship "
                f"at position {position}"
            ) from exc
    return grouped


def _queries(relationship_type: str) -> tuple[str, str]:
    """Build statements only from schema-controlled labels, types, and ID fields."""

    source_type, target_type = RELATIONSHIP_ENDPOINTS[relationship_type]
    source_id = ENTITY_ID_FIELDS[source_type]
    target_id = ENTITY_ID_FIELDS[target_type]
    # Entity type keys are the trusted labels in the graph schema mapping.
    source_label = source_type
    target_label = target_type
    inspect = (
        "UNWIND $rows AS row "
        "CALL { WITH row "
        f"OPTIONAL MATCH (s:{source_label} {{{source_id}: row.source_id}}) "
        "RETURN count(s) AS source_count } "
        "CALL { WITH row "
        f"OPTIONAL MATCH (t:{target_label} {{{target_id}: row.target_id}}) "
        "RETURN count(t) AS target_count } "
        "CALL { WITH row "
        f"OPTIONAL MATCH (s:{source_label} {{{source_id}: row.source_id}})"
        f"-[r:{relationship_type}]->"
        f"(t:{target_label} {{{target_id}: row.target_id}}) "
        "RETURN count(r) AS relationship_count } "
        "RETURN source_count, target_count, relationship_count"
    )
    write = (
        "UNWIND $rows AS row "
        f"MATCH (s:{source_label} {{{source_id}: row.source_id}}) "
        f"MATCH (t:{target_label} {{{target_id}: row.target_id}}) "
        f"MERGE (s)-[r:{relationship_type}]->(t) "
        "SET r = row.properties "
        "RETURN count(r) AS processed_count"
    )
    return inspect, write


def _write_batch(
    transaction: ManagedTransaction,
    inspect_query: str,
    write_query: str,
    rows: list[RelationshipRow],
    relationship_type: str,
    batch_number: int,
) -> int:
    records = transaction.run(inspect_query, rows=rows).data()
    if len(records) != len(rows):
        raise RelationshipProcessingCountError(relationship_type, batch_number)
    if any(record["source_count"] != 1 or record["target_count"] != 1 for record in records):
        raise MissingRelationshipEndpointError(relationship_type, batch_number)
    if any(record["relationship_count"] > 1 for record in records):
        raise DuplicateRelationshipError(relationship_type, batch_number)

    result = transaction.run(write_query, rows=rows).single()
    processed = result["processed_count"] if result is not None else 0
    if processed != len(rows):
        raise RelationshipProcessingCountError(relationship_type, batch_number)
    return processed


def ingest_relationships(
    session: Session,
    entities: Sequence[Entity],
    relationships: Sequence[Relationship],
    *,
    batch_size: int = 500,
) -> int:
    """Write validated directed edges in bounded, retry-safe type batches.

    Every input model and graph reference is checked before the first database
    transaction. A failed batch rolls back; previously committed batches remain
    and can be safely replayed under the supported sequential-ingestion model.
    """

    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise ValueError("batch_size must be a positive integer")

    grouped = _preflight(entities, relationships)
    written = 0
    for relationship_type, rows in grouped.items():
        inspect_query, write_query = _queries(relationship_type)
        for offset in range(0, len(rows), batch_size):
            batch = rows[offset : offset + batch_size]
            batch_number = offset // batch_size + 1
            try:
                written += session.execute_write(
                    _write_batch,
                    inspect_query,
                    write_query,
                    batch,
                    relationship_type,
                    batch_number,
                )
            except MissingRelationshipEndpointError as exc:
                raise RelationshipBatchIngestionError(
                    relationship_type, batch_number, failure_kind="endpoint validation"
                ) from exc
            except DuplicateRelationshipError as exc:
                raise RelationshipBatchIngestionError(
                    relationship_type, batch_number, failure_kind="duplicate relationship"
                ) from exc
            except RelationshipProcessingCountError as exc:
                raise RelationshipBatchIngestionError(
                    relationship_type, batch_number, failure_kind="processing count"
                ) from exc
            except Exception as exc:
                raise RelationshipBatchIngestionError(relationship_type, batch_number) from exc
    return written
