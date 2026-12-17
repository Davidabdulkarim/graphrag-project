"""Tests for CLI dispatch, Neo4j setup, and synthetic import."""

import ast
import builtins
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import date
import logging
from io import BytesIO, TextIOWrapper
from pathlib import Path
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, create_autospec

import neo4j
import pytest
from pydantic import SecretStr

from graphrag import cli, database, chatbot, ingestion, llm, qa_evidence, qa_tools, retrieval_models as rm
from graphrag.config import LLMSettings
from graphrag.llm.contracts import Exchange, ModelStep, ToolCall


@pytest.mark.parametrize("args, status", [([], 1), (["--allow-paid", "--confirm-gemini-free-tier"], 2)])
def test_chat_rejects_bad_usage_before_resources(monkeypatch, capsys, args, status):
    monkeypatch.setattr(sys, "argv", ["graphrag", "chat", *args])
    monkeypatch.setattr(cli, "open_provider", lambda **kw: pytest.fail("Unexpected provider"))
    monkeypatch.setattr(cli, "load_local_database", lambda: pytest.fail("Unexpected settings access"))
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == status
    assert capsys.readouterr().err


@pytest.mark.parametrize("budget", ["0", "1", "21"])
def test_chat_rejects_out_of_range_request_budget_before_resources(monkeypatch, capsys, budget):
    monkeypatch.setattr(sys, "argv", ["graphrag", "chat", "--live", "--max-requests", budget])
    monkeypatch.setattr(cli, "open_provider", lambda **kw: pytest.fail("Unexpected provider"))
    monkeypatch.setattr(cli, "load_local_database", lambda: pytest.fail("Unexpected settings access"))
    monkeypatch.setattr(database.GraphDatabase, "driver", lambda *a, **kw: pytest.fail("Unexpected database driver"))
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2
    assert capsys.readouterr().err.endswith("Maximum requests must be an integer from 2 through 20.\n")


