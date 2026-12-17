"""Run the real synthetic import CLI against an explicitly isolated Neo4j."""

from collections import Counter
from contextlib import contextmanager, nullcontext
from datetime import date
from enum import Enum
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import traceback
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

from neo4j import GraphDatabase
from neo4j.exceptions import ClientError, DriverError, Neo4jError
from neo4j.time import Date
import pytest
import yaml

from graphrag.database import _database_logging
from graphrag.ingestion import _prepare_dataset
from graphrag.reconciliation import GraphMismatch, _reconcile, _snapshot
from graphrag.synthetic_data.config import load_synthetic_data_config
from graphrag.synthetic_data.generator import generate_initial_dataset
from graphrag.synthetic_data.graph_mapping import ENTITY_ID_FIELDS
from graphrag.synthetic_data.schema import RELATIONSHIP_ENDPOINTS, RELATIONSHIP_PROPERTY_MODELS


TEST_FIELDS = ("uri", "username", "password", "database")
PROJECT_ROOT = Path(__file__).resolve().parents[2]
CLI_TIMEOUT = 120
CLI_LAUNCHER = """
import importlib.util
import os
from pathlib import Path
import runpy
import sys

try:
    source = Path.cwd() / "src"
    package = source / "graphrag"
    sys.path.insert(0, str(source))
    if any(name == "graphrag" or name.startswith("graphrag.") for name in sys.modules):
        raise RuntimeError
    spec = importlib.util.find_spec("graphrag")
    if (Path(spec.origin).resolve() != package / "__init__.py"
            or [Path(path).resolve() for path in spec.submodule_search_locations] != [package]):
        raise RuntimeError
    for name in ("config", "cli", "database"):
        spec = importlib.util.find_spec(f"graphrag.{name}")
        if Path(spec.origin).resolve() != package / f"{name}.py":
            raise RuntimeError

    from graphrag.config import get_settings

    settings = get_settings()
    for field in ("uri", "username", "password", "database"):
        actual = getattr(settings, f"neo4j_{field}")
        if field == "password":
            actual = actual.get_secret_value()
        if actual != os.environ[f"GRAPHRAG_TEST_NEO4J_{field.upper()}"]:
            raise RuntimeError
except Exception:
    raise SystemExit("Isolated CLI setup verification failed.") from None

try:
    runpy.run_module("graphrag.cli", run_name="__main__", alter_sys=True)
except Exception:
    raise SystemExit("Unexpected CLI execution failure.") from None
"""


def _test_setting(field):
    return os.environ[f"GRAPHRAG_TEST_NEO4J_{field.upper()}"]


def _test_uri():
    uri = _test_setting("uri")
    try:
        parts = urlsplit(uri)
    except ValueError:
        del uri
        raise pytest.fail.Exception("Invalid isolated Neo4j URI.", pytrace=False) from None
    if parts.username is not None or parts.path not in ("", "/") or parts.query or parts.fragment:
        del uri, parts
        pytest.fail("Use a bare Neo4j endpoint for the isolated test URI.", pytrace=False)
    return uri


@pytest.fixture
def require_isolated_neo4j():
    if (
        os.getenv("GRAPHRAG_RUN_NEO4J_INTEGRATION") != "1"
        or os.getenv("GRAPHRAG_TEST_NEO4J_ISOLATED") != "1"
        or any(not os.getenv(f"GRAPHRAG_TEST_NEO4J_{field.upper()}") for field in TEST_FIELDS)
    ):
        pytest.skip("requires explicit opt-in and isolated test-only Neo4j settings")


@pytest.fixture
def synthetic_connection_settings(monkeypatch):
    settings = {
        "URI": "bolt://unused.invalid:7687",
        "USERNAME": "synthetic-user",
        "PASSWORD": "synthetic-password",
        "DATABASE": "synthetic-db",
    }
    for field, value in settings.items():
        monkeypatch.setenv(f"GRAPHRAG_TEST_NEO4J_{field}", value)


