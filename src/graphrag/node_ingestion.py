"""Idempotent batched ingestion of validated entity nodes into Neo4j."""

from collections.abc import Callable, Sequence
from typing import TypeAlias, TypedDict

from neo4j import ManagedTransaction, Session
from neo4j.time import Date

from graphrag.ingestion_values import (
    MAX_NEO4J_INTEGER, MIN_NEO4J_INTEGER,
    serialize_property, validate_entities,
)

from graphrag.synthetic_data.graph_mapping import (
    ENTITY_ID_FIELDS,
    entity_identity,
    validate_entity_identities,
)
from graphrag.synthetic_data.schema import Entity

Neo4jProperty: TypeAlias = str | bool | int | float | Date


class NodeRow(TypedDict):
    """Parameterized row passed to one node batch query."""

    id: str
    properties: dict[str, Neo4jProperty]


class NodeBatchIngestionError(RuntimeError):
    """A failed node batch, without exposing node property values."""

    def __init__(self, entity_type: str, batch_number: int, *, failure_kind: str = "database") -> None:
        self.entity_type = entity_type
        self.batch_number = batch_number
        self.failure_kind = failure_kind
        super().__init__(
            f"Node ingestion failed for {entity_type} batch {batch_number}"
        )


class NodeProcessingCountError(RuntimeError):
    """Internal error for an unexpected number of processed nodes."""


def _serialize_property(value: object, *, entity_type: str, field: str) -> Neo4jProperty | None:
    return serialize_property(value, field=f"{entity_type}.{field}")


def _validate_entities(entities: Sequence[Entity]) -> list[Entity]:
    validated = validate_entities(entities, prefix="Node")
    try:
        validate_entity_identities(validated)
    except (ValueError, TypeError) as exc:
        raise ValueError("Node entity identity validation failed") from exc
    return validated


def _serialize_validated_entity(entity: Entity) -> NodeRow:
    """Serialize one already-validated entity and preserve its mapped identity."""

    entity_type, entity_id = entity_identity(entity)
    id_field = ENTITY_ID_FIELDS[entity_type]
    raw_properties = entity.model_dump(mode="python", exclude={"entity_type"})
    properties: dict[str, Neo4jProperty] = {}
    for field, value in raw_properties.items():
        serialized = _serialize_property(value, entity_type=entity_type, field=field)
        if serialized is not None:
            properties[field] = serialized
    if not isinstance(entity_id, str) or properties.get(id_field) != entity_id:
        raise ValueError(f"{entity_type}.{id_field} must be a string entity identifier")
    return {"id": entity_id, "properties": properties}


def _group_validated_entities(entities: Sequence[Entity]) -> dict[str, list[NodeRow]]:
    """Serialize validated entities into deterministic label groups."""

    grouped: dict[str, list[NodeRow]] = {label: [] for label in ENTITY_ID_FIELDS}
    for position, entity in enumerate(entities, start=1):
        entity_type = entity.entity_type
        try:
            grouped[entity_type].append(_serialize_validated_entity(entity))
        except (ValueError, TypeError) as exc:
            raise ValueError(
                f"Node preflight failed for {entity_type} entity at position {position}"
            ) from exc
    return grouped


def _write_batch(
    transaction: ManagedTransaction,
    query: str,
    rows: list[NodeRow],
) -> tuple[int, int]:
    """Execute one deterministic batch; safe to rerun by managed transaction."""

    result = transaction.run(query, rows=rows)
    record = result.single()
    summary = result.consume()
    processed = record["processed_count"] if record is not None else 0
    if processed != len(rows):
        raise NodeProcessingCountError("Node batch processing count mismatch")
    return processed, summary.counters.nodes_created


def _run_prepared_nodes(
    session: Session,
    grouped: dict[str, list[NodeRow]],
    *,
    batch_size: int,
    on_batch_success: Callable[[str, int, int, int], None] | None = None,
) -> tuple[int, int]:
    """Execute prepared node batches and report only confirmed transaction results."""

    processed_total = 0
    created_total = 0
    for entity_type, rows in grouped.items():
        id_field = ENTITY_ID_FIELDS[entity_type]
        query = (
            f"UNWIND $rows AS row "
            f"MERGE (n:{entity_type} {{{id_field}: row.id}}) "
            "SET n = row.properties "
            "RETURN count(n) AS processed_count"
        )
        for offset in range(0, len(rows), batch_size):
            batch = rows[offset : offset + batch_size]
            batch_number = offset // batch_size + 1
            try:
                processed, created = session.execute_write(_write_batch, query, batch)
            except NodeProcessingCountError as exc:
                raise NodeBatchIngestionError(
                    entity_type, batch_number, failure_kind="processing count"
                ) from exc
            except Exception as exc:
                raise NodeBatchIngestionError(entity_type, batch_number) from exc
            processed_total += processed
            created_total += created
            if on_batch_success is not None:
                on_batch_success(entity_type, batch_number, processed, created)
    return processed_total, created_total


def ingest_nodes(
    session: Session,
    entities: Sequence[Entity],
    *,
    batch_size: int = 500,
) -> int:
    """Ingest prevalidated entities in bounded, idempotent type batches.

    Callers must run full dataset/domain validation before calling this function.
    Entity identity and every serialized property are preflighted before writes.
    Each entity-type batch commits independently. Replay the same input after a
    failure; a connection failure can leave the failed batch outcome unknown.
    """

    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise ValueError("batch_size must be a positive integer")

    validated = _validate_entities(entities)
    grouped = _group_validated_entities(validated)
    processed, _ = _run_prepared_nodes(session, grouped, batch_size=batch_size)
    return processed
