# GraphRAG with Neo4j

This project builds a Neo4j-backed knowledge graph as the foundation for graph-based question answering. The current implementation generates a synthetic enterprise dataset in memory, validates it, and imports it into Neo4j. The graph includes employees, departments, projects, skills, technologies, clients, and offices, with directed relationships between them.

See [Phase 7 integration and verification](docs/phase-7.md) for the local infrastructure work and release boundaries.

## Local chat and identity

`graphrag chat` runs in local development mode for synthetic data only. It has no user login or information access filtering. Existing live provider and billing opt-ins still apply. Enterprise CLI and live enterprise provider communication are disabled.

Python callers now supply a context factory explicitly. Given an existing provider and session factory, construct the local chat with

```python
from graphrag.chatbot import Chat
from graphrag.identity import local_context

chat = Chat(provider, session_factory, context_factory=local_context)
```

Each logical question gets a fresh internal context. [ADR 0005](docs/adr/0005-identity-and-request-context.md) describes the identity provider contract and the remaining enterprise requirements.

## Offline enterprise conversations

`graphrag.conversation.EnterpriseConversation` connects an owner-bound question to authorized retrieval and scoped evidence. Supply trusted identity, authority, a [PublishedGraph](docs/neo4j-retrieval.md#authorized-python-retrieval), clock and text classification dependencies. Each question pins one eligible publication and database generation. Only an in-memory `OfflineScript` can drive it. An optional provider destination simulates disclosure checks without opening a connection.

See [ADR 0007](docs/adr/0007-conversation-ownership-and-provider-governance.md) and the [executable synthetic examples](tests/test_enterprise_conversation.py). Run the offline examples with

```powershell
& .\.venv\Scripts\python.exe -B -m pytest -q tests/test_enterprise_conversation.py
```

## Project status

**Phase 6 is complete for synthetic offline use and isolated Neo4j verification.**
Enterprise activation remains blocked pending [deployment evidence](docs/enterprise-deployment-readiness.md).

**Implemented features** include application configuration, local Neo4j connectivity, seeded generation of the initial synthetic dataset (Dataset 1), graph validation, identity constraints, and batched ingestion. Python graph retrieval covers project staffing, management chains, recorded skill coverage, employee project assignments, employee skills, and employee technology experience. The retrieval API also resolves employees and projects by exact ID or normalized full name and provides partial-name suggestions for explicit user selection.

**Planned work** includes document ingestion with stable source references, OpenAI-based entity and relationship extraction, question answering, source-grounded answers, graph-path visualization, evaluation, and an incremental synthetic dataset.

The ingestion stack uses Python 3.11+, Pydantic, PyYAML, Faker, Neo4j Community 5.26 LTS, the Neo4j Python driver, and Cypher. Docker Compose provides the local database. The Gemini and OpenAI SDKs are optional extras. Synthetic import requires only the base installation.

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

Local database commands and Compose require an explicit `NEO4J_PASSWORD`. If `.env` is missing, create it from [`.env.example`](.env.example). This PowerShell example preserves any existing `.env`.

```powershell
if (-not (Test-Path -LiteralPath .env)) {
    $template = (Resolve-Path -LiteralPath .env.example).Path
    $destination = Join-Path -Path $PWD.Path -ChildPath .env
    [System.IO.File]::Copy($template, $destination, $false)
}
```

Before starting Compose, fill in a unique local password. Existing volumes keep their credentials. If you previously used the development fallback, rotate that database password and update the local secret. The CLI uses [config.yml](config.yml) for the endpoint, username and database. Both ports bind to IPv4 loopback. Keep the synthetic CLI separate from [governed service accounts](docs/neo4j-ingestion.md#database-access-separation).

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
python -m pip install -e ".[dev,gemini,openai]"
python -m pytest -m "not neo4j_live"
```

The provider extras install both pinned SDKs so the offline suite can exercise their HTTP transports with fake keys and mocked responses.

For code review, use the workspace virtual environment for installation and verification. On Windows with PowerShell, run these commands from the repository root. On macOS or Linux, use `./.venv/bin/python` in place of the Windows path.

```powershell
& .\.venv\Scripts\python.exe -m pip install -e ".[dev,gemini,openai]"
& .\.venv\Scripts\python.exe -c "from importlib.metadata import version; import sys; sys.exit(None if version('google-genai') == '3.7.0' and version('openai') == '2.30.0' else 'Provider SDK versions do not match the pins')"
if ($LASTEXITCODE -ne 0) { throw "Install the pinned provider extras before running adapter tests." }
& .\.venv\Scripts\python.exe -m pip check
& .\.venv\Scripts\python.exe -m pytest -q -rs tests/test_llm_adapters.py
& .\.venv\Scripts\python.exe -m pytest -q -m "not neo4j_live"
```

Provider verification requires a passing version check and zero skips in the adapter test module.

Use `graphrag.llm.open_provider()` to construct either model provider. Adapter constructors are internal.

Live Gemini use requires `live=True` and `confirm_gemini_free_tier=True` when opening the provider. Before confirming, match the effective API key to its project in Google AI Studio and verify that the project has no linked Cloud Billing account. A process environment key takes precedence over a dotenv key. Confirmation records your assertion for this invocation. The application cannot verify the project's billing status, and a billed project can incur charges. OpenAI requires `live=True` and `allow_paid=True`.

If the OpenAI SDK has yet to be imported, clear `OPENAI_LOG=debug` or `OPENAI_LOG=info` before opening the provider. These SDK settings configure logging for the whole application on first import. Configure application logging directly.

`Exchange.step(timeout=...)` takes seconds and caps each HTTP timeout at 15 seconds. Gemini converts the value to whole milliseconds, with a 1 ms minimum. The limit applies separately to connection setup, pool acquisition, and waits for each read or write. The full request can take longer while the connection makes progress.

Use the shared schema subset when declaring provider tools. Tool names have at most 64 characters, start with an ASCII letter or underscore, and may also contain ASCII digits and dashes after the first character. Start each schema with an inline object. Each object, including objects inside arrays, needs a `properties` mapping, a `required` list containing every property name, and `additionalProperties: false`. Arrays use a single item schema. The root object counts as the first of at most ten object or array levels. Scalar fields use string, boolean, integer, or number types and may declare an enum. Schema nodes may include descriptions. A parameterless tool uses empty `properties` and `required`. The exchange checks these declarations before sending a model request.

Each tool schema may contain up to 1,000 enum values in total. A string enum with more than 250 values may contain up to 15,000 characters across its values. Tool declarations must be valid UTF-8 JSON.

With a local Docker daemon and Docker Compose v2, run `python scripts/run_neo4j_integration.py` for constrained live tests and repeat with `--mode unconstrained` for the unconstrained retrieval cases. See the [integration testing guide](docs/neo4j-ingestion.md#testing) for focused runs, profiling, and manual setup.

## Documentation

- [Phase 6 security acceptance](docs/security-phase-6-acceptance.md) records the reviewed revision, independent review, manual results and residual limitations.

- [Performance and resource budgets](docs/performance-and-resource-budgets.md) covers enterprise retry admission, active time and offline benchmarks. See the [WP6.7 acceptance matrix](docs/performance-acceptance.md) for reproduction and remaining deployment checks.
- [Audit and configuration operations](docs/audit-and-configuration.md) explains required recorder injection, revision ownership and journal saturation. See the [WP6.6 offline acceptance matrix](docs/audit-acceptance.md) for verification.
- [Neo4j ingestion guide](docs/neo4j-ingestion.md) covers architecture, configuration, CLI and Python usage, failure recovery, security boundaries, and testing.
- [Neo4j retrieval guide](docs/neo4j-retrieval.md) covers the Python operations, graph evidence, execution limits, and local verification.
- Architecture decisions cover [graph identity](docs/adr/0001-graph-identity.md), [batch transactions and replay](docs/adr/0002-batched-transactions-and-replay.md), and [property replacement](docs/adr/0003-property-snapshot-semantics.md).
- [ADR 0008](docs/adr/0008-database-and-publication-governance.md) defines database responsibilities and [offline governed ingestion](docs/neo4j-ingestion.md#governed-candidates). Local import and retrieval remain separate from publication selection.
- [Database governance operations](docs/database-governance-operations.md) covers import recovery, activation and rollback. The [WP6.5 acceptance matrix](docs/database-governance-acceptance.md) lists offline checks, the regression command and outstanding deployment requirements.
