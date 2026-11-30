"""Idempotent, batched ingestion of validated directed Neo4j relationships."""

from collections.abc import Callable, Sequence
from datetime import date
from typing import TypeAlias, TypedDict

from neo4j import ManagedTransaction, Session
from neo4j.time import Date

from graphrag.ingestion_values import (
    MAX_NEO4J_INTEGER, MIN_NEO4J_INTEGER,
    serialize_property, validate_entities, validate_raw_value,
)

from graphrag.synthetic_data.graph_mapping import (
    ENTITY_ID_FIELDS,
    RELATIONSHIP_TYPES,
    validate_graph_references,
)
from graphrag.synthetic_data.schema import (
    Entity,
    Relationship,
    RELATIONSHIP_ENDPOINTS,
    RELATIONSHIP_PROPERTY_MODELS,
)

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


def _serialize_property(value: object, *, field: str) -> Neo4jProperty:
    serialized = serialize_property(value, field=field)
    if serialized is None:
        raise ValueError(f"{field} must not be null")
    return serialized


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


def _validate_relationships(
    relationships: Sequence[Relationship],
) -> tuple[list[str], list[Relationship]]:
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
                validate_raw_value(value, field=field)
            validated = Relationship.model_validate(raw)
            # Recheck the validated value before it can become a Cypher identifier.
            if validated.relationship_type not in RELATIONSHIP_TYPES:
                raise ValueError("unmapped relationship type")
            trusted_types.append(trusted_type)
            validated_relationships.append(validated)
        except (AttributeError, ValueError, TypeError) as exc:
            raise ValueError(
                f"Relationship preflight failed for {trusted_type} relationship "
                f"at position {position}"
            ) from exc
    return trusted_types, validated_relationships


def _group_validated_relationships(
    trusted_types: Sequence[str], relationships: Sequence[Relationship]
) -> dict[str, list[RelationshipRow]]:
    grouped: dict[str, list[RelationshipRow]] = {kind: [] for kind in RELATIONSHIP_ENDPOINTS}
    for position, (trusted_type, relationship) in enumerate(
        zip(trusted_types, relationships, strict=True), start=1
    ):
        try:
            grouped[trusted_type].append(_serialize_relationship(relationship, trusted_type))
        except (ValueError, TypeError) as exc:
            raise ValueError(
                f"Relationship preflight failed for {trusted_type} relationship "
                f"at position {position}"
            ) from exc
    return grouped


def _preflight(
    entities: Sequence[Entity], relationships: Sequence[Relationship]
) -> dict[str, list[RelationshipRow]]:
    validated_entities = validate_entities(entities, prefix="Relationship")
    trusted_types, validated_relationships = _validate_relationships(relationships)
    try:
        validate_graph_references(validated_entities, validated_relationships)
    except (ValueError, TypeError) as exc:
        raise ValueError("Relationship graph reference validation failed") from exc
    return _group_validated_relationships(trusted_types, validated_relationships)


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
) -> tuple[int, int]:
    records = transaction.run(inspect_query, rows=rows).data()
    if len(records) != len(rows):
        raise RelationshipProcessingCountError(relationship_type, batch_number)
    if any(record["source_count"] != 1 or record["target_count"] != 1 for record in records):
        raise MissingRelationshipEndpointError(relationship_type, batch_number)
    if any(record["relationship_count"] > 1 for record in records):
        raise DuplicateRelationshipError(relationship_type, batch_number)

    result = transaction.run(write_query, rows=rows)
    record = result.single()
    summary = result.consume()
    processed = record["processed_count"] if record is not None else 0
    if processed != len(rows):
        raise RelationshipProcessingCountError(relationship_type, batch_number)
    return processed, summary.counters.relationships_created


def _run_prepared_relationships(
    session: Session,
    grouped: dict[str, list[RelationshipRow]],
    *,
    batch_size: int,
    on_batch_success: Callable[[str, int, int, int], None] | None = None,
) -> tuple[int, int]:
    """Execute prepared edge batches; observers see only confirmed commits."""

    processed_total = 0
    created_total = 0
    for relationship_type, rows in grouped.items():
        inspect_query, write_query = _queries(relationship_type)
        for offset in range(0, len(rows), batch_size):
            batch = rows[offset : offset + batch_size]
            batch_number = offset // batch_size + 1
            try:
                processed, created = session.execute_write(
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
            processed_total += processed
            created_total += created
            if on_batch_success is not None:
                on_batch_success(relationship_type, batch_number, processed, created)
    return processed_total, created_total


def ingest_relationships(
    session: Session,
    entities: Sequence[Entity],
    relationships: Sequence[Relationship],
    *,
    batch_size: int = 500,
) -> int:
    """Write validated directed edges in bounded, retry-safe type batches.

    Every input model and graph reference is checked before the first database
    transaction. Previously committed batches remain; a failed connection can
    leave the failed batch outcome unknown, so replay the full input.
    """

    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise ValueError("batch_size must be a positive integer")

    grouped = _preflight(entities, relationships)
    processed, _ = _run_prepared_relationships(session, grouped, batch_size=batch_size)
    return processed