@pytest.mark.parametrize(("provider", "paid", "free", "model", "key", "expected"), [
    ("openai", False, False, None, None, "--allow-paid"),
    ("gemini", False, False, None, None, "--confirm-gemini-free-tier"),
    ("gemini", True, False, None, None, "--allow-paid applies only to OpenAI"),
    ("openai", True, True, None, None, "--confirm-gemini-free-tier applies only to Gemini"),
    ("openai", True, False, None, None, "OPENAI_API_KEY is required"),
    ("gemini", False, True, None, None, "GEMINI_API_KEY is required"),
    ("openai", True, False, None, "private key", "OPENAI_API_KEY must be"),
    ("gemini", False, True, None, "private key", "GEMINI_API_KEY must be"),
    ("openai", True, False, "private model", None, "LLM_MODEL must be"),
    ("gemini", False, True, "gemini-private", None, "Free Tier allowlist"),
    ("openai", True, False, "gemini-private", None, "Set or clear it for OpenAI"),
    ("private", False, False, None, None, "LLM_PROVIDER must be"),
])
def test_chat_reports_only_vetted_configuration_errors(
    monkeypatch, tmp_path, capsys, provider, paid, free, model, key, expected,
):
    config = tmp_path / "config.yml"
    config.write_text("{}", encoding="utf-8")
    for name in ("LLM_MODEL", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_PROVIDER", provider)
    if model:
        monkeypatch.setenv("LLM_MODEL", model)
    if key:
        monkeypatch.setenv(f"{provider.upper()}_API_KEY", key)
    monkeypatch.setattr(cli, "open_provider", lambda **kw: llm.open_provider(
        config_path=config, env_file=tmp_path / "missing.env", **kw,
    ))
    monkeypatch.setattr(cli, "load_local_database", lambda: pytest.fail("Unexpected database setup"))
    assert cli._chat(mode=cli.ExecutionMode.LOCAL, live=True, allow_paid=paid, confirm_gemini_free_tier=free, max_requests=2) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert expected in output.err and "private" not in output.err


def test_chat_provider_rejection_never_loads_database_settings(monkeypatch, capsys):
    @contextmanager
    def reject(**kwargs):
        assert kwargs["live"] and kwargs["allow_paid"] and not kwargs["confirm_gemini_free_tier"]
        raise ValueError("secret-configuration")
        yield

    monkeypatch.setattr(cli, "open_provider", reject)
    monkeypatch.setattr(cli, "load_local_database", lambda: pytest.fail("Unexpected settings access"))
    assert cli._chat(mode=cli.ExecutionMode.LOCAL, live=True, allow_paid=True, confirm_gemini_free_tier=False, max_requests=20) == 1
    assert "secret-configuration" not in capsys.readouterr().err


@pytest.mark.parametrize(("provider", "authorization"), [
    ("gemini", "--confirm-gemini-free-tier"),
    ("openai", "--allow-paid"),
])
def test_chat_reports_the_selected_provider_extra_when_sdk_cannot_load(monkeypatch, capsys, provider, authorization):
    original_import = builtins.__import__

    def import_without_sdk(name, globals=None, locals=None, fromlist=(), level=0):
        if level == 1 and name == provider and globals is vars(llm):
            raise ImportError("private importer details")
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.delenv("OPENAI_LOG", raising=False)
    monkeypatch.setattr(builtins, "__import__", import_without_sdk)
    settings = LLMSettings(provider, "test-model", SecretStr("test-key"))
    monkeypatch.setattr(llm, "load_llm_settings", lambda **_: settings)
    monkeypatch.setattr(cli, "load_local_database", lambda: pytest.fail("Unexpected settings access"))
    monkeypatch.setattr(sys, "argv", ["graphrag", "chat", "--live", authorization])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 1
    assert capsys.readouterr().err == (
        f'The selected model provider SDK could not be loaded. Install the provider extra with '
        f'python -m pip install -e ".[{provider}]"\n'
    )


@pytest.mark.parametrize("stop, code", [
    ("eof", 0), ("interrupt", 130), ("interrupt_cleanup", 130), ("quit", 0), ("budget", 0), ("minimum_budget", 0),
    ("session_exit", 0),
    ("session_interrupt", 130), ("session_type_error", 1),
])
def test_chat_closes_resources_and_reset_preserves_requests(monkeypatch, capsys, caplog, stop, code):
    events = []
    double_failure = stop in ("session_interrupt", "session_type_error")
    identifier = "EMP-000001"
    employee = rm.EmployeeSummary(identifier, "Ada", "Ng", "Engineer")
    identity = rm.EntityIdentity("Employee", identifier)
    candidate = rm.EntityCandidate(identity, employee, rm.EntityMatchBasis.EXACT_ID)
    tool = "get_employee_skills"

    class ScriptedChat(Exchange):
        def _request(self, tools, result, timeout):
            events.append("request")
            if result is None:
                return ModelStep(ToolCall("read", tool, {"reference_kind": "id", "reference": identifier}))
            reference = result.payload["records"][0]["evidence_ref"]
            return ModelStep(ToolCall("done", "submit_answer", {
                "status": "answered", "statements": [{"text": "Ada is recorded.", "evidence_refs": [reference]}],
                "excerpt_refs": [],
            }))

    @contextmanager
    def session(**kwargs):
        assert stop in ("budget", "minimum_budget", "session_exit", "session_interrupt", "session_type_error")
        assert kwargs == {"database": "test-db"}
        events.append("session")
        try:
            yield object()
        except (KeyboardInterrupt, TypeError):
            if double_failure:
                raise TypeError("Private session cleanup diagnostic")
            raise
        if stop == "session_exit":
            raise OSError("credential in session cleanup failure")

    def skills(_, business_id):
        events.append("read")
        assert business_id == identifier
        if double_failure:
            failure = KeyboardInterrupt if stop == "session_interrupt" else TypeError
            raise failure("Private session body diagnostic")
        return rm.EmployeeSkillsResult(rm.LookupStatus.FOUND, employee)

    label, _, description = chatbot.tools._RETRIEVAL[tool]
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, tool, (label, skills, description))
    monkeypatch.setattr(chatbot.graph, "resolve_entity", lambda *a, **k: rm.EntityResolutionResult(
        rm.EntityResolutionStatus.FOUND, (candidate,),
    ))

    @contextmanager
    def provider(**kwargs):
        events.append("provider")
        try:
            yield SimpleNamespace(open_exchange=lambda *args: ScriptedChat())
        finally:
            events.append("provider closed")

    @contextmanager
    def driver(*args, **kwargs):
        assert kwargs == {"auth": ("neo4j", "fake"), "connection_timeout": 2.0,
                          "connection_acquisition_timeout": 3.0, "max_transaction_retry_time": 0.0}
        events.append("driver")
        try:
            yield SimpleNamespace(session=session)
        finally:
            events.append("driver closed")
            if stop == "interrupt_cleanup":
                raise RuntimeError("credential in cleanup failure")

    replies = iter({"eof": [EOFError()], "interrupt": [KeyboardInterrupt()],
                    "interrupt_cleanup": [KeyboardInterrupt()], "quit": ["/quit"],
                    "budget": ["Skills of EMP-000001?", "/reset", "For the same employee, which skills?"],
                    "minimum_budget": ["Skills of EMP-000001?"],
                    "session_exit": ["Skills of EMP-000001?", "/quit"],
                    "session_interrupt": ["Skills of EMP-000001?"],
                    "session_type_error": ["Skills of EMP-000001?"]}[stop])

    def input_reply(prompt):
        reply = next(replies)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    monkeypatch.setattr(cli, "open_provider", provider)
    monkeypatch.setattr(cli, "load_local_database", lambda: SimpleNamespace(
        neo4j_uri="bolt://unused", neo4j_username="neo4j", neo4j_password=SecretStr("fake"),
        neo4j_database="test-db",
    ))
    monkeypatch.setattr(database.GraphDatabase, "driver", driver)
    monkeypatch.setattr("builtins.input", input_reply)
    if stop in ("minimum_budget", "quit"):
        budget = "2" if stop == "minimum_budget" else "20"
        monkeypatch.setattr(sys, "argv", ["graphrag", "chat", "--live", "--allow-paid", "--max-requests", budget])
        with pytest.raises(SystemExit) as error:
            cli.main()
        assert error.value.code == code
    else:
        assert cli._chat(mode=cli.ExecutionMode.LOCAL, live=True, allow_paid=True, confirm_gemini_free_tier=False, max_requests=4) == code
    assert events[:2] == ["provider", "driver"] and events[-2:] == ["driver closed", "provider closed"]
    request_counts = {"budget": 3, "minimum_budget": 2, "session_exit": 1}
    assert events.count("request") == request_counts.get(stop, int(double_failure))
    if stop in ("budget", "minimum_budget"):
        output = capsys.readouterr()
        assert "No skills recorded." in output.out
        if stop == "budget":
            assert "invalid tool exchange" in output.err
        assert "insufficient request budget" in output.err
        assert events.count("session") == events.count("read") == 1
    elif stop == "session_exit":
        output = capsys.readouterr()
        assert output.out == ""
        assert output.err.strip() == "The graph session could not be opened or closed."
        assert events.count("session") == events.count("read") == 1
    elif double_failure:
        output = capsys.readouterr()
        assert output.out == ""
        assert output.err.strip() == ("Chat failed." if stop == "session_type_error" else "")
        record, = (record for record in caplog.records if record.name == "graphrag.chatbot")
        assert record.getMessage() == "Graph session cleanup failed while handling another error."
        assert record.exc_info is None
        assert events.count("session") == events.count("read") == 1
    else:
        assert "credential in cleanup failure" not in capsys.readouterr().err


