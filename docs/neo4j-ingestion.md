# Neo4j ingestion

The ingestion pipeline imports an in-memory snapshot of the initial synthetic enterprise dataset into Neo4j. The CLI handles configuration, generation, database setup, and reporting. The Python APIs accept prepared models and a Neo4j session.

## Architecture

```mermaid
flowchart LR
    AppConfig["Application YAML and environment"] --> Settings["Application settings"]
    SyntheticConfig["Synthetic data YAML"] --> Loader["Synthetic configuration loader"]
    Settings --> CLI["GraphRAG CLI"]
    CLI --> Loader
    Loader --> Generator["Dataset 1 generator and catalogs"]
    Generator --> Models["In-memory entity and relationship models"]
    CLI --> Constraints["Identity constraint initializer"]
    CLI --> Ingestion["Dataset ingestion orchestrator"]
    Models --> Ingestion
    Schema["Model schema and graph identity mapping"] --> Generator
    Schema --> Validation["Model, domain, and graph validation"]
    Generator --> Validation
    Schema --> Constraints
    Ingestion --> Validation
    Ingestion --> Nodes["Node batch writer"]
    Ingestion --> Edges["Directed relationship batch writer"]
    Schema --> Nodes
    Schema --> Edges
    CLI --> Driver["Neo4j driver and session"]
    Constraints --> Driver
    Nodes --> Driver
    Edges --> Driver
    Driver --> DB[("Neo4j")]
```

The [CLI](../src/graphrag/cli.py) opens a session for the configured database. The [graph mapping](../src/graphrag/synthetic_data/graph_mapping.py) defines the identity property for each of the seven node labels. The [schema](../src/graphrag/synthetic_data/schema.py) defines relationship types, directions, endpoint labels, and property models. The [constraint initializer](../src/graphrag/constraints.py) creates missing uniqueness constraints and verifies their names, types, labels, and properties. Each uniqueness constraint has a backing index.

The [dataset orchestrator](../src/graphrag/ingestion.py) validates and serializes the entire dataset before it starts writing data. The [node writer](../src/graphrag/node_ingestion.py) merges nodes by label and mapped identity. The [relationship writer](../src/graphrag/relationship_ingestion.py) checks that both endpoints resolve to exactly one stored node and that at most one matching directed relationship exists. It then merges the relationship and verifies the number of processed rows before the transaction can commit.

## Configuration and usage

