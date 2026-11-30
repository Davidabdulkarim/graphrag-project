# ADR 0001: Graph identity

**Status:** Accepted

## Context

The importer needs a stable way to find existing entities and relationships on replay. The synthetic schema assigns different identity properties to different entity models.

## Alternatives

- **Neo4j-generated identifiers.** These identify stored records, but are unavailable when the dataset is generated before database writes.
- **One shared ID property.** This would give every node label the same property name and would require standardizing how the current models map to Neo4j.
- **Explicit per-label identity mapping.** Each node label has a declared model identity property. The source node, relationship type, and target node together identify a directed edge.

## Decision

Use the explicit mapping in the [graph schema](../../src/graphrag/synthetic_data/graph_mapping.py). Create and verify a uniqueness constraint for each of the seven node label and identity property pairs. Use the directed relationship type and endpoint identities for relationship matching. Relationship properties and `revision` can change without changing the edge’s identity.

## Consequences

- Constraints enforce uniqueness per label and identity property. Input validation additionally rejects duplicate raw IDs across entity types within a dataset.
- The relationship writer checks stored endpoints and existing duplicates in the batch transaction. No database constraint enforces uniqueness for this edge pattern, so concurrent ingestion is unsupported.
- Generated IDs can overlap across seeds. A change to seed alone does not put a dataset in a separate identity space.

Repository evidence includes [constraint initialization](../../src/graphrag/constraints.py), [graph mapping tests](../../tests/test_synthetic_data_graph_mapping.py), and commits `2b0e572`, `4b3f603`, and `4bcb4d1`.