@pytest.mark.parametrize("encoding", ["cp1252", "utf-8"])
def test_chat_output_handles_relationship_excerpt_and_unicode_prompt(monkeypatch, encoding):
    employee = rm.EntityIdentity("Employee", "EMP-000001")
    project = rm.EntityIdentity("Project", "PRJ-000001")
    staffing = rm.ProjectStaffingResult(
        rm.LookupStatus.FOUND, rm.ProjectSummary(project.business_id, "Platform", "active"),
        assignments=(rm.ProjectAssignment(
            rm.EmployeeSummary(employee.business_id, "Ada", "Ng", "Engineer"), "Engineer", 50, None, None,
            rm.EdgeEvidence(employee, "WORKS_ON", project),
        ),),
    )
    ledger = qa_evidence.EvidenceLedger()
    call = ToolCall("staffing", "get_project_staffing", {"reference_kind": "id", "reference": project.business_id})
    staged = ledger.stage_result(call, qa_evidence.prepare_evidence(staffing))
    ledger.mark_submitted(staged)
    ledger.mark_delivered(staged)
    relationship = staged.result.payload["records"][1]["evidence_ref"]
    terminal = ToolCall("end", "submit_answer", {
        "status": "answered", "statements": [], "excerpt_refs": [relationship],
    })
    excerpt = qa_tools.render_submission(qa_tools.validate_submission(
        terminal, ledger, context=qa_tools.TerminalContext(qa_tools.TerminalMode.EXCERPTS),
    ))
    assert "→" in excerpt
    replies = iter(["first question", "確認", "second question", "/quit"])
    asked = []

    def input_reply(prompt):
        sys.stdout.write(prompt + "\n")
        return next(replies)

    def ask(question, reply):
        asked.append(question)
        if len(asked) == 1:
            assert reply("確認: ") == "確認"
            return excerpt
        return "- Café 確認"

    monkeypatch.setattr(cli, "Chat", lambda *a, **k: SimpleNamespace(remaining_requests=20, ask=ask))
    monkeypatch.setattr(cli, "open_provider", lambda **k: nullcontext(object()))
    monkeypatch.setattr(cli, "load_local_database", lambda: SimpleNamespace(
        neo4j_uri="bolt://unused", neo4j_username="neo4j", neo4j_password=SecretStr("fake"),
    ))
    monkeypatch.setattr(database.GraphDatabase, "driver", lambda *a, **k: nullcontext(object()))
    monkeypatch.setattr("builtins.input", input_reply)
    with TextIOWrapper(BytesIO(), encoding=encoding, errors="strict", write_through=True) as stream:
        with monkeypatch.context() as local:
            local.setattr(sys, "stdout", stream)
            assert cli._chat(mode=cli.ExecutionMode.LOCAL, live=True, allow_paid=True, confirm_gemini_free_tier=False, max_requests=20) == 0
        output = stream.buffer.getvalue().decode(encoding)
        assert stream.encoding == encoding and stream.errors == "strict"
    assert asked == ["first question", "second question"]
    assert "WORKS_ON" in output and "Café" in output
    arrow, prompt = ("→", "確認") if encoding == "utf-8" else (r"\u2192", r"\u78ba\u8a8d")
    assert arrow in output and output.count(prompt) == 2


@pytest.mark.parametrize("command", ["/cancel", "/reset", "/quit", None])
def test_scope_clarification_keeps_cli_interrupt_commands(monkeypatch, capsys, command):
    replies = iter(["What skills do they have?", command, "/quit"])

    def input_reply(prompt):
        reply = next(replies)
        if reply is None:
            raise EOFError
        return reply

    def unexpected_work(*args, **kwargs):
        pytest.fail("A scope clarification must not open a graph session or provider exchange.")

    monkeypatch.setattr(cli, "open_provider", lambda **k: nullcontext(SimpleNamespace(open_exchange=unexpected_work)))
    monkeypatch.setattr(cli, "load_local_database", lambda: SimpleNamespace(
        neo4j_uri="bolt://unused", neo4j_username="neo4j", neo4j_password=SecretStr("fake"),
    ))
    monkeypatch.setattr(database.GraphDatabase, "driver", lambda *a, **k: nullcontext(
        SimpleNamespace(session=unexpected_work),
    ))
    monkeypatch.setattr("builtins.input", input_reply)
    assert cli._chat(mode=cli.ExecutionMode.LOCAL, live=True, allow_paid=True, confirm_gemini_free_tier=False, max_requests=20) == 0
    assert not capsys.readouterr().err


def test_check_database_queries_configured_database(monkeypatch, capsys):
    settings = MagicMock(
        neo4j_uri="bolt://localhost:7687",
        neo4j_username="neo4j",
        neo4j_password=SecretStr("test-password"),
        neo4j_database="test-db",
    )
    driver = MagicMock()
    session = MagicMock()
    driver.__enter__.return_value = driver
    driver.session.return_value.__enter__.return_value = session
    monkeypatch.setattr(cli, "load_local_database", lambda: settings)
    monkeypatch.setattr(database.GraphDatabase, "driver", lambda *args, **kwargs: driver)

    result = cli.check_database()

    assert result == 0
    driver.session.assert_called_once_with(database="test-db")
    session.run.assert_called_once_with("RETURN 1")
    assert capsys.readouterr().out == "Connected to Neo4j successfully (bolt://localhost:7687).\n"


def test_check_database_reports_connection_error(monkeypatch, capsys):
    settings = MagicMock(
        neo4j_uri="bolt://localhost:7687",
        neo4j_username="neo4j",
        neo4j_password=SecretStr("test-password"),
        neo4j_database="neo4j",
    )
    driver = MagicMock()
    driver.__enter__.side_effect = RuntimeError("database unavailable password=db-secret api_key=api-secret")
    monkeypatch.setattr(cli, "load_local_database", lambda: settings)
    monkeypatch.setattr(database.GraphDatabase, "driver", lambda *args, **kwargs: driver)

    result = cli.check_database()

    assert result == 1
    error = capsys.readouterr().err
    assert "Neo4j connection failed (RuntimeError)" in error
    assert "db-secret" not in error
    assert "api-secret" not in error


def test_check_database_reports_configuration_error(monkeypatch, capsys):
    monkeypatch.setattr(
        cli,
        "load_local_database",
        lambda: (_ for _ in ()).throw(RuntimeError("invalid configuration password=super-secret-api-key")),
    )

    assert cli.check_database() == 1
    error = capsys.readouterr().err
    assert "Configuration error (RuntimeError)" in error
    assert "super-secret-api-key" not in error


def test_init_constraints_uses_configured_database(monkeypatch, capsys):
    settings = MagicMock(
        neo4j_uri="bolt://localhost:7687",
        neo4j_username="neo4j",
        neo4j_password=SecretStr("test-password"),
        neo4j_database="test-db",
    )
    driver = MagicMock()
    session = MagicMock()
    driver.__enter__.return_value = driver
    driver.session.return_value.__enter__.return_value = session
    monkeypatch.setattr(cli, "load_local_database", lambda: settings)
    monkeypatch.setattr(database.GraphDatabase, "driver", lambda *args, **kwargs: driver)
    initialize = MagicMock()
    monkeypatch.setattr(cli, "initialize_constraints", initialize)

    assert cli.init_constraints() == 0
    driver.session.assert_called_once_with(database="test-db")
    initialize.assert_called_once_with(session)
    assert "initialized and verified" in capsys.readouterr().out


def test_init_constraints_reports_database_error(monkeypatch, capsys):
    settings = MagicMock(
        neo4j_uri="bolt://localhost:7687",
        neo4j_username="neo4j",
        neo4j_password=SecretStr("test-password"),
        neo4j_database="neo4j",
    )
    driver = MagicMock()
    driver.__enter__.return_value = driver
    driver.session.return_value.__enter__.return_value = MagicMock()
    monkeypatch.setattr(cli, "load_local_database", lambda: settings)
    monkeypatch.setattr(database.GraphDatabase, "driver", lambda *args, **kwargs: driver)
    monkeypatch.setattr(
        cli,
        "initialize_constraints",
        lambda target: (_ for _ in ()).throw(
            RuntimeError("constraint error password=db-secret api_key=api-secret")
        ),
    )

    assert cli.init_constraints() == 1
    error = capsys.readouterr().err
    assert "Neo4j constraint initialization failed (RuntimeError)" in error
    assert "db-secret" not in error
    assert "api-secret" not in error


