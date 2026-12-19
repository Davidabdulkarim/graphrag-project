"""Exact, typed reconciliation of an isolated graph with prepared ingestion rows."""

from dataclasses import dataclass
from datetime import date
import hashlib
import json

from neo4j import ManagedTransaction
from neo4j.time import Date

from graphrag.ingestion_values import validate_raw_value
from graphrag.node_ingestion import NodeRow
from graphrag.relationship_ingestion import RelationshipRow
from graphrag.synthetic_data.graph_mapping import ENTITY_ID_FIELDS
from graphrag.synthetic_data.schema import RELATIONSHIP_ENDPOINTS


class GraphMismatch(ValueError):
    def __init__(self) -> None:
        super().__init__("Candidate graph does not match the prepared dataset.")


def _typed(value: object) -> tuple[str, str]:
    validate_raw_value(value, field="property")
    if type(value) is bool:
        return "bool", str(value)
    if type(value) is int:
        return "int", str(value)
    if type(value) is float:
        return "float", value.hex()
    if type(value) is str:
        return "str", value
    if type(value) is Date:
        return "date", value.to_native().isoformat()
    if type(value) is date:
        return "date", value.isoformat()
    raise GraphMismatch()


def _properties(values: dict) -> bytes:
    if type(values) is not dict or any(type(key) is not str for key in values):
        raise GraphMismatch()
    typed = {key: _typed(value) for key, value in values.items()}
    return _encode(typed)


def _encode(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


_Record = tuple[tuple[str, ...], bytes]


@dataclass(frozen=True, slots=True, repr=False)
class _Snapshot:
    nodes: tuple[_Record, ...]
    edges: tuple[_Record, ...]

    def digest(self) -> str:
        digest = hashlib.sha256(b"graphrag-graph-v1\x00")
        for group in (self.nodes, self.edges):
            digest.update(len(group).to_bytes(8, "big"))
            for key, properties in group:
                for part in (_encode(key), properties):
                    digest.update(len(part).to_bytes(8, "big"))
                    digest.update(part)
        return digest.hexdigest()


def _snapshot(nodes: dict[str, list[NodeRow]], edges: dict[str, list[RelationshipRow]]) -> _Snapshot:
    node_records = [
        ((label, row["id"]), _properties(row["properties"]))
        for label, rows in nodes.items() for row in rows
    ]
    edge_records = []
    for kind, rows in edges.items():
        source, target = RELATIONSHIP_ENDPOINTS[kind]
        for row in rows:
            key = (source, row["source_id"], kind, target, row["target_id"])
            edge_records.append((key, _properties(row["properties"])))
    return _Snapshot(tuple(sorted(node_records)), tuple(sorted(edge_records)))


_NODES = "MATCH (n) RETURN labels(n) AS labels, properties(n) AS props LIMIT $limit"
_EDGES = (
    "MATCH (s)-[r]->(t) RETURN labels(s) AS source, properties(s) AS start, "
    "type(r) AS kind, labels(t) AS target, properties(t) AS end_props, "
    "properties(r) AS props LIMIT $limit"
)


def _identity(labels: list, props: dict) -> tuple[str, str]:
    if type(labels) is not list or len(labels) != 1 or labels[0] not in ENTITY_ID_FIELDS:
        raise GraphMismatch()
    label = labels[0]
    identifier = props.get(ENTITY_ID_FIELDS[label])
    if type(identifier) is not str:
        raise GraphMismatch()
    return label, identifier


def _reconcile(tx: ManagedTransaction, expected: _Snapshot, *, partial: bool = False) -> None:
    """Retry-safe full scans. During recovery every existing record must be an exact subset."""
    for query, records in ((_NODES, expected.nodes), (_EDGES, expected.edges)):
        remaining = dict(records)
        if len(remaining) != len(records):
            raise GraphMismatch()
        for row in tx.run(query, limit=len(records) + 1):
            if query == _NODES:
                key = _identity(row["labels"], row["props"])
            else:
                key = (*_identity(row["source"], row["start"]), row["kind"],
                       *_identity(row["target"], row["end_props"]))
            if remaining.pop(key, None) != _properties(row["props"]):
                raise GraphMismatch()
        if remaining and not partial:
            raise GraphMismatch()
