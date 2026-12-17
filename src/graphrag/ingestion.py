"""Preflight and orchestrate complete synthetic dataset ingestion."""

from dataclasses import dataclass
from datetime import date
import logging

from neo4j import Session

from graphrag.node_ingestion import (
    NodeBatchIngestionError,
    NodeRow,
    _group_validated_entities,
    _run_prepared_nodes,
)
from graphrag.ingestion_values import validate_entities
from graphrag.relationship_ingestion import (
    RelationshipBatchIngestionError,
    RelationshipRow,
    _group_validated_relationships,
    _run_prepared_relationships,
    _validate_relationships,
)
from graphrag.synthetic_data.generator import SyntheticDataset
from graphrag.synthetic_data.validation import validate_synthetic_dataset

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class IngestionSummary:
    """Confirmed processed and newly created record counts from committed batches."""

    nodes_processed: int = 0
    nodes_created: int = 0
    relationships_processed: int = 0
    relationships_created: int = 0


class DatasetIngestionError(RuntimeError):
    """Sanitized orchestration error with confirmed progress and batch context."""

    def __init__(
        self,
        *,
        stage: str,
        failure_category: str,
        confirmed: IngestionSummary,
        record_type: str | None = None,
        batch_number: int | None = None,
        commit_outcome: str = "not_started",
    ) -> None:
        self.stage = stage
        self.failure_category = failure_category
        self.confirmed = confirmed
        self.record_type = record_type
        self.batch_number = batch_number
        self.commit_outcome = commit_outcome
        context = f" for {record_type} batch {batch_number}" if record_type else ""
        super().__init__(
            f"Dataset ingestion {stage} failed ({failure_category}){context}; "
            f"confirmed nodes {confirmed.nodes_processed} processed/"
            f"{confirmed.nodes_created} created, relationships "
            f"{confirmed.relationships_processed} processed/"
            f"{confirmed.relationships_created} created; "
            f"transaction outcome {commit_outcome}"
        )


def _log_failure(error: DatasetIngestionError) -> None:
    confirmed = error.confirmed
    logger.error(
        "Dataset ingestion failed",
        extra={
            "stage": error.stage,
            "failure_category": error.failure_category,
            "record_type": error.record_type,
            "batch_number": error.batch_number,
            "commit_outcome": error.commit_outcome,
            "confirmed_nodes_processed": confirmed.nodes_processed,
            "confirmed_nodes_created": confirmed.nodes_created,
            "confirmed_relationships_processed": confirmed.relationships_processed,
            "confirmed_relationships_created": confirmed.relationships_created,
        },
    )


def _valid_batch_size(batch_size: int) -> bool:
    return not isinstance(batch_size, bool) and isinstance(batch_size, int) and batch_size > 0


def ingest_dataset(
    session: Session,
    dataset: SyntheticDataset,
    reference_date: date,
    *,
    expected_counts: dict[str, int] | None = None,
    batch_size: int = 500,
) -> IngestionSummary:
    """Validate and ingest all nodes followed by relationships.

    Preflight is completed before the first database write. Each type batch is
    an independent managed write transaction; confirmed counts exclude a batch
    whose ``execute_write`` call did not return successfully.
    """

    nodes, edges = _prepare_dataset(dataset, reference_date, expected_counts, batch_size)
    return _execute_prepared(session, nodes, edges, batch_size)


def _prepare_dataset(
    dataset: SyntheticDataset, reference_date: date, expected_counts: dict[str, int] | None,
    batch_size: int,
) -> tuple[dict[str, list[NodeRow]], dict[str, list[RelationshipRow]]]:
    """Produce private driver rows in a single validation and serialization pass."""
    try:
        if not _valid_batch_size(batch_size):
            raise ValueError("batch_size must be a positive integer")

        # Revalidate raw model instances before domain validation reads them.
        entities = validate_entities(dataset.entities, prefix="Dataset")
        relationship_types, relationships = _validate_relationships(dataset.relationships)
        safe_dataset = SyntheticDataset(entities=entities, relationships=relationships)
        validate_synthetic_dataset(safe_dataset, reference_date, expected_counts)

        # Serialization is done once, for the complete dataset, before writes.
        node_rows: dict[str, list[NodeRow]] = _group_validated_entities(entities)
        relationship_rows: dict[str, list[RelationshipRow]] = _group_validated_relationships(
            relationship_types, relationships
        )
        return node_rows, relationship_rows
    except Exception as exc:
        error = DatasetIngestionError(
            stage="preflight",
            failure_category="validation",
            confirmed=IngestionSummary(),
        )
        _log_failure(error)
        raise error from exc