def test_init_constraints_reports_configuration_error(monkeypatch, capsys):
    monkeypatch.setattr(
        cli,
        "load_local_database",
        lambda: (_ for _ in ()).throw(RuntimeError("invalid configuration password=super-secret-api-key")),
    )

    assert cli.init_constraints() == 1
    error = capsys.readouterr().err
    assert "Configuration error (RuntimeError)" in error
    assert "super-secret-api-key" not in error


def _run_cli(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["graphrag", *args])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    return exit_info.value.code


@pytest.fixture
def import_mocks(monkeypatch):
    mocks = MagicMock()
    mocks.load_local_database.return_value = SimpleNamespace(
        neo4j_uri="bolt://localhost:7687", neo4j_username="neo4j",
        neo4j_password=SecretStr("configured-secret"), neo4j_database="test-db",
    )
    mocks.load_synthetic_data_config.return_value = SimpleNamespace(reference_date=date(2026, 6, 1))
    mocks.initial_counts.return_value = {"employees": 4}
    mocks.ingest_dataset.return_value = cli.IngestionSummary(7, 2, 9, 3)
    for name in (
        "load_local_database", "load_synthetic_data_config", "generate_initial_dataset",
        "initial_counts", "initialize_constraints", "ingest_dataset",
    ):
        original = getattr(mocks, name)
        replacement = create_autospec(getattr(cli, name), return_value=original.return_value)
        mocks.attach_mock(replacement, name)
        monkeypatch.setattr(cli, name, replacement)
    driver = create_autospec(database.GraphDatabase.driver)
    mocks.attach_mock(driver, "driver")
    monkeypatch.setattr(database.GraphDatabase, "driver", driver)
    return mocks


@pytest.mark.parametrize(("args", "config_path", "batch_size"), [
    ((), None, 500),
    (("--synthetic-config", "custom.yml", "--batch-size", "250"), "custom.yml", 250),
])
def test_import_wires_config_constraints_and_ingestion(
    monkeypatch, capsys, import_mocks, args, config_path, batch_size,
):
    mocks = import_mocks
    assert _run_cli(monkeypatch, "import-synthetic", *args) == 0
    config = mocks.load_synthetic_data_config.return_value
    driver = mocks.driver.return_value
    session_manager = driver.__enter__.return_value.session
    session = session_manager.return_value.__enter__.return_value
    mocks.load_synthetic_data_config.assert_called_once_with(config_path)
    mocks.generate_initial_dataset.assert_called_once_with(config)
    mocks.initial_counts.assert_called_once_with(config)
    mocks.driver.assert_called_once_with("bolt://localhost:7687", auth=("neo4j", "configured-secret"))
    session_manager.assert_called_once_with(database="test-db")
    mocks.initialize_constraints.assert_called_once_with(session)
    mocks.ingest_dataset.assert_called_once_with(
        session, mocks.generate_initial_dataset.return_value, date(2026, 6, 1),
        expected_counts={"employees": 4}, batch_size=batch_size,
    )
    call_names = [call[0] for call in mocks.mock_calls]
    assert call_names.index("generate_initial_dataset") < call_names.index("driver")
    assert call_names.index("initialize_constraints") < call_names.index("ingest_dataset")
    session_manager.return_value.__exit__.assert_called_once()
    driver.__exit__.assert_called_once()
    captured = capsys.readouterr()
    assert captured.out == "Nodes: 7 processed, 2 created\nRelationships: 9 processed, 3 created\n"
    assert captured.err == ""


@pytest.mark.parametrize("args", [
    (), ("sensitive-token",), ("import-synthetic", "--sensitive-token"),
    ("import-synthetic", "--batch-size"), ("import-synthetic", "--synthetic-config"),
])
def test_invalid_cli_usage_is_safe_and_performs_no_work(monkeypatch, capsys, import_mocks, args):
    assert _run_cli(monkeypatch, *args) == 2
    assert import_mocks.mock_calls == []
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage:" in captured.err
    assert "Invalid command or arguments" in captured.err
    assert "positive integer" not in captured.err
    assert "sensitive-token" not in captured.err


@pytest.mark.parametrize("value", ["0", "-2", "1.5", "True", "sensitive-token", "1_000", "9" * 5000])
def test_invalid_batch_size_has_specific_safe_diagnostic(monkeypatch, capsys, import_mocks, value):
    assert _run_cli(monkeypatch, "import-synthetic", "--batch-size", value) == 2
    assert import_mocks.mock_calls == []
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Batch size must be a positive integer." in captured.err
    assert value not in captured.err


@pytest.mark.parametrize(("args", "expected"), [
    (("--help",), "import-synthetic"),
    (("import-synthetic", "--help"), "--synthetic-config"),
])
def test_cli_help_requires_no_configuration(monkeypatch, capsys, import_mocks, args, expected):
    assert _run_cli(monkeypatch, *args) == 0
    assert expected in capsys.readouterr().out
    assert import_mocks.mock_calls == []


@pytest.mark.parametrize(("command", "handler"), [
    ("check-db", "check_database"),
    ("init-constraints", "init_constraints"),
])
@pytest.mark.parametrize("exit_code", [0, 1])
def test_existing_cli_command_dispatch(monkeypatch, command, handler, exit_code):
    operation = create_autospec(getattr(cli, handler), return_value=exit_code)
    monkeypatch.setattr(cli, handler, operation)
    assert _run_cli(monkeypatch, command) == exit_code
    operation.assert_called_once_with()


@pytest.mark.parametrize(("step", "diagnostic"), [
    ("load_synthetic_data_config", "Synthetic configuration failed"),
    ("generate_initial_dataset", "Synthetic dataset generation failed"),
    ("initial_counts", "Synthetic dataset generation failed"),
    ("load_local_database", "Application configuration failed"),
    ("driver", "Neo4j connection or session setup failed"),
    ("initialize_constraints", "Neo4j identity constraint initialization or verification failed"),
    ("ingest_dataset", "Confirmed progress is unavailable"),
])
def test_import_failure_stops_and_sanitizes_output(monkeypatch, capsys, import_mocks, step, diagnostic):
    getattr(import_mocks, step).side_effect = RuntimeError("password=exception-secret")
    assert _run_cli(monkeypatch, "import-synthetic", "--synthetic-config", "path-secret.yml") == 1
    if step != "ingest_dataset":
        import_mocks.ingest_dataset.assert_not_called()
    if step in {"load_synthetic_data_config", "generate_initial_dataset", "initial_counts", "load_local_database"}:
        import_mocks.driver.assert_not_called()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert diagnostic in captured.err
    for secret in ("exception-secret", "path-secret", "configured-secret", "Traceback"):
        assert secret not in captured.err


