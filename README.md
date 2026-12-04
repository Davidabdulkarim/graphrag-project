# GraphRAG with Neo4j

This project builds a Neo4j-backed knowledge graph as the foundation for graph-based question answering. The current implementation generates a synthetic enterprise dataset in memory, validates it, and imports it into Neo4j. The graph includes employees, departments, projects, skills, technologies, clients, and offices, with directed relationships between them.

## Project status

**Implemented features** include application configuration, local Neo4j connectivity, seeded generation of the initial synthetic dataset (Dataset 1), graph validation, identity constraints, and batched ingestion. Python graph retrieval covers project staffing, management chains, recorded skill coverage, employee project assignments, employee skills, and employee technology experience. The retrieval API also resolves employees and projects by exact ID or normalized full name and provides partial-name suggestions for explicit user selection.

**Planned work** includes document ingestion with stable source references, OpenAI-based entity and relationship extraction, question answering, source-grounded answers, graph-path visualization, evaluation, and an incremental synthetic dataset.

The ingestion stack uses Python 3.11+, Pydantic, PyYAML, Faker, Neo4j Community 5.26 LTS, the Neo4j Python driver, and Cypher. Docker Compose provides the local database. The OpenAI SDK is declared as a dependency for planned work. The synthetic import requires no OpenAI API key.

## Quickstart

From the repository root, use Python 3.11+ and Docker with the Compose plugin. Create a virtual environment.

```text
python -m venv .venv
```

Activate it on Windows with PowerShell.

```powershell
.\.venv\Scripts\Activate.ps1
```

Activate it on macOS or Linux with Bash or Zsh.

```bash
source .venv/bin/activate
```

If `.env` is missing, create it from [`.env.example`](.env.example) and set a local `NEO4J_PASSWORD` in the new file. The default connection settings are in [`config.yml`](config.yml). This PowerShell example preserves any existing `.env`.

```powershell
if (-not (Test-Path -LiteralPath .env)) {
    $template = (Resolve-Path -LiteralPath .env.example).Path
    $destination = Join-Path -Path $PWD.Path -ChildPath .env
    [System.IO.File]::Copy($template, $destination, $false)
}
```

```text
python -m pip install -e .
docker compose up -d neo4j
docker compose ps neo4j
graphrag check-db
graphrag import-synthetic
```

Wait for Neo4j to become healthy before running the CLI commands. Neo4j Browser is available at `http://localhost:7474`. Sign in with the configured Neo4j username and password. Use the Python environment where you installed the package. You can also run the CLI with `python -m graphrag.cli`.

With the checked-in synthetic configuration and no matching records, the first successful import creates every record.

```text
Nodes: 106 processed, 106 created
Relationships: 653 processed, 653 created
```

A successful repeat with the same input processes the same records and creates none.

```text
Nodes: 106 processed, 0 created
Relationships: 653 processed, 0 created
```

Import creates and verifies the identity constraints automatically. To run that step on its own, use `graphrag init-constraints`. Run imports one at a time and use a database intended for the dataset. Matching records have their properties replaced.

## Testing

```text
python -m pip install -e ".[dev]"
python -m pytest
```

With a local Docker daemon and Docker Compose v2, run `python scripts/run_neo4j_integration.py` for constrained live tests and repeat with `--mode unconstrained` for the unconstrained retrieval cases. See the [integration testing guide](docs/neo4j-ingestion.md#testing) for focused runs, profiling, and manual setup.

## Documentation

- [Neo4j ingestion guide](docs/neo4j-ingestion.md) covers architecture, configuration, CLI and Python usage, failure recovery, security boundaries, and testing.
- [Neo4j retrieval guide](docs/neo4j-retrieval.md) covers the Python operations, graph evidence, execution limits, and local verification.
- Architecture decisions cover [graph identity](docs/adr/0001-graph-identity.md), [batch transactions and replay](docs/adr/0002-batched-transactions-and-replay.md), and [property replacement](docs/adr/0003-property-snapshot-semantics.md).