def _execute_prepared(
    session: Session, node_rows: dict[str, list[NodeRow]],
    relationship_rows: dict[str, list[RelationshipRow]], batch_size: int,
) -> IngestionSummary:
    confirmed = IngestionSummary()
    logger.info(
        "Dataset ingestion started",
        extra={"entity_count": sum(map(len, node_rows.values())),
               "relationship_count": sum(map(len, relationship_rows.values()))},
    )
    logger.info("Node ingestion started")

    def record_batch(stage: str, record_type: str, batch_number: int, processed: int, created: int) -> None:
        nonlocal confirmed
        if stage == "nodes":
            confirmed = IngestionSummary(
                nodes_processed=confirmed.nodes_processed + processed,
                nodes_created=confirmed.nodes_created + created,
                relationships_processed=confirmed.relationships_processed,
                relationships_created=confirmed.relationships_created,
            )
        else:
            confirmed = IngestionSummary(
                nodes_processed=confirmed.nodes_processed,
                nodes_created=confirmed.nodes_created,
                relationships_processed=confirmed.relationships_processed + processed,
                relationships_created=confirmed.relationships_created + created,
            )
        logger.info(
            "Ingestion batch committed",
            extra={
                "stage": stage,
                "record_type": record_type,
                "batch_number": batch_number,
                "processed_count": processed,
                "created_count": created,
                "confirmed_nodes_processed": confirmed.nodes_processed,
                "confirmed_nodes_created": confirmed.nodes_created,
                "confirmed_relationships_processed": confirmed.relationships_processed,
                "confirmed_relationships_created": confirmed.relationships_created,
            },
        )

    try:
        _run_prepared_nodes(
            session,
            node_rows,
            batch_size=batch_size,
            on_batch_success=lambda kind, number, processed, created: record_batch(
                "nodes", kind, number, processed, created
            ),
        )
    except NodeBatchIngestionError as exc:
        error = DatasetIngestionError(
            stage="nodes",
            failure_category=exc.failure_kind,
            confirmed=confirmed,
            record_type=exc.entity_type,
            batch_number=exc.batch_number,
            commit_outcome="unknown",
        )
        _log_failure(error)
        raise error from exc

    logger.info(
        "Node ingestion completed",
        extra={"stage": "nodes", "confirmed_nodes_processed": confirmed.nodes_processed,
               "confirmed_nodes_created": confirmed.nodes_created},
    )
    logger.info("Relationship ingestion started")
    try:
        _run_prepared_relationships(
            session,
            relationship_rows,
            batch_size=batch_size,
            on_batch_success=lambda kind, number, processed, created: record_batch(
                "relationships", kind, number, processed, created
            ),
        )
    except RelationshipBatchIngestionError as exc:
        error = DatasetIngestionError(
            stage="relationships",
            failure_category=exc.failure_kind,
            confirmed=confirmed,
            record_type=exc.relationship_type,
            batch_number=exc.batch_number,
            commit_outcome="unknown",
        )
        _log_failure(error)
        raise error from exc

    logger.info(
        "Relationship ingestion completed",
        extra={"stage": "relationships",
               "confirmed_relationships_processed": confirmed.relationships_processed,
               "confirmed_relationships_created": confirmed.relationships_created},
    )
    logger.info(
        "Dataset ingestion completed",
        extra={
            "nodes_processed": confirmed.nodes_processed,
            "nodes_created": confirmed.nodes_created,
            "relationships_processed": confirmed.relationships_processed,
            "relationships_created": confirmed.relationships_created,
        },
    )
    return confirmed