@pytest.mark.parametrize(("stage", "category", "record_type", "outcome", "counts"), [
    ("preflight", "validation", None, "not_started", (0, 0, 0, 0)),
    ("nodes", "database", "Employee", "unknown", (7, 2, 0, 0)),
    ("relationships", "endpoint validation", "WORKS_IN", "unknown", (7, 2, 5, 3)),
])
def test_import_reports_structured_failure_even_if_cleanup_fails(
    monkeypatch, capsys, import_mocks, stage, category, record_type, outcome, counts,
):
    error = cli.DatasetIngestionError(
        stage=stage, failure_category=category, confirmed=cli.IngestionSummary(*counts),
        record_type=record_type, batch_number=2 if record_type else None, commit_outcome=outcome,
    )
    error.__cause__ = RuntimeError("ingestion-chain-secret")
    import_mocks.ingest_dataset.side_effect = error
    driver = import_mocks.driver.return_value
    session = driver.__enter__.return_value.session.return_value
    session.__exit__.side_effect = RuntimeError("cleanup-secret")
    assert _run_cli(monkeypatch, "import-synthetic") == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"{stage} failed ({category})" in captured.err
    assert f"nodes {counts[0]} processed/{counts[1]} created" in captured.err
    assert f"relationships {counts[2]} processed/{counts[3]} created" in captured.err
    assert f"transaction outcome {outcome}" in captured.err
    if record_type:
        assert f"{record_type} batch 2" in captured.err
        assert "may have committed" in captured.err and "replay the same full input" in captured.err
    else:
        assert "No dataset batches ran" in captured.err
    assert "secret" not in captured.err and "Traceback" not in captured.err
    driver.__exit__.assert_called_once()


def test_import_reports_confirmed_success_counts_if_cleanup_fails(monkeypatch, capsys, import_mocks):
    import_mocks.driver.return_value.__exit__.side_effect = RuntimeError("cleanup-secret")
    assert _run_cli(monkeypatch, "import-synthetic") == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Ingestion completed, but Neo4j cleanup failed" in captured.err
    assert "Nodes: 7 processed, 2 created" in captured.err
    assert "Relationships: 9 processed, 3 created" in captured.err
    assert "cleanup-secret" not in captured.err


def test_import_session_creation_failure_closes_driver(monkeypatch, capsys, import_mocks):
    driver = import_mocks.driver.return_value
    session_factory = driver.__enter__.return_value.session
    session_factory.side_effect = RuntimeError("session-factory-secret")
    assert _run_cli(monkeypatch, "import-synthetic") == 1
    driver.__exit__.assert_called_once()
    import_mocks.initialize_constraints.assert_not_called()
    import_mocks.ingest_dataset.assert_not_called()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Neo4j connection or session setup failed" in captured.err
    assert "session-factory-secret" not in captured.err


def test_import_session_entry_failure_closes_driver(monkeypatch, capsys, import_mocks):
    driver = import_mocks.driver.return_value
    session = driver.__enter__.return_value.session.return_value
    session.__enter__.side_effect = RuntimeError("session-entry-secret")
    assert _run_cli(monkeypatch, "import-synthetic") == 1
    driver.__exit__.assert_called_once()
    session.__exit__.assert_not_called()
    import_mocks.initialize_constraints.assert_not_called()
    import_mocks.ingest_dataset.assert_not_called()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Neo4j connection or session setup failed" in captured.err
    assert "session-entry-secret" not in captured.err


def test_import_preserves_constraint_failure_during_cleanup(monkeypatch, capsys, import_mocks):
    driver = import_mocks.driver.return_value
    session = driver.__enter__.return_value.session.return_value
    import_mocks.initialize_constraints.side_effect = RuntimeError("constraint-secret")
    session.__exit__.side_effect = RuntimeError("cleanup-secret")
    assert _run_cli(monkeypatch, "import-synthetic") == 1
    import_mocks.ingest_dataset.assert_not_called()
    driver.__exit__.assert_called_once()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "Neo4j identity constraint initialization or verification failed. No dataset batches ran.\n"
    )


def test_import_replay_reports_zero_creations(monkeypatch, capsys, import_mocks):
    import_mocks.ingest_dataset.side_effect = [
        cli.IngestionSummary(7, 7, 9, 9),
        cli.IngestionSummary(7, 0, 9, 0),
    ]
    assert _run_cli(monkeypatch, "import-synthetic") == 0
    assert capsys.readouterr().out == "Nodes: 7 processed, 7 created\nRelationships: 9 processed, 9 created\n"
    assert _run_cli(monkeypatch, "import-synthetic") == 0
    captured = capsys.readouterr()
    assert captured.out == "Nodes: 7 processed, 0 created\nRelationships: 9 processed, 0 created\n"
    assert captured.err == ""


def test_import_missing_summary_has_safe_operational_failure(monkeypatch, capsys, import_mocks):
    import_mocks.ingest_dataset.return_value = None
    assert _run_cli(monkeypatch, "import-synthetic") == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Dataset ingestion returned no summary. Confirmed progress is unavailable" in captured.err


@pytest.mark.parametrize("uri", [
    "neo4j://user:uri-secret@localhost:7687",
    "neo4j://localhost:7687?token=uri-secret",
    "neo4j://localhost/uri-secret",
    "neo4j://localhost#uri-secret",
    "neo4j://localhost\nuri-secret",
])
def test_check_db_success_omits_uri_with_sensitive_components(monkeypatch, capsys, import_mocks, uri):
    import_mocks.load_local_database.return_value.neo4j_uri = uri
    assert _run_cli(monkeypatch, "check-db") == 0
    captured = capsys.readouterr()
    assert captured.out == "Connected to Neo4j successfully.\n"
    assert captured.err == ""


