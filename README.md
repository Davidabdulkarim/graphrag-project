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
