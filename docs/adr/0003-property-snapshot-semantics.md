# ADR 0003: Property snapshot semantics

**Status:** Accepted

## Context

An import can match existing graph records. The writers must define what happens when a supplied property changes, when an old property is missing from the model, and when a record is absent from an import.

## Alternatives

- **Merge properties into matching records.** This would retain stored properties that the incoming model omits.
- **Synchronize the whole graph snapshot.** This could remove absent records and would require a way to identify records owned by that dataset.
- **Replace properties on matching records and retain absent records.** The incoming property map defines the stored properties of each matching record.

## Decision

Merge nodes and directed relationships by identity, then replace each matching record’s property map using Cypher `SET n = row.properties` or `SET r = row.properties`. The node map includes the mapped identity and omits optional properties with `None`. The relationship map includes `revision`.

## Consequences

- Ingestion removes stale properties, including extra properties added by another writer to matching records. The importer assumes ownership of those property maps.
- Updating a node preserves its attached relationships. Records absent from the current input remain in the database.
- Replaying corrected input can update existing properties without changing record identities. Importing a smaller or different dataset can leave records from earlier imports.

Repository evidence includes the [node writer](../../src/graphrag/node_ingestion.py), [relationship writer](../../src/graphrag/relationship_ingestion.py), and commits `98684ee` and `4bcb4d1`.