@pytest.mark.parametrize("command", ["check-db", "init-constraints", "import-synthetic"])
@pytest.mark.parametrize("exit_code", [0, 1])
def test_database_commands_contain_driver_logs_and_restore_logging(
    monkeypatch, capsys, caplog, import_mocks, command, exit_code,
):
    threshold = logging.root.manager.disable

    def emit(phase):
        for name in database._NEO4J_LOG_ORIGINS:
            logging.getLogger(name).error("driver-secret %s", phase)
        logging.getLogger("neo4j_other").error("unrelated %s", phase)

    def log_then_finish(*args, **kwargs):
        emit("execute")
        if exit_code:
            raise RuntimeError("database-secret")
        return cli.IngestionSummary(7, 2, 9, 3)

    driver = import_mocks.driver.return_value
    session_manager = driver.__enter__.return_value.session.return_value
    session = session_manager.__enter__.return_value

    def open_driver(*args, **kwargs):
        emit("driver setup")
        return driver

    def enter_session():
        emit("session setup")
        return session

    import_mocks.driver.side_effect = open_driver
    session_manager.__enter__.side_effect = enter_session
    session_manager.__exit__.side_effect = lambda *_: emit("session cleanup")
    driver.__exit__.side_effect = lambda *_: emit("driver cleanup")
    operation = {
        "check-db": session.run.return_value.consume,
        "init-constraints": import_mocks.initialize_constraints,
        "import-synthetic": import_mocks.ingest_dataset,
    }[command]
    operation.side_effect = log_then_finish

    def logger_settings(logger):
        return (tuple(logger.handlers), tuple(logger.filters), logger.level, logger.propagate)

    configured = {}
    try:
        for name in database._NEO4J_LOG_ORIGINS:
            logger = logging.getLogger(name)
            handler = MagicMock(spec=logging.Handler, level=logging.NOTSET)
            existing_filter = logging.Filter()
            logger.addHandler(handler)
            logger.addFilter(existing_filter)
            caplog.set_level(logging.ERROR, logger=name)
            monkeypatch.setattr(logger, "propagate", name != "neo4j.session")
            configured[logger] = (handler, existing_filter, logger_settings(logger))

        assert _run_cli(monkeypatch, command) == exit_code
        captured = capsys.readouterr()
        assert "secret" not in captured.out + captured.err
        assert bool(captured.out) == (exit_code == 0)
        assert bool(captured.err) == (exit_code != 0)
        assert "driver-secret" not in caplog.text
        assert [r.getMessage() for r in caplog.records if r.name == "neo4j_other"] == [
            f"unrelated {phase}" for phase in
            ("driver setup", "session setup", "execute", "session cleanup", "driver cleanup")
        ]
        assert logging.root.manager.disable == threshold
        for logger, (handler, _, original) in configured.items():
            assert not handler.handle.called, logger.name
            assert logger_settings(logger) == original, logger.name
        for logger, (handler, _, _) in configured.items():
            handler.handle.reset_mock()
            logger.error("Logging works after the command")
            handler.handle.assert_called_once()
            (record,) = handler.handle.call_args.args
            assert record.name == logger.name
            assert record.getMessage() == "Logging works after the command"
    finally:
        for logger, (handler, existing_filter, _) in configured.items():
            logger.removeFilter(existing_filter)
            logger.removeHandler(handler)


def test_import_loads_and_generates_real_default_dataset(monkeypatch, import_mocks):
    from graphrag.synthetic_data.config import load_synthetic_data_config
    from graphrag.synthetic_data.generator import generate_initial_dataset, initial_counts

    monkeypatch.setattr(cli, "load_synthetic_data_config", load_synthetic_data_config)
    monkeypatch.setattr(cli, "generate_initial_dataset", generate_initial_dataset)
    monkeypatch.setattr(cli, "initial_counts", initial_counts)
    assert _run_cli(monkeypatch, "import-synthetic") == 0
    call = import_mocks.ingest_dataset.call_args
    dataset = call.args[1]
    config = load_synthetic_data_config()
    assert call.args[2] == config.reference_date
    assert call.kwargs["expected_counts"] == initial_counts(config)
    assert len(dataset.entities) == sum(call.kwargs["expected_counts"].values())
    assert dataset.relationships


def test_import_rejects_oversized_generated_id_before_starting_database_setup(monkeypatch, capsys, import_mocks):
    from graphrag.synthetic_data import generator
    from graphrag.synthetic_data.config import load_synthetic_data_config

    original_id = generator._id

    def generate_id(prefix, ordinal):
        if (prefix, ordinal) == ("DEP", 2):
            return "private-identifier-" + "x" * 7680
        return original_id(prefix, ordinal)

    monkeypatch.setattr(generator, "_id", generate_id)
    monkeypatch.setattr(cli, "load_synthetic_data_config", load_synthetic_data_config)
    monkeypatch.setattr(cli, "generate_initial_dataset", generator.generate_initial_dataset)

    assert _run_cli(monkeypatch, "import-synthetic", "--batch-size", "1") == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "Synthetic dataset generation failed. Check the synthetic configuration.\n"
    import_mocks.driver.assert_not_called()
    import_mocks.initialize_constraints.assert_not_called()
    import_mocks.ingest_dataset.assert_not_called()


def _reviewed_watcher_lookups(tree: ast.Module) -> set[ast.Call]:
    """Find the optional debug watcher's lookup over caller-supplied names."""
    imported_lookups = {
        alias.asname or alias.name
        for statement in tree.body
        if isinstance(statement, ast.ImportFrom)
        and statement.module == "logging" and statement.level == 0
        for alias in statement.names
        if alias.name == "getLogger"
    }
    reviewed_forms = {
        (
            "super().__init__()",
            f"self.{attribute} = logger_names",
            f"self._loggers = [{lookup}(name) for name in self.{attribute}]",
        ): lookup
        for lookup, attribute in (("getLogger", "logger_names"), ("_getLogger", "_logger_names"))
        if lookup in imported_lookups
    }
    candidates = []
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef) or cls.name != "Watcher":
            continue
        for method in cls.body:
            if not (
                isinstance(method, ast.FunctionDef)
                and method.name == "__init__"
                and method.args.vararg
                and method.args.vararg.arg == "logger_names"
            ):
                continue
            # Both reviewed constructors use *logger_names immediately after super().
            lookup = reviewed_forms.get(tuple(ast.unparse(stmt) for stmt in method.body[:3]))
            if lookup is None:
                continue
            if any(
                isinstance(argument, ast.arg) and argument.arg == lookup
                for argument in ast.iter_child_nodes(method.args)
            ):
                continue
            candidates.append(method.body[2].value.elt)
    return set(candidates) if len(candidates) == 1 else set()