@pytest.fixture
def cli_workspace(tmp_path, require_isolated_neo4j):
    uri = _test_uri()
    shutil.copytree(
        PROJECT_ROOT / "src" / "graphrag", tmp_path / "src" / "graphrag",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copyfile(PROJECT_ROOT / "synthetic_data.yml", tmp_path / "synthetic_data.yml")
    (tmp_path / "config.yml").write_text(
        yaml.safe_dump({
            "neo4j_uri": uri,
            "neo4j_username": _test_setting("username"),
            "neo4j_database": _test_setting("database"),
        }),
        encoding="utf-8",
    )
    return tmp_path


def _run_cli(workspace, *args, stdout="", stderr="", exit_code=0):
    env = {
        key: value for key, value in os.environ.items()
        if key.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL"}
    }
    env.update({f"GRAPHRAG_TEST_NEO4J_{field.upper()}": _test_setting(field) for field in TEST_FIELDS})
    env["NEO4J_PASSWORD"] = _test_setting("password")
    try:
        with subprocess.Popen(
            [sys.executable, "-I", "-B", "-X", "utf8", "-c", CLI_LAUNCHER, "import-synthetic", *args],
            cwd=workspace, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
        ) as child:
            try:
                output, diagnostic = child.communicate(timeout=CLI_TIMEOUT)
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()
        matches = output == stdout and diagnostic == stderr
        del output, diagnostic
    except subprocess.TimeoutExpired:
        raise pytest.fail.Exception(f"Isolated CLI exceeded its {CLI_TIMEOUT}s timeout.", pytrace=False) from None
    except (OSError, UnicodeError):
        raise pytest.fail.Exception("Could not launch or capture the isolated CLI.", pytrace=False) from None
    finally:
        # Pytest can display frame locals even when exception context is suppressed.
        env.clear()

    if child.returncode != exit_code:
        pytest.fail(f"Isolated CLI exited with {child.returncode}, expected {exit_code}.", pytrace=False)
    if not matches:
        pytest.fail("Isolated CLI output did not match the expected summary or diagnostic.", pytrace=False)


def _owned_rows(session, label, ids):
    field = ENTITY_ID_FIELDS[label]
    return session.run(
        f"MATCH (n:{label}) WHERE n.{field} IN $ids "
        f"RETURN n.{field} AS identity, elementId(n) AS element_id, labels(n) AS labels, properties(n) AS props",
        ids=ids,
    ).data()


@contextmanager
def _isolated_graph(identities):
    ids_by_label = {}
    for label in ENTITY_ID_FIELDS:
        ids = [identity for kind, identity in identities if kind == label]
        if ids:
            ids_by_label[label] = ids

    cleanup_issues = []
    try:
        with (
            _database_logging(),
            GraphDatabase.driver(
                _test_uri(), auth=(_test_setting("username"), _test_setting("password")),
            ) as driver,
            driver.session(database=_test_setting("database")) as session,
        ):
            for label, ids in ids_by_label.items():
                if _owned_rows(session, label, ids):
                    pytest.fail(f"Preexisting {label} identities in the isolated test database.", pytrace=False)

            primary_error = None
            try:
                yield session
            except BaseException as exc:
                primary_error = exc
                raise
            finally:
                for label, ids in ids_by_label.items():
                    try:
                        field = ENTITY_ID_FIELDS[label]
                        session.run(
                            f"MATCH (n:{label}) WHERE n.{field} IN $ids DETACH DELETE n", ids=ids,
                        ).consume()
                    except Exception:
                        cleanup_issues.append(f"{label} delete failed.")
                for label, ids in ids_by_label.items():
                    try:
                        if _owned_rows(session, label, ids):
                            cleanup_issues.append(f"{label} records remain.")
                    except Exception:
                        cleanup_issues.append(f"{label} verification failed.")
                if cleanup_issues:
                    message = "Isolated Neo4j cleanup failed. " + " ".join(cleanup_issues)
                    if primary_error is None:
                        pytest.fail(message, pytrace=False)
                    elif not isinstance(primary_error, (DriverError, Neo4jError, ValueError)):
                        primary_error.add_note(message)
    except (DriverError, Neo4jError, ValueError):
        # Keep the raw exception out of frame locals as well as the displayed chain.
        primary_error = None
        details = " ".join(cleanup_issues)
        raise pytest.fail.Exception(f"Isolated Neo4j operation failed. {details}".rstrip(), pytrace=False) from None


def _stored_properties(fields):
    """Express the public model values in the types returned by Neo4j."""
    return {
        key: value.value if isinstance(value, Enum) else Date.from_native(value) if isinstance(value, date) else value
        for key, value in fields.items() if value is not None
    }


def _expected_nodes(dataset):
    return {
        (node.entity_type, getattr(node, ENTITY_ID_FIELDS[node.entity_type])):
        _stored_properties(node.model_dump(exclude={"entity_type"}))
        for node in dataset.entities
    }


def _expected_edge(edge):
    model = RELATIONSHIP_PROPERTY_MODELS.get(edge.relationship_type)
    props = model.model_validate(edge.properties).model_dump() if model else {}
    return (
        (edge.source_type, edge.source_id), edge.relationship_type, (edge.target_type, edge.target_id),
        _stored_properties({**props, "revision": edge.revision}),
    )


def _typed_properties(props):
    # Equality alone treats True, 1, and 1.0 as interchangeable.
    return tuple(sorted((key, type(value), value) for key, value in props.items()))


def _edge_counts(edges):
    return Counter((source, kind, target, _typed_properties(props)) for source, kind, target, props in edges)


def _assert_graph(session, nodes, edges):
    element_ids = {}
    for label in ENTITY_ID_FIELDS:
        expected = {identity: props for (kind, identity), props in nodes.items() if kind == label}
        if not expected:
            continue
        rows = _owned_rows(session, label, list(expected))
        assert Counter(row["identity"] for row in rows) == Counter(expected.keys())
        for row in rows:
            assert row["labels"] == [label]
            assert _typed_properties(row["props"]) == _typed_properties(expected[row["identity"]])
            element_ids[row["element_id"]] = (label, row["identity"])

    actual = session.run(
        "MATCH (n) WHERE elementId(n) IN $ids "
        "MATCH (n)-[r]-() WITH DISTINCT r "
        "RETURN elementId(r) AS element_id, elementId(startNode(r)) AS source, type(r) AS kind, "
        "elementId(endNode(r)) AS target, properties(r) AS props",
        ids=list(element_ids),
    ).data()
    for row in actual:
        assert row["source"] in element_ids and row["target"] in element_ids, "Unexpected external endpoint"
    assert _edge_counts(
        (element_ids[row["source"]], row["kind"], element_ids[row["target"]], row["props"])
        for row in actual
    ) == _edge_counts(edges)
    return element_ids, {row["element_id"] for row in actual}


def _assert_constraints(session, nodes):
    definitions = {
        row["name"]: (row["type"], row["labelsOrTypes"], row["properties"])
        for row in session.run("SHOW CONSTRAINTS").data()
    }
    for label, field in ENTITY_ID_FIELDS.items():
        assert definitions[f"uq_{label.lower()}_{field.lower()}"] == ("UNIQUENESS", [label], [field])
        identity = next(identity for kind, identity in nodes if kind == label)
        with pytest.raises(ClientError) as failure:
            session.execute_write(
                lambda tx: tx.run(f"CREATE (:{label} {{{field}: $id}})", id=identity).consume(),
            )
        assert failure.value.code == "Neo.ClientError.Schema.ConstraintValidationFailed"
        assert len(_owned_rows(session, label, [identity])) == 1


def _summary(nodes, nodes_created, edges, edges_created):
    return (
        f"Nodes: {nodes} processed, {nodes_created} created\n"
        f"Relationships: {edges} processed, {edges_created} created\n"
    )


@pytest.mark.parametrize(
    "primary_error_type", [None, ValueError, DriverError, Neo4jError],
    ids=["cleanup-only", "ValueError", "DriverError", "Neo4jError"],
)
@pytest.mark.neo4j_offline
def test_cleanup_verifies_all_identities_and_sanitizes_failures(
    synthetic_connection_settings, monkeypatch, caplog, primary_error_type,
):
    operations = []
    message_canary = "sensitive-message-canary"
    note_canary = "sensitive-note-canary"

    def sensitive_error():
        error = (primary_error_type or ValueError)(message_canary)
        error.add_note(note_canary)
        return error

    def run(query, *, ids):
        (identity,) = ids
        deleting = "DETACH DELETE" in query
        operations.append(("delete" if deleting else "read", identity))
        if deleting and identity == "employee":
            raise sensitive_error()
        if not deleting and identity == "department" and ("delete", "department") in operations:
            raise sensitive_error()
        remains = identity == "employee" and ("delete", "employee") in operations
        return SimpleNamespace(consume=lambda: None, data=lambda: [{}] if remains else [])

    def driver(*args, **kwargs):
        logging.getLogger("neo4j.io").warning(message_canary)
        return nullcontext(SimpleNamespace(session=lambda **kwargs: nullcontext(SimpleNamespace(run=run))))

    monkeypatch.setattr(GraphDatabase, "driver", driver)
    with pytest.raises(pytest.fail.Exception) as failure:
        with _isolated_graph([("Employee", "employee"), ("Department", "department"), ("Project", "project")]):
            if primary_error_type is not None:
                raise sensitive_error()

    assert operations == [
        ("read", "employee"), ("read", "department"), ("read", "project"),
        ("delete", "employee"), ("delete", "department"), ("delete", "project"),
        ("read", "employee"), ("read", "department"), ("read", "project"),
    ]
    prefix = (
        "Isolated Neo4j operation failed." if primary_error_type is not None
        else "Isolated Neo4j cleanup failed."
    )
    assert str(failure.value) == (
        f"{prefix} Employee delete failed. Employee records remain. Department verification failed."
    )
    if primary_error_type is not None:
        assert failure.value.__suppress_context__
    reported = "".join(traceback.format_exception(failure.value)) + caplog.text
    assert message_canary not in reported
    assert note_canary not in reported


@pytest.mark.neo4j_offline
def test_cli_rejects_missing_staged_package(tmp_path, synthetic_connection_settings):
    _run_cli(tmp_path, exit_code=1, stderr="Isolated CLI setup verification failed.\n")


@pytest.mark.parametrize("uri", ["bolt://user:fake-secret@localhost", "bolt://localhost?token=fake-secret"])
@pytest.mark.neo4j_offline
def test_isolated_uri_rejects_credentials_without_reporting_them(monkeypatch, uri):
    monkeypatch.setenv("GRAPHRAG_TEST_NEO4J_URI", uri)
    with pytest.raises(pytest.fail.Exception) as failure:
        _test_uri()
    assert str(failure.value) == "Use a bare Neo4j endpoint for the isolated test URI."


@pytest.mark.neo4j_offline
def test_cli_timeout_reaps_child_without_reporting_its_output(tmp_path, monkeypatch, synthetic_connection_settings):
    process = None
    popen = subprocess.Popen

    def track_child(*args, **kwargs):
        nonlocal process
        process = popen(*args, **kwargs)
        return process

    monkeypatch.setattr(subprocess, "Popen", track_child)
    monkeypatch.setitem(globals(), "CLI_TIMEOUT", 2)
    monkeypatch.setitem(
        globals(), "CLI_LAUNCHER",
        "import time; print('synthetic-diagnostic-canary', flush=True); time.sleep(60)",
    )
    with pytest.raises(pytest.fail.Exception) as failure:
        _run_cli(tmp_path)
    assert str(failure.value) == "Isolated CLI exceeded its 2s timeout."
    assert failure.value.__suppress_context__
    assert process is not None and process.returncode is not None


@pytest.mark.neo4j_live
def test_reconcile_complete_import_and_reject_extra_labels_and_edges(cli_workspace):
    """Run only on the dedicated instance. Full reconciliation requires an empty graph."""
    config = load_synthetic_data_config(cli_workspace / "synthetic_data.yml")
    dataset = generate_initial_dataset(config)
    expected = _snapshot(*_prepare_dataset(dataset, config.reference_date, None, 500))
    nodes = _expected_nodes(dataset)
    with _isolated_graph(nodes) as session:
        if session.run("MATCH (n) RETURN 1 LIMIT 1").single() is not None:
            pytest.fail("Reconciliation requires an empty isolated graph.")
        _run_cli(cli_workspace, stdout=_summary(len(nodes), len(nodes), len(expected.edges), len(expected.edges)))
        session.execute_read(_reconcile, expected)
        employee = next(key for label, key in nodes if label == "Employee")
        session.run("MATCH (e:Employee {employee_id: $id}) SET e:Unexpected", id=employee).consume()
        with pytest.raises(GraphMismatch):
            session.execute_read(_reconcile, expected)
        session.run(
            "MATCH (e:Employee {employee_id: $id}) REMOVE e:Unexpected CREATE (e)-[:EXTRA]->(e)",
            id=employee,
        ).consume()
        with pytest.raises(GraphMismatch):
            session.execute_read(_reconcile, expected)


@pytest.mark.neo4j_live
def test_cli_import_replays_and_preserves_unrelated_graph(cli_workspace):
    dataset = generate_initial_dataset(load_synthetic_data_config(cli_workspace / "synthetic_data.yml"))
    nodes = _expected_nodes(dataset)
    edges = [_expected_edge(edge) for edge in dataset.relationships]
    employee_id, department_id = str(uuid4()), str(uuid4())
    employee, department = ("Employee", employee_id), ("Department", department_id)
    sentinels = {
        employee: {"employee_id": employee_id, "marker": "unrelated employee"},
        department: {"department_id": department_id, "marker": "unrelated department"},
    }
    sentinel_edge = (employee, "WORKS_IN", department, {"revision": 7, "marker": "keep"})

    with _isolated_graph(nodes.keys() | sentinels.keys()) as session:
        session.run(
            "CREATE (:Employee $employee)-[:WORKS_IN $edge]->(:Department $department)",
            employee=sentinels[employee], department=sentinels[department], edge=sentinel_edge[3],
        ).consume()
        sentinel_ids = _assert_graph(session, sentinels, [sentinel_edge])

        _run_cli(cli_workspace, stdout=_summary(len(nodes), len(nodes), len(edges), len(edges)))
        _assert_graph(session, nodes, edges)
        assert _assert_graph(session, sentinels, [sentinel_edge]) == sentinel_ids
        _assert_constraints(session, nodes)

        _run_cli(cli_workspace, stdout=_summary(len(nodes), 0, len(edges), 0))
        _assert_graph(session, nodes, edges)
        assert _assert_graph(session, sentinels, [sentinel_edge]) == sentinel_ids


@pytest.mark.neo4j_live
def test_cli_reports_partial_commit_and_recovers_on_replay(cli_workspace):
    config_path = cli_workspace / "recovery.yml"
    config_path.write_text(
        """schema_version: "1.0"
seed: 92
reference_date: 2026-06-01
counts: {employees: 30, departments: 5, projects: 12, skills: 20, technologies: 12, clients: 8, offices: 4}
""",
        encoding="utf-8",
    )
    dataset = generate_initial_dataset(load_synthetic_data_config(config_path))
    nodes = _expected_nodes(dataset)
    expected = _snapshot(*_prepare_dataset(dataset, date(2026, 6, 1), None, 500))
    edges = [
        _expected_edge(edge)
        for kind in RELATIONSHIP_ENDPOINTS
        for edge in dataset.relationships
        if edge.relationship_type == kind
    ]
    batch_size = 5
    work_edges = [edge for edge in edges if edge[1] == "WORKS_IN"]
    work_batches = [work_edges[i:i + batch_size] for i in range(0, len(work_edges), batch_size)]
    assert len(work_batches) >= 3
    assert edges[:len(work_edges)] == work_edges
    failure_batch_number = 2
    committed = work_batches[0]
    assert len(committed) == batch_size
    source, kind, target, _ = work_batches[failure_batch_number - 1][0]
    assert (source[0], kind, target[0]) == ("Employee", "WORKS_IN", "Department")
    assert source in nodes and target in nodes and source != target
    assert sum(edge[:3] == (source, kind, target) for edge in edges) == 1
    blockers = [(source, kind, target, {"revision": rev, "marker": "blocker"}) for rev in (8, 9)]
    args = ("--synthetic-config", config_path.name, "--batch-size", str(batch_size))

    with _isolated_graph(nodes) as session:
        blocker_ids = session.run(
            "CREATE (e:Employee {employee_id: $employee}), (d:Department {department_id: $department}) "
            "WITH e, d UNWIND $blockers AS props "
            "CREATE (e)-[r:WORKS_IN]->(d) SET r = props RETURN elementId(r) AS id",
            employee=source[1], department=target[1], blockers=[edge[3] for edge in blockers],
        ).value("id")
        assert len(blocker_ids) == 2

        _run_cli(
            cli_workspace, *args, exit_code=1,
            stderr=(
                f"Dataset ingestion relationships failed (duplicate relationship) for {kind} "
                f"batch {failure_batch_number}; "
                f"confirmed nodes {len(nodes)} processed/{len(nodes) - 2} created, relationships "
                f"{len(committed)} processed/{len(committed)} created; transaction outcome unknown\n"
                "The failed batch may have committed. After correcting the problem, replay the same full input.\n"
            ),
        )
        _assert_graph(session, nodes, committed + blockers)
        with pytest.raises(GraphMismatch):
            session.execute_read(_reconcile, expected, partial=True)

        result = session.run(
            "MATCH (:Employee {employee_id: $employee})-[r:WORKS_IN]->"
            "(:Department {department_id: $department}) WHERE elementId(r) IN $ids DELETE r",
            employee=source[1], department=target[1], ids=blocker_ids,
        ).consume()
        assert result.counters.relationships_deleted == len(blocker_ids)
        session.execute_read(_reconcile, expected, partial=True)
        with pytest.raises(GraphMismatch):
            session.execute_read(_reconcile, expected)
        _run_cli(
            cli_workspace, *args,
            stdout=_summary(len(nodes), 0, len(edges), len(edges) - len(committed)),
        )
        _assert_graph(session, nodes, edges)
        session.execute_read(_reconcile, expected)