Follow the [README quickstart](../README.md#quickstart) to install the package and start Neo4j. Use `docker compose stop neo4j` to stop the service while keeping its data. The Compose file publishes the Browser and Bolt ports without specifying a host bind address and stores data in a named volume.

| Source | Role |
| --- | --- |
| [`config.yml`](../config.yml) | Application URI, username, database, and OpenAI model. The default URI is `bolt://localhost:7687` and the default database is `neo4j`. |
| [`.env.example`](../.env.example) | Template for `.env`. The application reads secret settings from the environment or `.env`, with environment values taking precedence. Use a local password in place of the development default. Keep credentials out of the URI. |
| [`docker-compose.yml`](../docker-compose.yml) | Local Neo4j service. Compose interpolates `NEO4J_USERNAME` and `NEO4J_PASSWORD` independently of the application YAML. Keep the application and container credentials aligned. The persistent volume carries existing database state across restarts. |
| [`synthetic_data.yml`](../synthetic_data.yml) | Seed, reference date, initial fraction, and combined entity count targets. The generator derives per-type counts for Dataset 1. The CLI generates that dataset in memory. The configured document and ground-truth paths do not receive files during import. |

The application settings and default synthetic YAML are loaded relative to the source checkout in the documented editable install. An explicit relative `--synthetic-config` path is resolved from the current working directory. To try a custom configuration, copy `synthetic_data.yml` to `custom-synthetic.yml` and review its settings before running the import.

Relative `ground_truth_dir` and `documents_dir` values are relative to the project root, even when the YAML file is elsewhere. Fully absolute paths are also supported, including drive-qualified and UNC paths on Windows. Windows drive-relative paths such as `C:data\documents` and rooted paths such as `\data\documents` and `/data/documents` are rejected. The resolved directories must be distinct and neither may contain the other. The directories can be missing at validation time.

On Windows, output path components ending in a dot or space are rejected, including intermediate directories and UNC server and share names. The navigation components `.` and `..` are allowed. Extended-length and device namespace paths with the prefixes `\\?\`, `\\.\`, `\??\`, or `\\??\` are rejected before filesystem resolution, including alternate slash spellings. These checks also apply before the output directories exist.

The overlap check compares resolved paths at validation time. On Windows, drive mappings, UNC server or share aliases, and unresolved short names can refer to the same storage under different resolved spellings. Later changes to symlinks or junctions can also change the result. Windows path comparison treats case-only differences as equal. DOS-reserved names and alternate data stream syntax have no dedicated validation.

```text
graphrag import-synthetic --synthetic-config ./custom-synthetic.yml --batch-size 250
python -m graphrag.cli import-synthetic --help
```

Batch size is a positive integer and defaults to 500. It limits rows per type batch, while the prepared dataset stays in memory. The database user needs permission to create and inspect constraints and write data. The default `check-db` success message is `Connected to Neo4j successfully (bolt://localhost:7687).` Successful standalone constraint initialization prints `Neo4j identity constraints initialized and verified.`

### Python APIs

This code fragment assumes that `session` is an open Neo4j session. The caller opens and closes it.

```python
from graphrag.constraints import initialize_constraints
from graphrag.ingestion import ingest_dataset
from graphrag.synthetic_data.config import load_synthetic_data_config
from graphrag.synthetic_data.generator import generate_initial_dataset, initial_counts

config = load_synthetic_data_config()
dataset = generate_initial_dataset(config)
initialize_constraints(session)
summary = ingest_dataset(
    session,
    dataset,
    config.reference_date,
    expected_counts=initial_counts(config),
    batch_size=500,
)
print(summary.nodes_processed, summary.nodes_created)
print(summary.relationships_processed, summary.relationships_created)
```

`expected_counts` is optional for `ingest_dataset()`. The standalone APIs `ingest_nodes(session, entities, batch_size=500)` and `ingest_relationships(session, entities, relationships, batch_size=500)` return a processed record count. Use [`validate_synthetic_dataset()`](../src/graphrag/synthetic_data/validation.py) before standalone writes to check the full dataset. The node API preflights identities and properties. The relationship API also validates input relationship models and their graph references against the supplied entity snapshot before writing.

## Import data flow

```mermaid
flowchart TD
    Args{"Valid CLI arguments?"}
    Args -->|Yes| Synthetic["Load synthetic configuration"]
    Args -->|No| Usage["Usage diagnostic on stderr, exit 2"]
    Synthetic --> Generate["Generate Dataset 1 and validate domain rules"]
    Generate --> App["Load application settings and open Neo4j session"]
    App --> Constraints["Create and verify identity constraints"]
    Constraints --> Preflight["Revalidate models and domain rules, then serialize all rows"]
    Preflight --> Nodes["Managed transaction per node batch: MERGE by label and replace properties"]
    Nodes -->|All node batch counts confirmed| Edges["Managed transaction per relationship batch: check endpoints and duplicates, MERGE by type and replace properties"]
    Edges -->|All relationship batch counts confirmed| Close{"Session and driver close successfully?"}
    Close -->|Yes| Summary["Confirmed processed and created counts on stdout, exit 0"]
    Close -->|No| Cleanup["Cleanup diagnostic and confirmed counts on stderr, exit 1"]
    Synthetic -->|Error| Early["Diagnostic on stderr, exit 1"]
    Generate -->|Error| Early
    App -->|Error| Early
    Constraints -->|Error| NoBatches["No dataset batches ran; constraints may remain"]
    Preflight -->|Error| NoBatches
    NoBatches --> Early
    Nodes -->|Batch error| Failed["Earlier commits remain; report confirmed progress and unknown commit outcome on stderr, exit 1"]
    Edges -->|Batch error| Failed
    Failed --> Replay["Resolve the failure and replay the same full input"]
    Replay --> Args
```

Each type batch uses one managed `execute_write()` transaction and checks the processed row count. The driver can retry the transaction callback. The orchestrator adds counts and logs batch progress after `execute_write()` returns successfully. On success, `processed` includes both newly created and matched records. `created` comes from Neo4j’s counters for the confirmed transactions.

### Failure, replay, and property ownership

- Atomicity applies to a single batch. Earlier successful batches can remain committed after a later error. A constraint setup failure can leave constraints already created. A local preflight error starts zero dataset batches after constraint setup.
- Mapped node IDs and both relationship endpoint IDs must be valid Unicode and occupy at most **7,680 bytes in UTF-8**, inclusive. Preflight rejects invalid IDs before any data batch. The CLI checks generated IDs before opening a database session. The cap leaves room for key overhead under the approximately 8 KB limit of the range indexes that back the identity constraints. Ingestion preserves IDs exactly, including Unicode spelling. IDs above the cap in older input or stored data cannot be replayed or used as relationship endpoints through ingestion. Existing stored IDs are left as-is. To import an affected graph under new IDs, coordinate changes to the stored identities and all input references first. [Neo4j range-index key limit](https://neo4j.com/docs/operations-manual/current/performance/index-configuration/#index-configuration-range-indexes)
- When a managed write fails, the orchestrator conservatively reports the batch outcome as `unknown`. A connection failure during commit acknowledgement can leave a committed batch unconfirmed. The failed batch is excluded from confirmed counts. A managed retry can also report fewer creations if it matches records created by an earlier attempt.
- Fix the cause and replay the same full input sequentially. The importer has no checkpoint. A duplicate stored relationship fails the affected batch and requires resolution before replay. Concurrent ingestion is unsupported because the database has no constraint on this relationship identity. The writer requires existing endpoints.
- Each matching node or relationship gets a complete replacement of its properties. The node keeps its mapped identity, stale properties are removed, optional node values of `None` are cleared, and relationship `revision` is stored as a property. Ingestion assumes ownership of properties on matching records. Existing relationships remain attached to updated nodes. Records absent from the input stay in the database.
- Generated IDs are ordinal and can overlap across seeds. An import with a different seed can update matching records and leave records that are absent from the new input.

### Generator reproducibility

Commit `1a2c047` changed [`HAS_EXPERIENCE_WITH` generation](../src/graphrag/synthetic_data/generator.py) to iterate an ordered, seeded selection of technologies. The previous set iteration could assign different `years_experience` values to the same directed relationship under different Python hash seeds. An import generated before the fix can therefore have different properties from a fresh import. Replaying the same configuration with the corrected generator replaces those properties on matching relationships. The regression test compares complete generated output across Python hash seeds with the same code, configuration, and dependency environment.

## Security and diagnostic boundaries

- Keep secrets in ignored `.env` files or the process environment. The application rejects the credential fields in `config.yml`. Use a plain endpoint in the URI and pass credentials through their dedicated settings. Compose provides a local setup with a published Bolt port and a development password fallback.
- Cypher row values are parameterized. Dynamic query identifiers come from code-controlled schema mappings. Preflight validates models, graph references, and supported Neo4j property values, including finite floats and signed 64-bit integers. Datetime values with time components are rejected.
- CLI failures use sanitized stderr diagnostics. Exit code `0` indicates success, `2` indicates invalid arguments, and `1` indicates an operational failure. The library’s `graphrag.ingestion` logger records controlled fields such as stage, type, batch number, counts, failure category, and commit outcome. It leaves global logging configuration to the calling application. Chained exception causes and full tracebacks can expose raw details, even when the public message is sanitized.
- CLI database commands filter records from `neo4j`, `neo4j.auth_management`, `neo4j.io`, `neo4j.notifications`, `neo4j.pool`, and `neo4j.session` from driver setup through cleanup. These filters act on those origins for all Neo4j clients in the same process, including other threads, until the final active CLI database command finishes. Configured handlers still receive sanitized ingestion records and unrelated logs.
- The logging audit was verified with Neo4j Python drivers 5.26.0 and 6.4.1. It recognizes their two reviewed debug watcher lookups and the legacy session logging route through `neo4j.pool`. Other releases in the declared range have not been verified individually. Unknown logger origins, direct handler calls, and side effects in preexisting logger filters fall outside the runtime filter boundary. Python warnings are separate. Driver warnings can include the URI, and development diagnostics such as `-X dev` or `PYTHONNEO4JDEBUG` can expose query context in notification warnings. Before relying on the guard after a driver upgrade, run the inventory check below and review the candidate driver’s logging and warning paths, including reflective or generated logging.

## Testing

```text
python -m pip install -e ".[dev]"
python -m pytest
python -m pytest tests/test_cli.py -k logger_inventory
```

| Coverage | What it verifies |
| --- | --- |
| Unit tests | Settings, generated data and graph mapping, constraint definitions, batch queries and counters, orchestration, and CLI diagnostics using local fixtures or test doubles. |
| Neo4j integration | Real constraint enforcement, UTF-8 ID boundaries, typed properties, node and relationship writes, duplicate handling, transaction rollback, and replay. Verified with Neo4j Community 5.26.34 and Python driver 6.4.1. |
| CLI end-to-end | The real import command in a subprocess with a temporary package and configuration, explicit test credentials, and a bounded timeout. It compares output with the stored graph for first import, replay, and recovery from a partial failure. |
| Regression tests | Generator output across Python hash seeds, retry accounting, log filtering and restoration, and subprocess isolation, timeout, and diagnostic sanitization. Harness tests with synthetic settings run without database opt-in. |

Set these environment variables to run live tests against a dedicated test database.

| Variable | Value |
| --- | --- |
| `GRAPHRAG_RUN_NEO4J_INTEGRATION` | `1` to enable live tests |
| `GRAPHRAG_TEST_NEO4J_ISOLATED` | `1` to confirm the target is dedicated to testing |
| `GRAPHRAG_TEST_NEO4J_URI` | Bare endpoint of the isolated instance |
| `GRAPHRAG_TEST_NEO4J_USERNAME` | Test username |
| `GRAPHRAG_TEST_NEO4J_PASSWORD` | Test password |
| `GRAPHRAG_TEST_NEO4J_DATABASE` | Test database |

```text
python -m pytest tests/integration
```

The isolation flag records your confirmation. The tests cannot establish independently that the target is separate from application data. Live tests use only the explicit test connection settings. Run them serially per database. They precheck the graph identities they will use and fail on collisions before writing or cleaning up graph records. Cleanup attempts to delete only those exact test identities and their attached relationships. The CLI end-to-end harness also checks that those identities are gone. Shared identity constraints are retained.

### Run against a disposable Neo4j container

From the repository root in PowerShell, use the Python environment with the test extra installed and a Docker daemon you can access. This example uses a new container with its own storage and requires local port 17687 to be free. Cleanup runs even if pytest fails. A successful container lookup with no exact match means the container is already absent. Lookup and stop failures produce warnings, and environment restoration runs in either case.

```powershell
$container = "graphrag-test-$([guid]::NewGuid().ToString('N'))"
$password = [guid]::NewGuid().ToString('N')
$settings = @{
    NEO4J_AUTH                      = "neo4j/$password"
    GRAPHRAG_RUN_NEO4J_INTEGRATION   = "1"
    GRAPHRAG_TEST_NEO4J_ISOLATED     = "1"
    GRAPHRAG_TEST_NEO4J_URI          = "bolt://127.0.0.1:17687"
    GRAPHRAG_TEST_NEO4J_USERNAME     = "neo4j"
    GRAPHRAG_TEST_NEO4J_PASSWORD     = $password
    GRAPHRAG_TEST_NEO4J_DATABASE     = "neo4j"
}
$previous = @{}
foreach ($key in $settings.Keys) {
    $previous[$key] = [Environment]::GetEnvironmentVariable($key, "Process")
}

try {
    foreach ($key in $settings.Keys) {
        [Environment]::SetEnvironmentVariable($key, $settings[$key], "Process")
    }
    docker run --rm -d --name $container -p 127.0.0.1:17687:7687 -e NEO4J_AUTH neo4j:5-community
    if ($LASTEXITCODE -ne 0) { throw "Could not start the disposable Neo4j container." }

    $ready = $false
    for ($attempt = 0; $attempt -lt 30; $attempt++) {
        python -c "import os; from neo4j import GraphDatabase; driver = GraphDatabase.driver(os.environ['GRAPHRAG_TEST_NEO4J_URI'], auth=(os.environ['GRAPHRAG_TEST_NEO4J_USERNAME'], os.environ['GRAPHRAG_TEST_NEO4J_PASSWORD']), connection_timeout=2); driver.verify_connectivity(); driver.close()" 2>$null
        if ($LASTEXITCODE -eq 0) {
            $ready = $true
            break
        }
        Start-Sleep -Seconds 2
    }
    if (-not $ready) { throw "Neo4j did not become ready." }

    python -m pytest tests/integration
    if ($LASTEXITCODE -ne 0) { throw "Neo4j integration tests failed." }
} finally {
    try {
        $matchingContainers = docker container ls -a --filter "name=$container" --format '{{.Names}}'
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "Could not verify cleanup for $container. Docker container lookup failed."
        } elseif ($matchingContainers -contains $container) {
            docker stop -t 60 $container
            if ($LASTEXITCODE -ne 0) { Write-Warning "Could not stop $container." }
        }
    } catch {
        Write-Warning "Docker cleanup failed for $container. $($_.Exception.Message)"
    } finally {
        foreach ($key in $settings.Keys) {
            [Environment]::SetEnvironmentVariable($key, $previous[$key], "Process")
        }
    }
}
```