def _scan_logging_origins(source: str | bytes, filename: str) -> tuple[dict[str, list[str]], list[str]]:
    tree = ast.parse(source, filename=filename)
    nodes = list(ast.walk(tree))
    parents = {child: parent for parent in nodes for child in ast.iter_child_nodes(parent)}
    origins: dict[str, list[str]] = {}
    unreviewed: list[str] = []
    logging_calls = {
        "getLogger", "Logger", "log", "debug", "info", "warning", "warn",
        "error", "exception", "critical", "fatal",
    }
    aliases = {}
    modules = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            modules.update(alias.asname or alias.name for alias in node.names if alias.name == "logging")
        elif isinstance(node, ast.ImportFrom) and node.module == "logging":
            aliases.update({
                alias.asname or alias.name: alias.name
                for alias in node.names if alias.name in logging_calls
            })
            if any(alias.name == "*" for alias in node.names):
                unreviewed.append(f"{filename}:{node.lineno}: wildcard logging import")

    watcher_lookup = _reviewed_watcher_lookups(tree) if filename == "debug.py" else set()

    for node in nodes:
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            operation = aliases.get(node.id)
        elif (
            isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load)
            and isinstance(node.value, ast.Name) and node.value.id in modules
            and node.attr in logging_calls
        ):
            operation = node.attr
        else:
            operation = None
        if operation is None:
            continue

        location = f"{filename}:{node.lineno}"
        call = parents.get(node)
        if not isinstance(call, ast.Call) or call.func is not node:
            unreviewed.append(f"{location}: indirect logging reference {ast.unparse(node)}")
            continue
        if call in watcher_lookup and operation == "getLogger":
            continue
        name = call.args[0] if call.args else next(
            (keyword.value for keyword in call.keywords if keyword.arg == "name"), None,
        )
        if operation == "getLogger" and isinstance(name, ast.Constant) and isinstance(name.value, str):
            origins.setdefault(name.value, []).append(location)
        else:
            unreviewed.append(f"{location}: {ast.unparse(call)}")

    return origins, unreviewed


def _assert_logger_inventory(origins: dict[str, list[str]], unreviewed: list[str]) -> None:
    expected = set(database._NEO4J_LOG_ORIGINS)
    unexpected = {name: locations for name, locations in origins.items() if name not in expected}
    missing = expected - origins.keys()
    missing_legacy_routes = set()
    if missing == {"neo4j.session"}:
        # The legacy driver routes session logging to the guarded pool origin.
        session_modules = {"_sync/work/session.py", "_async/work/session.py"}
        pool_modules = {location.partition(":")[0] for location in origins["neo4j.pool"]}
        missing_legacy_routes = session_modules - pool_modules
        if not missing_legacy_routes:
            missing.clear()

    assert not (unexpected or missing or unreviewed), (
        f"Review Neo4j {neo4j.__version__} logging before updating the guard. "
        f"New origins: {unexpected}; missing origins: {sorted(missing)}; "
        f"missing legacy session routes: {sorted(missing_legacy_routes)}; "
        f"unreviewed calls: {unreviewed}"
    )


def test_installed_driver_logger_inventory_matches_guard():
    root = Path(neo4j.__file__).parent
    origins: dict[str, list[str]] = {}
    unreviewed = []
    for path in sorted(root.rglob("*.py")):
        filename = path.relative_to(root).as_posix()
        file_origins, file_unreviewed = _scan_logging_origins(path.read_bytes(), filename)
        for name, locations in file_origins.items():
            origins.setdefault(name, []).extend(locations)
        unreviewed.extend(file_unreviewed)

    _assert_logger_inventory(origins, unreviewed)


@pytest.mark.parametrize(("source", "origins", "unreviewed"), [
    ("import logging\nlogging.getLogger('neo4j.io')", {"neo4j.io": ["fixture.py:2"]}, []),
    (
        "from logging import getLogger as lookup\nlookup(name='neo4j.session')",
        {"neo4j.session": ["fixture.py:2"]}, [],
    ),
    (
        "import logging as log\nlookup = log.getLogger\nlookup('neo4j.new')",
        {}, ["fixture.py:2: indirect logging reference log.getLogger"],
    ),
    (
        "from logging import getLogger as lookup\nregister(lookup)",
        {}, ["fixture.py:2: indirect logging reference lookup"],
    ),
    (
        "import logging\nlogging.getLogger(f'neo4j.{topic}')",
        {}, ["fixture.py:2: logging.getLogger(f'neo4j.{topic}')"],
    ),
])
def test_logging_inventory_scans_literals_and_flags_indirection(source, origins, unreviewed):
    assert _scan_logging_origins(source, "fixture.py") == (origins, unreviewed)


@pytest.fixture(params=[
    ("getLogger", "logger_names"),
    ("_getLogger", "_logger_names"),
], ids=["legacy-watcher", "current-watcher"])
def watcher_source(request):
    lookup, attribute = request.param
    import_name = "getLogger" if lookup == "getLogger" else "getLogger as _getLogger"
    return (
        f"from logging import {import_name}\n"
        "class Watcher:\n"
        "    def __init__(self, *logger_names):\n"
        "        super().__init__()\n"
        f"        self.{attribute} = logger_names\n"
        f"        self._loggers = [{lookup}(name) for name in self.{attribute}]\n"
    ), lookup


def test_logging_inventory_recognizes_reviewed_watcher(watcher_source):
    source, _ = watcher_source
    assert _scan_logging_origins(source, "debug.py") == ({}, [])


@pytest.mark.parametrize(("filename", "old", "new"), [
    ("other/debug.py", "", ""),
    ("debug.py", "def __init__", "def watch"),
    ("debug.py", "class Watcher", "class Other"),
    ("debug.py", "*logger_names", "logger_names"),
    ("debug.py", "= logger_names", "= discover_names()"),
    ("debug.py", "super().__init__()", "super().__init__(); logger_names = discover_names()"),
    ("debug.py", "self._loggers =", "self._other_loggers ="),
    ("debug.py", "for name in self.", "for name in unrelated."),
])
def test_logging_inventory_rejects_changed_watcher(watcher_source, filename, old, new):
    source, lookup = watcher_source
    assert _scan_logging_origins(source.replace(old, new), filename) == (
        {}, [f"{filename}:6: {lookup}(name)"],
    )


def test_logging_inventory_rejects_shadowed_watcher_lookup(watcher_source):
    source, lookup = watcher_source
    source = source.replace("*logger_names", f"*logger_names, {lookup}")
    assert _scan_logging_origins(source, "debug.py") == ({}, [f"debug.py:6: {lookup}(name)"])


def test_logging_inventory_flags_extra_dynamic_lookup_in_watcher(watcher_source):
    source, lookup = watcher_source
    source += f"        self._extra_logger = {lookup}(arbitrary_name)\n"
    assert _scan_logging_origins(source, "debug.py") == (
        {}, [f"debug.py:7: {lookup}(arbitrary_name)"],
    )


@pytest.fixture(params=[False, True], ids=["current-inventory", "legacy-inventory"])
def logger_inventory(request):
    origins = {name: ["fixture.py:1"] for name in database._NEO4J_LOG_ORIGINS}
    if request.param:
        del origins["neo4j.session"]
        origins["neo4j.pool"] += ["_sync/work/session.py:70", "_async/work/session.py:70"]
    return origins


