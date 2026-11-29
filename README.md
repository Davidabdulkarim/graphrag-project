# GraphRAG with Neo4j

A graph-first GraphRAG project for building a knowledge graph from documents and answering questions through Cypher, graph traversal, and multi-hop relationships. Neo4j is the system's central knowledge store. OpenAI is used for structured extraction and for generating answers from retrieved evidence.

The project is developed incrementally, with a focus on traceable sources, reproducibility, and clear architectural decisions.

## Technology

- Python 3.11 or later
- Neo4j Community 5, running locally through Docker Compose
- OpenAI API for entity extraction, relationship extraction, and answer generation
- Cypher for graph construction and retrieval

## Getting started

1. Application settings are stored in `config.yml`. Copy `.env.example` to `.env`, set a local Neo4j password, and add an OpenAI API key when using API features. Secrets are read only from `.env` or environment variables.
2. Start the database: `docker compose up -d neo4j`
3. Install the project: `python -m pip install -e .`
4. Verify the database connection: `graphrag check-db`
5. Create and verify entity identity constraints: `graphrag init-constraints`

The seven uniqueness constraints use the identifier mapping in the synthetic
graph schema. Neo4j creates a backing index for each uniqueness constraint, so
separate indexes for those identifier properties are not needed.

Neo4j Browser is available locally at `http://localhost:7474`. Use the username from `config.yml` and the password from `.env`.

## Node ingestion API

Validated entity models can be written with `ingest_nodes(session, entities, batch_size=500)` from `graphrag.node_ingestion`; the function returns the number of entities ingested. Call `validate_synthetic_dataset()` on the complete dataset before passing its entities; node ingestion also checks graph identities and global raw-ID uniqueness before writing. It preflights all identifiers and property values before opening the first transaction.

The batch size must be a positive integer and limits the number of rows in each parameterized `UNWIND` query. Each entity-type batch uses one managed write transaction. Its callback has no external side effects and is safe for the driver's managed transaction retry behavior; the returned count advances only after a batch transaction succeeds. A batch failure rolls back that batch, while earlier batches may already be committed; retry by submitting the same full entity sequence. The complete dataset is not one atomic transaction, and there is no resume checkpoint.

Node properties use authoritative snapshot semantics. Each write replaces the node's model properties, preserves its mapped identity field, clears optional `None` properties, and removes stale properties. Existing relationships are preserved. This assumes entity models own all properties on ingested nodes.

An opt-in Neo4j integration test is available at `tests/integration/test_node_ingestion_neo4j.py`. It requires `GRAPHRAG_RUN_NEO4J_INTEGRATION=1`, `GRAPHRAG_TEST_NEO4J_ISOLATED=1`, and the `GRAPHRAG_TEST_NEO4J_URI`, `GRAPHRAG_TEST_NEO4J_USERNAME`, `GRAPHRAG_TEST_NEO4J_PASSWORD`, and `GRAPHRAG_TEST_NEO4J_DATABASE` variables. Configure these only for an isolated test Neo4j environment; the test never falls back to application settings. It initializes and verifies the seven identity constraints, uses unique IDs, verifies they are absent before writing, checks node counts and a preserved test relationship, and attempts exact-ID cleanup for every test node even if a cleanup query fails.

## Relationship ingestion API

Validated directed relationships can be written with
`ingest_relationships(session, entities, relationships, batch_size=500)` from
`graphrag.relationship_ingestion`. Supply the entity snapshot together with its
relationships so graph mapping validation can reject duplicate relationships,
invalid endpoint types, and endpoints missing from the supplied dataset before
any database write. Each relationship model is revalidated once during
preflight, then serialized using the authoritative relationship property-model
mapping in the schema. Entity models and all Neo4j property values are also
preflighted before the first transaction. Unsupported datetimes, non-finite
floats, unsupported property values, and integers outside Neo4j's signed
64-bit range are rejected.

Relationship rows are grouped by their mapped type and bounded by `batch_size`.
Within each managed write transaction, ingestion verifies that each source and
target matches exactly one database node and checks that no input edge already
matches multiple stored relationships. It then uses directed `MERGE` and
authoritative `SET r = row.properties` semantics, including the relationship
revision. The Cypher result's processed count is checked before the transaction
can commit. Missing or ambiguous endpoints, preexisting duplicate edges, count
mismatches, or database errors fail the batch without exposing endpoint IDs or
property values. Neo4j rolls back the failed transaction; earlier batches may
already be committed, so retry by submitting the same full input.

Public ingestion errors use sanitized messages and preserve their underlying
exception as the chained cause for debugging. The underlying exception and a
full traceback may contain sensitive database details or input values; handle
tracebacks accordingly.

Sequential repeated ingestion does not create additional copies of an edge.
This does not remove preexisting duplicate edges. Concurrent ingestion remains
unsupported because there is no database constraint enforcing relationship
uniqueness. Relationships absent from the input are retained, and missing nodes
are never created automatically.

The opt-in relationship integration checks are in
`tests/integration/test_relationship_ingestion_neo4j.py` and use the same
`GRAPHRAG_RUN_NEO4J_INTEGRATION=1`, `GRAPHRAG_TEST_NEO4J_ISOLATED=1`, and
test-only Neo4j variables described above. They must only be run against an
isolated test database. The tests cover all mapped relationship types,
repeated ingestion, typed properties, duplicate preservation, batch replay,
and rollback after a real transactional write.

## Project status

The project is under active development. The current foundation includes configuration, a local Neo4j environment, and a connectivity command. Document ingestion, extraction, graph construction, graph-based retrieval, and evaluation are planned for subsequent iterations.

## Planned milestones

1. Project foundation and local Neo4j connectivity.
2. Document ingestion with stable identifiers and source metadata.
3. Structured entity and relationship extraction with OpenAI.
4. Idempotent knowledge graph construction in Neo4j with Cypher.
5. Graph path retrieval and multi-hop question answering.
6. Source-grounded answers and visualization of retrieved graph paths.
7. Evaluation of retrieval, source support, and answer quality.

## Graph ingestion design constraints

The planned ingestion pipeline will not automatically delete database records
that are absent from a later dataset. Concurrent ingestion is unsupported unless
relationship uniqueness can be guaranteed; use a single ingestion process until
the database strategy can enforce that guarantee.
