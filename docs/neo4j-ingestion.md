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

Follow the [README quickstart](../README.md#quickstart) to install the package and start Neo4j. Use `docker compose stop neo4j` to stop the service while keeping its data. The Compose file binds Browser and Bolt to `127.0.0.1` and stores data in a named volume.

| Source | Role |
| --- | --- |
| [`config.yml`](../config.yml) | Application URI, username, database, and OpenAI model. The default URI is `bolt://localhost:7687` and the default database is `neo4j`. |
| [`.env.example`](../.env.example) | Template for local `.env`. The process environment takes precedence. Set a nonblank `NEO4J_PASSWORD` explicitly. Keep credentials out of the URI. |
| [`docker-compose.yml`](../docker-compose.yml) | Local Neo4j service. Compose interpolates `NEO4J_USERNAME` and `NEO4J_PASSWORD` independently of the application YAML. Keep the application and container credentials aligned. The persistent volume carries existing database state across restarts. |
| [`synthetic_data.yml`](../synthetic_data.yml) | Seed, reference date, initial fraction, and combined entity count targets. The generator derives per-type counts for Dataset 1. The CLI generates that dataset in memory. |

The application settings and default synthetic YAML are loaded relative to the source checkout in the documented editable install. An explicit relative `--synthetic-config` path is resolved from the current working directory. To try a custom configuration, copy `synthetic_data.yml` to `custom-synthetic.yml` and review its settings before running the import.

**Configuration compatibility break.** Existing custom synthetic YAML files must omit `ground_truth_dir` and `documents_dir`. The loader rejects either key. Python callers must omit both arguments when constructing `SyntheticDataConfig`, and full model dumps no longer include them.

```text
graphrag import-synthetic --synthetic-config ./custom-synthetic.yml --batch-size 250
python -m graphrag.cli import-synthetic --help
```

Batch size is a positive integer and defaults to 500. It limits rows per type batch, while the prepared dataset stays in memory. The database user needs permission to create and inspect constraints and write data. The default `check-db` success message is `Connected to Neo4j successfully (bolt://localhost:7687).` Successful standalone constraint initialization prints `Neo4j identity constraints initialized and verified.`

## Database access separation

The CLI remains local and synthetic. Its database loader resolves the YAML endpoint, user and database plus the local password. It returns no provider keys. Existing Python callers of `load_settings()` retain their combined local settings API and must also supply the password. Local `import-synthetic` still initializes constraints. Never point the local CLI at a governed target.

The [database module](../src/graphrag/database.py) exposes separate Python entry points for trusted services. Inject only the selected account's four process variables by appending `URI`, `DATABASE`, `USERNAME` and `PASSWORD` to the indicated prefix. No YAML, dotenv or local fallback applies. Use a bare `neo4j+s://` or `bolt+s://` endpoint with a trusted certificate. Embedded credentials, query strings and paths are rejected.

| Entry point | Environment prefix | Required database capabilities |
| --- | --- | --- |
| `initialize_governed_constraints()` | `GRAPHRAG_NEO4J_SCHEMA_` | Create and inspect identity constraints on the provisioned candidate |
| `ingestion_session()` | `GRAPHRAG_NEO4J_INGESTION_` | Inspect constraints, match endpoints, merge records and replace properties on the candidate only |
| `retrieval_session()` | `GRAPHRAG_NEO4J_RETRIEVAL_` | Inspect constraints and read the selected published target only |

Use the two session factories as context managers. The writer runs read-only constraint verification before handing out a session. A missing or mismatched constraint stops setup. The reader requests read routing. These low-level APIs do not select a publication or implement user authorization. Enterprise reads require the [publication binding](adr/0008-database-and-publication-governance.md) and a trusted generation-aware adapter.

Provision distinct accounts and enforce grants at the database. Keep admin and writer credentials out of reader processes. Restrict both setup and writer connections to the same isolated candidate. Verify that readers cannot write or modify schema and writers cannot administer schema or touch published targets. Configuration separation and read routing cannot establish those guarantees. The local Community stack does not test the privilege matrix.

Invalid service configuration raises a fixed `ValueError` before driver creation. Setup and schema errors raise `DatabaseAccessError`. A `DatabaseCleanupError` after normal completion does not imply rollback. Preserve confirmed counts and reconcile before retry. Caller exceptions retain their original diagnostics even if cleanup also fails. Sanitize those at the application boundary.

## Governed candidates

Pass the [versioned audit recorder](audit-and-configuration.md#establish-a-governed-integration) as
`audit=` when constructing the controller. A build requires capacity for both the attempt and its verification.

Follow the [operating procedures](database-governance-operations.md) for recovery decisions. See the [acceptance matrix](database-governance-acceptance.md) for offline evidence and deployment prerequisites.

Use the [offline controller](../src/graphrag/governed_ingestion.py) with a dedicated trusted target mapping. The [stateful test resource](../tests/test_governed_ingestion.py) demonstrates the adapter contract. There is no live target provider in this package. The local CLI and standalone writers cannot establish publication eligibility.

Construct one `OfflineController` per publication stream with a fixed namespace, graph schema version, synthetic seed, approved identity lineage and trusted UTC clock. Supply explicit `BuildSpec` values from that source. The lineage is a trusted assertion of stable subject mappings. The controller cannot derive it or authenticate a seed from generated models. A changed mapping requires a separate namespace and a trusted source decision.

The provider must pin the same generation across schema inspection, writer access, sealing and complete read-only verification. For a database adapter, require exclusive resource ownership, complete visibility even during the initial emptiness check, and read-after-write visibility across sessions. A filtered account can hide unexpected records. A raw session factory with credentials alone cannot satisfy this contract.

Given a trusted controller, input and specification, the following operations are separate.

```python
prior = controller.selection()
candidate = controller.build_candidate(dataset, spec, expected_counts=initial_counts(config))
publication = controller.activate(
    candidate.publication.publication_id, expected_revision=prior.revision,
)
```

The controller validates and serializes the dataset once. Its immutable comparison snapshot and the private batch parameters come from the same prepared rows. The [v1 format](../src/graphrag/reconciliation.py) starts with ASCII `graphrag-graph-v1` and a zero byte. Node and edge groups each start with an unsigned 64-bit big-endian count. Each record contains its identity array and property object, each prefixed by the same width byte length. Records sort by graph identity. Compact UTF-8 JSON preserves Unicode spelling, sorts property names and tags scalar values by type. Dates use ISO calendar text and finite floats use hexadecimal text. The digest excludes operational metadata and batch size.

The verifier scans every node and directed edge using a limit of the expected count plus one. It compares exact labels, mapped identities, property types and values, including relationship revision. Duplicate or unexpected records fail immediately. A successful build returns VERIFIED with evidence and the confirmed attempt summary. It never implicitly activates the candidate.

| Condition | Action |
| --- | --- |
| Build failure | Inspect `BuildError.stage`, `confirmed`, `ingestion` and `retryable`. Only reserved attempts have a publication ID. Use `attempts(id)` for per-attempt diagnostics. Never sum creation counts across attempts. |
| Recoverable schema or batch failure | Resolve the cause and call `replay_candidate(id, dataset, spec, expected_counts=...)`. The original binding, source window and content must match. A previous schema failure alone still requires an empty graph. A partial import must be an exact subset before full sequential replay. |
| Uncertain writer exclusion, unexpected data or failed verification | Quarantine the target. Build on a new isolated generation. No automatic deletion or timed takeover is provided. |
| Lost activation acknowledgement | Call `reconcile_activation(id, expected_revision=prior.revision)`. CONFIRMED means the intended selection succeeded. UNCHANGED permits an explicit retry with fresh checks. CONFLICT requires reviewing the new selection. Never automatically overwrite it. |
| Withdrawal or rollback | Use `withdraw(expected_revision=...)` to retire the selection. Use `rebuild_retired(id, new_target_id, dataset, expected_counts=...)` to verify the original input on a fresh target. Activation remains separate. |

`selection()` reports control state even after expiry. Use [PublishedGraph](neo4j-retrieval.md#authorized-python-retrieval) with the controller for offline enterprise reads. Supply a separate `Target.reader(generation)` context manager that yields a `ReaderResource` for the actual opened generation. Keep the read-only retrieval role separate from the complete reconciliation view. Metadata and attempt records exist in memory only.

## Python APIs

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

- Keep local secrets in ignored `.env` files or the process environment. The application rejects credential fields in `config.yml`. Compose requires an explicit password. The health check passes credentials through the container environment and suppresses command output. Docker administrators can still inspect container secrets. Changing `.env` does not rotate a password in an existing volume.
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

From the repository root, use Python 3.11 or newer and a local Docker Engine 25 or later or Docker Desktop context configured for Linux containers. Use a Docker Compose plugin that supports `build --builder` and `healthcheck.start_interval`. The runner builds with the validated engine's built-in BuildKit builder and limits the context with the integration Dockerfile's ignore file. Each invocation builds a test image and starts a fresh `neo4j:5.26.34-community` container in a separate Compose project. The first run may need to download base images and Python packages. Run both modes for complete live coverage.

```text
python scripts/run_neo4j_integration.py
python scripts/run_neo4j_integration.py --mode unconstrained
```

The first command runs all constrained live integration tests. The second runs the tests that require a constraint-free instance in the retrieval integration module. Ingestion tests initialize constraints, so the unconstrained run selects retrieval only. Add `-k EXPRESSION` to focus a run. Use `--retrieval` for constrained retrieval only or `--profile` to print the existing retrieval profiles.

```text
python scripts/run_neo4j_integration.py -k replay
python scripts/run_neo4j_integration.py --retrieval -k entity_resolution
python scripts/run_neo4j_integration.py --profile -k entity_resolution
python scripts/run_neo4j_integration.py --mode unconstrained --profile -k entity_resolution
```

Every integration test needs exactly one of `neo4j_live` or `neo4j_offline`. Add `neo4j_unconstrained` to live tests in `tests/integration/test_graph_retriever_neo4j.py` that require no constraints. The runner checks these markers before filtering, then deselects offline helpers and opposite-mode tests. A successful run verifies that at least one live test was selected, every selected test and its teardown passed without skips, and the disposable project was removed. Runs without a nonblank keyword also require live coverage from every expected module for the target. Register new live modules in `FULL_LIVE_MODULES` in the runner.

The runner refuses remote contexts and requires `DOCKER_HOST` to be unset. Pytest and Neo4j communicate over a private Compose network with no published ports. The runner uses generated credentials and a project-scoped data volume. The development database, its volume, and application environment files are separate. Administrators with Docker access can inspect the disposable container environment during the run.

The runner first pulls the pinned Neo4j image if it is missing, with a five-minute deadline. The daemon keeps this shared image for later runs. The test image build and test-container startup each have their own five-minute deadline. Starting Neo4j from the local image and waiting for its authenticated health check share a separate 90-second deadline. Neo4j is probed every two seconds during startup and every five minutes once healthy, which reduces interference with profiling. Pytest has 20 minutes. The test container uses Docker's `local` logging driver. The runner prints test output, including profiling, after the test container exits. Docker metadata calls have a 10-second timeout, and resource removal commands have 45 seconds. The runner defers Ctrl+C and, on POSIX, SIGTERM sent to the runner during cleanup. Cleanup stops the test container before taking down Neo4j and checks for the project's test-image tag.

After an interrupted image build, database startup, or test-container startup, the runner makes a second cleanup sweep after two seconds. Docker may still finish an interrupted request after both sweeps. The runner prints the Docker context, project name, and test image tag for manual recovery.

1. Replace `CONTEXT`, `PROJECT`, and `IMAGE_TAG` with the exact values printed by the runner. List the project's resources, including stopped containers.

   ```text
   docker --context "CONTEXT" container ls --all --filter "label=com.docker.compose.project=PROJECT"
   docker --context "CONTEXT" network ls --filter "label=com.docker.compose.project=PROJECT"
   docker --context "CONTEXT" volume ls --filter "label=com.docker.compose.project=PROJECT"
   docker --context "CONTEXT" image ls --filter "reference=IMAGE_TAG"
   ```

2. Remove the test container named `PROJECT-tests` first, then any remaining containers listed for the project. Remove the listed networks and volumes after the containers are gone. Replace each placeholder below with a matching ID or name from step 1 and run each command only for resources found there. Remove the test image by its exact printed tag.

   ```text
   docker --context "CONTEXT" container rm --force --volumes "CONTAINER_ID"
   docker --context "CONTEXT" network rm "NETWORK_ID"
   docker --context "CONTEXT" volume rm "VOLUME_NAME"
   docker --context "CONTEXT" image rm "IMAGE_TAG"
   ```

3. Repeat the inventory after the interrupted Docker request has had time to finish, even if the first inventory was empty. Remove any late resources in the same order and verify that all four lists are empty.

Exit code `0` means verification and cleanup succeeded. The runner preserves nonzero pytest exit codes, including `4` for pytest usage errors such as a failed integration marker audit and `5` when no tests match. For failures without a nonzero pytest status, general runner and verification errors return `1`, timeouts return `124`, and Ctrl+C returns `130`. On POSIX, SIGTERM sent to the runner during the project lifecycle triggers cleanup and returns `143` when cancellation determines the exit status. CI supervisors should allow the runner time to finish cleanup before force-stopping it. The manual test-only settings above remain available for dedicated external test databases.