def test_logging_inventory_accepts_reviewed_profiles(logger_inventory):
    _assert_logger_inventory(logger_inventory, [])


@pytest.mark.parametrize("problem", ["new origin", "missing origin", "unreviewed call"])
def test_logging_inventory_rejects_drift_in_both_profiles(logger_inventory, problem):
    unreviewed = []
    if problem == "new origin":
        logger_inventory["neo4j.new"] = ["fixture.py:2"]
    elif problem == "missing origin":
        del logger_inventory["neo4j.io"]
    else:
        unreviewed.append("debug.py:42: getLogger(dynamic_name)")
    with pytest.raises(AssertionError, match="Review Neo4j"):
        _assert_logger_inventory(logger_inventory, unreviewed)


def test_logging_inventory_requires_both_legacy_session_routes():
    origins = {name: ["fixture.py:1"] for name in database._NEO4J_LOG_ORIGINS if name != "neo4j.session"}
    origins["neo4j.pool"].append("_sync/work/session.py:70")
    with pytest.raises(AssertionError, match=r"missing legacy session routes: .*_async/work/session.py"):
        _assert_logger_inventory(origins, [])


def test_overlapping_database_logging_scopes_survive_exception(caplog):
    entered = Event()
    first_exited = Event()
    logger = logging.getLogger("neo4j.io")

    def run_overlapping_scope():
        with database._database_logging():
            entered.set()
            assert first_exited.wait(timeout=5)
            logger.error("driver-secret after first scope")
            logging.getLogger("graphrag.concurrent_test").error("unrelated event")
            logging.getLogger("neo4j.io.unverified_test").error("unverified origin is outside the guard")

    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            with pytest.raises(RuntimeError, match="first scope"):
                with database._database_logging():
                    worker = executor.submit(run_overlapping_scope)
                    assert entered.wait(timeout=5)
                    raise RuntimeError("first scope")
        finally:
            first_exited.set()
        worker.result(timeout=5)

    assert "driver-secret" not in caplog.text
    assert "unrelated event" in caplog.text
    assert "unverified origin is outside the guard" in caplog.text
    logger.error("visible after both scopes exit")
    assert "visible after both scopes exit" in caplog.text


def test_database_logging_rolls_back_partial_setup(monkeypatch):
    loggers = [logging.getLogger(name) for name in database._NEO4J_LOG_ORIGINS]
    original = [tuple(logger.filters) for logger in loggers]

    def fail_setup(_handler):
        raise RuntimeError("handler setup failed")

    with monkeypatch.context() as patch:
        patch.setattr(ingestion.logger, "addHandler", fail_setup)
        with pytest.raises(RuntimeError, match="handler setup failed"):
            with database._database_logging():
                pytest.fail("scope opened after logging setup failed")
    assert [tuple(logger.filters) for logger in loggers] == original
    with database._database_logging():
        assert all(tuple(logger.filters) != before for logger, before in zip(loggers, original))
    assert [tuple(logger.filters) for logger in loggers] == original


@pytest.mark.parametrize("fail", [False, True])
def test_cli_import_preserves_structured_ingestion_logs(monkeypatch, caplog, capsys, import_mocks, fail):
    from graphrag.synthetic_data.config import load_synthetic_data_config
    from graphrag.synthetic_data.generator import generate_initial_dataset, initial_counts

    config = load_synthetic_data_config()
    dataset = generate_initial_dataset(config)
    import_mocks.load_synthetic_data_config.return_value = config
    import_mocks.generate_initial_dataset.return_value = dataset
    import_mocks.initial_counts.return_value = initial_counts(config)
    monkeypatch.setattr(cli, "ingest_dataset", ingestion.ingest_dataset)

    def run_nodes(_session, _rows, *, batch_size, on_batch_success):
        assert batch_size == 500
        on_batch_success("Employee", 1, len(dataset.entities), 2)
        if fail:
            try:
                raise RuntimeError("raw-ingestion-secret")
            except RuntimeError as exc:
                raise ingestion.NodeBatchIngestionError("Employee", 2) from exc

    def run_relationships(_session, _rows, *, batch_size, on_batch_success):
        assert batch_size == 500
        on_batch_success("WORKS_IN", 1, len(dataset.relationships), 3)

    monkeypatch.setattr(ingestion, "_run_prepared_nodes", run_nodes)
    monkeypatch.setattr(ingestion, "_run_prepared_relationships", run_relationships)
    caplog.set_level(logging.INFO, logger="graphrag.ingestion")
    original_handlers = tuple(ingestion.logger.handlers)
    assert _run_cli(monkeypatch, "import-synthetic") == int(fail)
    assert tuple(ingestion.logger.handlers) == original_handlers
    records = [record for record in caplog.records if record.name == "graphrag.ingestion"]
    committed = [record for record in records if record.getMessage() == "Ingestion batch committed"]
    assert len(committed) == (1 if fail else 2)
    assert (committed[0].stage, committed[0].record_type, committed[0].batch_number) == ("nodes", "Employee", 1)
    assert (committed[0].processed_count, committed[0].created_count) == (len(dataset.entities), 2)
    failures = [record for record in records if record.levelno == logging.ERROR]
    captured = capsys.readouterr()
    if fail:
        failure, = failures
        assert (failure.failure_category, failure.commit_outcome) == ("database", "unknown")
        assert failure.confirmed_nodes_processed == len(dataset.entities)
        assert failure.confirmed_nodes_created == 2
        assert failure.exc_info is None
        assert captured.out == ""
    else:
        assert failures == []
        assert captured.err == ""
    assert all("raw-ingestion-secret" not in str(record.__dict__) for record in records)
    assert "raw-ingestion-secret" not in captured.err


def test_import_keeps_unconfigured_stderr_diagnostic(monkeypatch, capsys, import_mocks):
    # Disconnect pytest's configured root handlers to exercise lastResort.
    monkeypatch.setattr(ingestion.logger, "propagate", False)
    fallback = logging.StreamHandler(sys.stderr)
    monkeypatch.setattr(logging, "lastResort", fallback)
    error = cli.DatasetIngestionError(
        stage="preflight", failure_category="validation", confirmed=cli.IngestionSummary(),
    )

    def fail_ingestion(*args, **kwargs):
        ingestion._log_failure(error)
        raise error

    import_mocks.ingest_dataset.side_effect = fail_ingestion
    assert _run_cli(monkeypatch, "import-synthetic") == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"{error}\nNo dataset batches ran.\n"
