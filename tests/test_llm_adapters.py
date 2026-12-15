"""Exercise both official SDKs at the HTTP boundary without network access."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import gzip
from importlib import import_module
from importlib.util import find_spec
import json
import logging
import subprocess
import sys
from threading import Event
import warnings

from pydantic import SecretStr
import pytest

from graphrag.config import LLMSettings
from graphrag.identity import local_context
from graphrag import chatbot, retrieval_models as rm
from graphrag.llm import _transport, open_provider
from graphrag.llm.contracts import MAX_REQUEST_BYTES, ProviderError, ToolResult, ToolSpec

RETRIEVE = ToolSpec("get_employee_skills", "Return recorded skills.", {
    "type": "object",
    "properties": {"reference": {"type": "string"}},
    "required": ["reference"],
    "additionalProperties": False,
})
SUBMIT = ToolSpec("submit_answer", "Submit an answer.", {
    "type": "object",
    "properties": {"status": {"type": "string"}},
    "required": ["status"],
    "additionalProperties": False,
})
NESTED = ToolSpec(RETRIEVE.name, RETRIEVE.description, {
    "type": "object",
    "properties": {
        "reference": {"type": "string"},
        "metadata": {
            "type": "object",
            "properties": {"labels": {"type": "array", "items": {"type": "string"}}},
            "required": ["labels"],
            "additionalProperties": False,
        },
    },
    "required": ["reference", "metadata"],
    "additionalProperties": False,
})
NUMERIC_LIST = ToolSpec(RETRIEVE.name, RETRIEVE.description, {
    "type": "object",
    "properties": {"nested": {"type": "array", "items": {
        "type": "object", "properties": {"amount": {"type": "number"}},
        "required": ["amount"], "additionalProperties": False,
    }}},
    "required": ["nested"],
    "additionalProperties": False,
})


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    httpx = pytest.importorskip("httpx")
    config = tmp_path / "config.yml"
    dotenv = tmp_path / "providers.env"
    config.write_text("{}\n", encoding="utf-8")
    for field in ("LLM_PROVIDER", "LLM_MODEL", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(field, raising=False)
        monkeypatch.delenv(field.lower(), raising=False)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://wrong.example/v1")
    monkeypatch.delenv("OPENAI_LOG", raising=False)
    monkeypatch.setenv("OPENAI_PROJECT_ID", "ambient-project")
    monkeypatch.setenv("OPENAI_ORG_ID", "ambient-org")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.setenv("GOOGLE_GENAI_CLIENT_MODE", "record")
    monkeypatch.setenv("HTTPS_PROXY", "http://wrong.example")

    def create(provider, handler, *, model=None, transport=None):
        if provider == "gemini":
            pytest.importorskip("google.genai")
        else:
            pytest.importorskip("openai")
        dotenv.write_text(
            f"LLM_PROVIDER={provider}\nGEMINI_API_KEY=fake-gemini\n"
            "OPENAI_API_KEY=fake-openai\n" + (f"LLM_MODEL={model}\n" if model else ""),
            encoding="utf-8",
        )
        return open_provider(
            live=True, allow_paid=provider == "openai", config_path=config,
            confirm_gemini_free_tier=provider == "gemini",
            env_file=dotenv,
            transport=httpx.MockTransport(handler) if transport is None else transport,
        )

    return httpx, create


def test_gemini_startup_hides_invalid_http_client_setting(adapter, monkeypatch, caplog):
    _, create = adapter
    marker = "private-client-marker"
    monkeypatch.setenv("GOOGLE_GENAI_HTTP_CLIENT", marker)
    with caplog.at_level(logging.WARNING), create("gemini", lambda _: pytest.fail("unexpected request")):
        pass
    assert marker not in caplog.text


@pytest.mark.parametrize("provider,sdk,origin", [
    ("openai", "openai", "openai._client"),
    ("gemini", "google.genai", "google_genai._api_client"),
])
def test_interrupted_sdk_initialization_closes_transport_and_restores_logging(
    adapter, monkeypatch, caplog, provider, sdk, origin,
):
    httpx, create = adapter
    pytest.importorskip(sdk)
    module = import_module(f"graphrag.llm.{provider}")
    logger = logging.getLogger(origin)
    closed = []

    class Transport(httpx.MockTransport):
        def close(self):
            closed.append(True)
            super().close()

    def interrupt(**_):
        logger.warning("private-init-marker")
        raise KeyboardInterrupt

    if provider == "openai":
        monkeypatch.setattr(module, "OpenAI", interrupt)
    else:
        monkeypatch.setattr(module.genai, "Client", interrupt)
    transport = Transport(lambda _: pytest.fail("unexpected request"))
    with caplog.at_level(logging.WARNING, logger=origin):
        with pytest.raises(KeyboardInterrupt), create(provider, None, transport=transport):
            pytest.fail("interrupted provider was opened")
        logger.warning("outside-init-marker")
    assert closed == [True]
    assert "private-init-marker" not in caplog.text
    assert "outside-init-marker" in caplog.text


def _gemini_part(name=RETRIEVE.name, call_id="call-1", args=None):
    function_call = {"name": name, "args": args if args is not None else {"reference": "EMP-1"}}
    if call_id is not None:
        function_call["id"] = call_id
    return {"functionCall": function_call, "thoughtSignature": "c2lnbmF0dXJl"}


def _gemini_reply(*parts, reason="STOP"):
    return {
        "candidates": [{"content": {"role": "model", "parts": list(parts)}, "finishReason": reason}],
        "usageMetadata": {"promptTokenCount": 17, "candidatesTokenCount": 8},
    }


def _openai_call(name=RETRIEVE.name, call_id="call-1", args='{"reference":"EMP-1"}'):
    return {
        "type": "function_call", "name": name, "call_id": call_id,
        "id": f"fc_{call_id}", "status": "completed", "arguments": args,
    }


def _openai_reply(*output, status="completed", incomplete_details=None):
    return {
        "id": "resp_mock", "object": "response", "created_at": 1.0,
        "model": "gpt-5.4-mini", "status": status, "output": list(output),
        "incomplete_details": incomplete_details,
        "usage": {"input_tokens": 17, "output_tokens": 8, "total_tokens": 25,
                  "input_tokens_details": {"cached_tokens": 0},
                  "output_tokens_details": {"reasoning_tokens": 0}},
    }


@pytest.mark.parametrize(("provider", "native_id"), [("openai", "read"), ("gemini", "read"), ("gemini", None)])
@pytest.mark.parametrize("mode", ["normal", "database_recovery", "database_recovery_oversized"])
def test_chat_delivers_first_rows_during_native_terminal_request(adapter, monkeypatch, provider, native_id, mode):
    httpx, create = adapter
    database_recovery = mode != "normal"
    name = "get_employee_skills"
    identity = rm.EntityIdentity("Employee", "EMP-000001")
    employee = rm.EmployeeSummary(identity.business_id, "Ada", "Ng", "Engineer")
    candidate = rm.EntityCandidate(identity, employee, rm.EntityMatchBasis.EXACT_ID)
    monkeypatch.setattr(chatbot.graph, "resolve_entity", lambda *a, **k: rm.EntityResolutionResult(
        rm.EntityResolutionStatus.FOUND, (candidate,),
    ))
    label, _, description = chatbot.tools._RETRIEVAL[name]
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, name, (label, lambda *a: rm.EmployeeSkillsResult(
        rm.LookupStatus.FOUND, employee,
    ), description))
    failed_name = "get_employee_projects"
    failed_id = "failed" if native_id is not None else None
    reads = []
    if database_recovery:
        def fail(*args):
            reads.append(failed_name)
            raise chatbot.graph.RetrievalError(
                "Private database error", category=chatbot.graph.RetrievalErrorCategory.RECOVERABLE_READ,
            )

        label, _, description = chatbot.tools._RETRIEVAL[failed_name]
        monkeypatch.setitem(chatbot.tools._RETRIEVAL, failed_name, (label, fail, description))
    reasoning = {"type": "reasoning", "id": "rs_mock", "summary": [], "encrypted_content": "opaque"}
    arguments = {"reference_kind": "id", "reference": identity.business_id}
    first_part = (_openai_call(name, native_id, json.dumps(arguments)) if provider == "openai"
                  else _gemini_part(name, native_id, arguments))
    requests = []
    references = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            declarations = body["tools"] if provider == "openai" else body["tools"][0]["functionDeclarations"]
            expected = {name, "submit_answer"}
            if database_recovery:
                expected.add(failed_name)
            assert {tool["name"] for tool in declarations} == expected
            envelope = (_openai_reply(reasoning, first_part) if provider == "openai" else _gemini_reply(first_part))
            return httpx.Response(200, json=envelope)
        if provider == "openai":
            assert body["input"][1:3] == [reasoning, first_part]
            output = body["input"][-1]
            payload = json.loads(output["output"])
            choice = body["tool_choice"]
            allowed = [choice["name"]] if isinstance(choice, dict) else []
        else:
            assert body["contents"][1]["parts"] == [first_part]
            output = body["contents"][-1]["parts"][0]["functionResponse"]
            payload = output["response"]["output"]
            allowed = body["toolConfig"]["functionCallingConfig"]["allowedFunctionNames"]

        if database_recovery and len(requests) == 3:
            assert output.get("call_id" if provider == "openai" else "id") == failed_id
            if provider == "gemini":
                assert output["name"] == failed_name
            assert payload == {"status": "retrieval_failed"}
            assert "Private database error" not in request.content.decode()
        else:
            assert output.get("call_id" if provider == "openai" else "id") == native_id
            if provider == "gemini":
                assert output["name"] == name
            references.append(payload["records"][0]["evidence_ref"])
            if database_recovery:
                if mode == "database_recovery_oversized":
                    monkeypatch.setattr(_transport, "MAX_REQUEST_BYTES", 1)
                envelope = (_openai_reply(_openai_call(failed_name, failed_id, json.dumps(arguments)))
                            if provider == "openai" else _gemini_reply(_gemini_part(failed_name, failed_id, arguments)))
                return httpx.Response(200, json=envelope)
        assert allowed == ["submit_answer"]
        terminal = {"status": "answered", "excerpt_refs": [], "statements": [{
            "text": "Ada is recorded as an Engineer.", "evidence_refs": references,
        }]}
        if database_recovery:
            terminal = {"status": "answered", "excerpt_refs": references, "statements": []}
        envelope = (_openai_reply(_openai_call("submit_answer", "last", json.dumps(terminal)))
                    if provider == "openai" else _gemini_reply(_gemini_part("submit_answer", "last", terminal)))
        return httpx.Response(200, json=envelope)

    with create(provider, handler) as client:
        chat = chatbot.Chat(client, nullcontext, context_factory=local_context, max_requests=3 if database_recovery else 2)
        question = "Skills and projects for EMP-000001?" if database_recovery else "Skills of EMP-000001?"
        if mode == "database_recovery_oversized":
            with pytest.raises(chatbot.ChatError, match="serialized request size limit"):
                chat.ask(question, lambda _: pytest.fail("Unexpected prompt"))
            assert chat.focus == () and len(requests) == 2 and reads == [failed_name]
            assert chat.remaining_requests == 0
            return
        output = chat.ask(question, lambda _: pytest.fail("Unexpected prompt"))
    if database_recovery:
        assert output.splitlines() == [
            "Partial answer",
            f"- No skills recorded for Employee {identity.business_id}. [{references[0]}]",
            "A database read failed, so some requested information is unavailable.",
        ]
        assert chat.focus == () and len(requests) == 3 and reads == [failed_name]
    else:
        assert output.splitlines() == [
            f"Employee ({identity.business_id})",
            f"- No skills recorded. [{references[0]}]",
        ]
        assert chat.focus == (identity,) and len(requests) == 2


@pytest.mark.parametrize(("provider", "sdk", "class_name", "model"), [
    ("gemini", "google.genai", "_GeminiProvider", "gemini-3.8-flash"),
    ("openai", "openai", "_OpenAIProvider", "gpt-5.4-mini"),
])
@pytest.mark.parametrize("authorization", [{}, {"_authorization": object()}])
def test_direct_provider_construction_requires_factory(
    adapter, monkeypatch, provider, sdk, class_name, model, authorization,
):
    httpx, _ = adapter
    pytest.importorskip(sdk)
    module = import_module(f"graphrag.llm.{provider}")
    constructor = getattr(module, class_name)
    settings = LLMSettings(provider, model, SecretStr("fake-direct"))
    transport = httpx.MockTransport(lambda _: pytest.fail("Unauthorized request reached transport."))

    def unexpected_client(*_args, **_kwargs):
        pytest.fail("Unauthorized provider allocated a client.")

    monkeypatch.setattr(module, "provider_http_client", unexpected_client)
    with pytest.raises(ProviderError, match="configuration"):
        constructor(settings, transport, **authorization)


@pytest.mark.parametrize("configured_root", [False, True])
@pytest.mark.parametrize("mode", ["unset", "debug", "info", "preimported"])
def test_openai_factory_preserves_logging_in_fresh_process(configured_root, mode):
    pytest.importorskip("httpx")
    # Check availability without importing a package that can configure logging.
    if find_spec("openai") is None:
        pytest.skip("OpenAI SDK unavailable")
    script = """
import logging
import os
import sys
from unittest.mock import patch

import httpx
from pydantic import SecretStr
from graphrag.chatbot import provider_diagnostic
from graphrag.config import LLMSettings
from graphrag.llm import open_provider
from graphrag.llm.contracts import ProviderError

mode, configured = sys.argv[1:]
os.environ.pop("OPENAI_LOG", None)
assert "openai" not in sys.modules
if mode == "preimported":
    import openai
if mode != "unset":
    os.environ["OPENAI_LOG"] = "debug" if mode == "preimported" else mode
root = logging.getLogger()
if configured == "True":
    root.addHandler(logging.NullHandler())
    root.setLevel(logging.WARNING)

def logging_state():
    return tuple(root.handlers), root.level, tuple(
        logging.getLogger(name).level for name in ("openai", "httpx")
    )

def unexpected_request(_request):
    raise AssertionError("Construction made an HTTP request.")

before = logging_state()
settings = LLMSettings("openai", "gpt-5.4-mini", SecretStr("fake-logging-test"))
with patch("graphrag.llm.load_llm_settings", return_value=settings):
    try:
        with open_provider(live=True, allow_paid=True,
                           transport=httpx.MockTransport(unexpected_request)):
            assert mode in ("unset", "preimported")
            assert logging_state() == before
    except ProviderError as error:
        assert mode in ("debug", "info")
        assert error.category == "openai_logging"
        assert "Clear OPENAI_LOG" in str(error)
        assert provider_diagnostic(error) == "Clear OPENAI_LOG before opening the OpenAI provider."
        assert "openai" not in sys.modules
    else:
        assert "openai" in sys.modules
assert logging_state() == before
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", script, mode, str(configured_root)],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("log_threads", [True, False])
def test_openai_sdk_debug_logs_hide_question_and_graph_evidence(adapter, caplog, monkeypatch, log_threads):
    httpx, create = adapter
    monkeypatch.setattr(logging, "logThreads", log_threads)
    logger = logging.getLogger("openai._base_client")
    question = "synthetic-private-question-marker"
    graph_fact = "synthetic-private-graph-marker"
    replies = iter((
        _openai_reply(_openai_call()),
        _openai_reply(_openai_call(SUBMIT.name, "last", '{"status":"answered"}')),
    ))
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=next(replies))

    with caplog.at_level(logging.DEBUG, logger=logger.name), create("openai", handler) as provider:
        logger.debug("embedding-application-log-before")
        exchange = provider.open_exchange("Policy", question)
        first = exchange.step((RETRIEVE, SUBMIT)).call
        final = exchange.step(
            (SUBMIT,), ToolResult(first.id, first.name, {"facts": [graph_fact]}),
        )
        logger.debug("embedding-application-log-after")

    assert final.call.arguments == {"status": "answered"}
    assert len(requests) == 2
    assert question in json.dumps(requests[0]["input"])
    assert graph_fact in json.dumps(requests[1]["input"])
    assert question not in caplog.text
    assert graph_fact not in caplog.text
    records = [record for record in caplog.records if record.name == logger.name]
    assert [record.getMessage() for record in records] == [
        "embedding-application-log-before",
        "embedding-application-log-after",
    ]
    assert all((record.thread is not None) == log_threads for record in records)


def test_sdk_log_filter_is_thread_local_and_restored_after_overlapping_scopes(caplog, monkeypatch):
    monkeypatch.setattr(logging, "logThreads", False)
    logger = logging.getLogger("openai._base_client")
    original_filters = tuple(logger.filters)

    def log_on_other_thread(active_filters):
        with _transport.quiet_sdk_logs():
            assert tuple(logger.filters) == active_filters
            logger.debug("worker-provider-log")
        logger.debug("worker-application-log")

    with caplog.at_level(logging.DEBUG, logger=logger.name), ThreadPoolExecutor(max_workers=1) as pool:
        with _transport.quiet_sdk_logs():
            active_filters = tuple(logger.filters)
            assert len(active_filters) == len(original_filters) + 1
            pool.submit(log_on_other_thread, active_filters).result(timeout=5)
            assert tuple(logger.filters) == active_filters

            with pytest.raises(RuntimeError, match="nested failure"):
                with _transport.quiet_sdk_logs():
                    logger.debug("nested-provider-log")
                    raise RuntimeError("nested failure")

            logger.debug("outer-provider-log")

        logger.debug("main-application-log")

    assert tuple(logger.filters) == original_filters
    assert [record.getMessage() for record in caplog.records if record.name == logger.name] == [
        "worker-application-log",
        "main-application-log",
    ]


@pytest.mark.parametrize("provider", ["gemini", "openai"])
@pytest.mark.parametrize(("timeout", "expected"), [(2.5, 2.5), (30, 15.0), (10**1000, 15.0)],
                         ids=["within-cap", "above-cap", "above-float-range"])
def test_provider_passes_bounded_http_phase_timeouts(adapter, provider, timeout, expected):
    httpx, create = adapter
    reply = _gemini_reply(_gemini_part()) if provider == "gemini" else _openai_reply(_openai_call())

    def handler(request):
        assert request.extensions["timeout"] == dict.fromkeys(("connect", "read", "write", "pool"), expected)
        return httpx.Response(200, json=reply)

    with create(provider, handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        assert exchange.step((RETRIEVE,), timeout=timeout).call.name == RETRIEVE.name


@pytest.mark.parametrize("provider", ["gemini", "openai"])
@pytest.mark.parametrize("timeout", [True, "2", 0, -1, float("inf"), float("nan")])
def test_invalid_timeout_is_sanitized_before_transport(adapter, provider, timeout):
    _, create = adapter
    with create(provider, lambda _: pytest.fail("Invalid timeout reached transport.")) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        with pytest.raises(ProviderError, match=r"^Model request failed \(timeout\)\.$"):
            exchange.step((RETRIEVE,), timeout=timeout)
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((RETRIEVE,))


def test_gemini_timeout_has_one_millisecond_minimum(adapter):
    httpx, create = adapter

    def handler(request):
        assert request.extensions["timeout"] == dict.fromkeys(("connect", "read", "write", "pool"), 0.001)
        return httpx.Response(200, json=_gemini_reply(_gemini_part()))

    with create("gemini", handler) as client:
        assert client.open_exchange("Policy", "Synthetic question").step(
            (RETRIEVE,), timeout=0.0001
        ).call.id == "call-1"


@pytest.mark.parametrize(("explicit_nulls", "payload"), [
    pytest.param(False, {"facts": ["E1"]}, id="ordinary"),
    pytest.param(True, {"facts": ["E1"]}, id="ordinary-with-null-call-fields"),
    pytest.param(False, {}, id="empty"),
    pytest.param(False, {"output": ["E1"], "count": 1}, id="output-field"),
    pytest.param(False, {"error": "recorded error", "count": 1}, id="error-field"),
    pytest.param(False, {"output": {"nested": [None, False]}, "error": None, "count": 1}, id="both-fields"),
])
def test_gemini_transport_replays_original_parts_and_pairs_result(adapter, explicit_nulls, payload):
    httpx, create = adapter
    initial = _gemini_part()
    initial["partMetadata"] = {"labels": ["mock"], "score": 0.5}
    received = initial
    if explicit_nulls:
        received = {
            **initial,
            "functionCall": {**initial["functionCall"], "partialArgs": None, "willContinue": None},
        }
    thought = {"text": "Mock thought summary", "thought": True}
    signed_empty_text = {"text": "", "thought": False, "thoughtSignature": "c2lnbmF0dXJl"}
    replies = iter([
        _gemini_reply(thought, signed_empty_text, received),
        _gemini_reply(_gemini_part(SUBMIT.name, "last", {"status": "answered"})),
    ])
    requests = []
    expected_payload = json.loads(json.dumps(payload))

    def handler(request):
        assert str(request.url) == "https://generativelanguage.googleapis.com/v1/models/gemini-3.8-flash:generateContent"
        assert request.headers["x-goog-api-key"] == "fake-gemini"
        assert request.extensions["timeout"]["read"] == 2.0
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=next(replies))

    with create("gemini", handler) as provider:
        exchange = provider.open_exchange("Policy", "Synthetic question")
        step = exchange.step((RETRIEVE, SUBMIT), timeout=2)
        assert (step.call.id, step.input_tokens, step.output_tokens) == ("call-1", 17, 8)
        final = exchange.step((SUBMIT,), ToolResult("call-1", RETRIEVE.name, payload), timeout=2)
        assert final.call.arguments == {"status": "answered"}
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((SUBMIT,))

    assert len(requests) == 2
    expected_instruction = (
        "Policy\n\nMake exactly one tool call per response. "
        "If another call is needed, wait for the current tool result before making it."
    )
    for request in requests:
        assert [part["text"] for part in request["systemInstruction"]["parts"]] == [expected_instruction]
    assert requests[0]["generationConfig"]["maxOutputTokens"] == 1536
    assert requests[0]["generationConfig"]["thinkingConfig"] == {"thinking_level": "LOW"}
    assert requests[1]["contents"][1]["parts"] == [thought, signed_empty_text, initial]
    assert payload == expected_payload
    assert requests[1]["contents"][2]["parts"] == [{
        "functionResponse": {"id": "call-1", "name": RETRIEVE.name, "response": {"output": expected_payload}}
    }]
    assert requests[1]["toolConfig"]["functionCallingConfig"] == {
        "mode": "ANY", "allowedFunctionNames": [SUBMIT.name]
    }


@pytest.mark.parametrize("include_item_id", [False, True])
def test_openai_transport_replays_reasoning_and_pairs_result(adapter, include_item_id):
    httpx, create = adapter
    reasoning = {"type": "reasoning", "id": "rs_mock", "summary": [], "encrypted_content": "opaque"}
    call = _openai_call()
    if not include_item_id:
        del call["id"]
    replies = iter([
        _openai_reply(reasoning, call),
        _openai_reply(_openai_call(SUBMIT.name, "last", '{"status":"answered"}')),
    ])
    requests = []

    def handler(request):
        assert str(request.url) == "https://api.openai.com/v1/responses"
        assert request.headers["authorization"] == "Bearer fake-openai"
        assert "OpenAI-Project" not in request.headers
        assert "OpenAI-Organization" not in request.headers
        assert request.extensions["timeout"]["read"] == 3.0
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=next(replies))

    with create("openai", handler) as provider:
        exchange = provider.open_exchange("Policy", "Synthetic question")
        assert exchange.step((RETRIEVE, SUBMIT), timeout=3).call.id == "call-1"
        final = exchange.step((SUBMIT,), ToolResult("call-1", RETRIEVE.name, {"facts": ["E1"]}), timeout=3)
        assert final.call.arguments == {"status": "answered"}
    assert len(requests) == 2
    first, second = requests
    assert first["model"] == "gpt-5.4-mini"
    assert first["store"] is first["parallel_tool_calls"] is False
    assert first["max_output_tokens"] == 1536
    assert first["tool_choice"] == "required"
    assert first["tools"][0]["strict"] is True
    assert first["include"] == ["reasoning.encrypted_content"]
    assert second["input"][1:3] == [reasoning, call]
    assert second["input"][3] == {
        "type": "function_call_output", "call_id": "call-1", "output": '{"facts":["E1"]}'
    }
    assert second["tool_choice"] == {"type": "function", "name": SUBMIT.name}


def test_openai_projects_nested_output_items_to_replay_input_fields(adapter):
    httpx, create = adapter
    citation = {"type": "url_citation", "start_index": 0, "end_index": 1,
                "title": "Mock", "url": "https://example.invalid"}
    text = {"type": "output_text", "text": "Mock", "annotations": [citation]}
    message = {"type": "message", "id": "msg_mock", "role": "assistant", "status": "completed",
               "phase": "commentary", "content": [text]}
    summary = {"type": "summary_text", "text": "Mock summary"}
    thought = {"type": "reasoning_text", "text": "Mock reasoning"}
    reasoning = {"type": "reasoning", "id": "rs_mock", "summary": [summary],
                 "content": [thought], "encrypted_content": "opaque/+=123", "status": "completed"}
    call = {**_openai_call(), "namespace": "mock"}
    extra = {"response_only": "marker"}
    reply = _openai_reply(
        {**reasoning, **extra, "summary": [{**summary, **extra}], "content": [{**thought, **extra}]},
        {**message, **extra, "content": [{**text, **extra, "annotations": [{**citation, **extra}]}]},
        {**call, **extra},
    )
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(200, json=reply)
        return httpx.Response(200, json=_openai_reply(_openai_call(SUBMIT.name, "last", '{"status":"answered"}')))

    with create("openai", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        step = exchange.step((RETRIEVE,))
        exchange.step((SUBMIT,), ToolResult(step.call.id, step.call.name, {"facts": ["E1"]}))
    assert len(requests) == 2
    assert requests[0]["store"] is False
    assert requests[0]["include"] == ["reasoning.encrypted_content"]
    assert requests[1]["input"][1:] == [reasoning, message, call, {
        "type": "function_call_output", "call_id": "call-1", "output": '{"facts":["E1"]}',
    }]


@pytest.mark.parametrize("fields", [
    {"partialArgs": [{"jsonPath": "$.reference", "stringValue": "EMP-1"}]},
    {"partialArgs": []},
    {"willContinue": True},
    {"willContinue": False},
])
def test_gemini_rejects_partial_call_before_exposing_it(adapter, fields):
    httpx, create = adapter
    part = _gemini_part()
    part["functionCall"].update(fields)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=_gemini_reply(part))

    with create("gemini", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((RETRIEVE,))
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((SUBMIT,), ToolResult("call-1", RETRIEVE.name, {}))
    assert len(requests) == 1


@pytest.mark.parametrize("replay_item", [
    {"type": "reasoning", "summary": []},
    {"type": "reasoning", "id": None, "summary": []},
    {"type": "reasoning", "id": 123, "summary": []},
    {"type": "reasoning", "id": " ", "summary": []},
    {"type": "reasoning", "id": "rs_mock"},
    {"type": "reasoning", "id": "rs_mock", "summary": [{"type": "summary_text"}]},
    {"type": "reasoning", "id": "rs_mock", "summary": {}},
    {"type": "reasoning", "id": "rs_mock", "summary": ""},
    {"type": "message", "role": "assistant", "status": "completed", "content": [
        {"type": "output_text", "text": "Mock output", "annotations": []},
    ]},
])
def test_openai_rejects_malformed_replay_item_before_exposing_call(adapter, replay_item):
    httpx, create = adapter
    if replay_item["type"] == "reasoning":
        replay_item = {**replay_item, "encrypted_content": "opaque"}
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=_openai_reply(replay_item, _openai_call()))

    with create("openai", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((RETRIEVE,))
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((SUBMIT,), ToolResult("call-1", RETRIEVE.name, {}))
    assert len(requests) == 1


@pytest.mark.parametrize("encrypted_fields", [
    {}, {"encrypted_content": None}, {"encrypted_content": ""},
    {"encrypted_content": " \t"}, {"encrypted_content": 123},
])
def test_openai_rejects_non_replayable_reasoning_before_exposing_call(adapter, encrypted_fields):
    httpx, create = adapter
    valid_reasoning = {"id": "rs_valid", "type": "reasoning", "summary": [], "encrypted_content": "opaque"}
    other_reasoning = {"id": "rs_invalid", "type": "reasoning", "summary": [], **encrypted_fields}
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=_openai_reply(valid_reasoning, other_reasoning, _openai_call()))

    with create("openai", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((RETRIEVE, SUBMIT))
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((SUBMIT,), ToolResult("call-1", RETRIEVE.name, {}))
    assert len(requests) == 1


def test_openai_terminal_answer_accepts_reasoning_without_encrypted_content(adapter):
    httpx, create = adapter
    reasoning = {"id": "rs_mock", "type": "reasoning", "summary": []}
    call = _openai_call(SUBMIT.name, "last", '{"status":"answered"}')
    with create("openai", lambda _: httpx.Response(200, json=_openai_reply(reasoning, call))) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        assert exchange.step((RETRIEVE, SUBMIT)).call.name == SUBMIT.name
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((SUBMIT,))


@pytest.mark.parametrize(("error_body", "category"), [
    ({"code": "rate_limit_exceeded"}, "quota"),
    ({"code": "invalid_prompt"}, "model_or_configuration"),
    ({"code": "vector_store_timeout"}, "timeout"),
    ({"code": "server_error"}, "service"),
    ({"code": "new-unrecognized-code"}, "service"),
    ({"code": ["unusable-code"]}, "service"),
    ({}, "service"),
    (None, "service"),
])
def test_openai_classifies_failed_response_codes(adapter, error_body, category, caplog):
    httpx, create = adapter
    provider_message = "private-failed-response"
    if error_body is not None:
        error_body = {**error_body, "message": provider_message}
    body = {**_openai_reply(status="failed"), "error": error_body}
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=body)

    with caplog.at_level("DEBUG"), create("openai", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        with pytest.raises(ProviderError) as error:
            exchange.step((RETRIEVE,))
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((RETRIEVE,))
    assert error.value.category == category
    assert len(requests) == 1
    for marker in (provider_message, "fake-openai"):
        assert marker not in str(error.value)
        assert marker not in caplog.text


@pytest.mark.parametrize("status", ["in_progress", "incomplete"])
@pytest.mark.parametrize("item_type", ["message", "reasoning", "function_call"])
def test_openai_rejects_unfinished_items_in_completed_response(adapter, status, item_type):
    httpx, create = adapter
    call = _openai_call()
    extra_items = {
        "message": {"type": "message", "id": "msg_mock", "role": "assistant", "content": []},
        "reasoning": {"type": "reasoning", "id": "rs_mock", "summary": [], "encrypted_content": "opaque"},
    }
    output = [{**call, "status": status}] if item_type == "function_call" else [
        {**extra_items[item_type], "status": status}, call
    ]
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=_openai_reply(*output))

    with create("openai", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((RETRIEVE,))
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((RETRIEVE,))
    assert len(requests) == 1


@pytest.mark.parametrize(("marker", "replacement"), [
    ('"status": "completed", "output":', '"status":"incomplete","status":"completed","output":'),
    ('"name": "get_employee_skills"', '"name":"private-tool-marker","name":"get_employee_skills"'),
    ('"object": "response"', '"object": "private-object-marker"'),
    ('"incomplete_details": null', '"incomplete_details":{"reason":"content_filter"}'),
    ('"incomplete_details": null', '"error":{"code":"server_error","message":"private-error-marker"}'),
    ('"object": "response"', '"object": }invalid'),
])
def test_openai_rejects_invalid_response_envelope_before_exposing_call(adapter, marker, replacement, caplog):
    httpx, create = adapter
    body = json.dumps(_openai_reply(_openai_call()))
    assert marker in body
    body = body.replace(marker, replacement, 1)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=body, headers={"content-type": "application/json"})

    with create("openai", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        with pytest.raises(ProviderError, match="protocol") as error:
            exchange.step((RETRIEVE,))
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((RETRIEVE,))
    assert len(requests) == 1
    for private in ("private-tool-marker", "private-object-marker", "private-error-marker"):
        assert private not in str(error.value)
        assert private not in caplog.text


@pytest.mark.parametrize("warning_policy", ["default", "error"])
@pytest.mark.parametrize("enum_field", ["finishReason", "blockReason"])
def test_gemini_unknown_enum_warning_is_sanitized(adapter, warning_policy, enum_field, caplog):
    httpx, create = adapter
    marker = "private-enum-marker"
    reply = _gemini_reply(_gemini_part(), reason=marker if enum_field == "finishReason" else "STOP")
    if enum_field == "blockReason":
        reply["promptFeedback"] = {"blockReason": marker}
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=reply)

    with warnings.catch_warnings(record=True) as captured, create("gemini", handler) as client:
        warnings.simplefilter(warning_policy)
        original_filters = warnings.filters.copy()
        exchange = client.open_exchange("Policy", "Synthetic question")
        with pytest.raises(ProviderError, match="protocol") as error:
            exchange.step((RETRIEVE,))
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((RETRIEVE,))
        assert warnings.filters == original_filters
    assert len(requests) == 1
    assert not captured
    assert marker not in str(error.value)
    assert marker not in caplog.text
    assert error.value.__suppress_context__


@pytest.mark.parametrize("warning_policy", ["default", "error"])
def test_gemini_preserves_unrelated_warning_policy(adapter, warning_policy):
    httpx, create = adapter
    message = "Synthetic warning is not a valid FinishReason"

    def handler(_request):
        warnings.warn(message, UserWarning)
        return httpx.Response(200, json=_gemini_reply(_gemini_part()))

    with warnings.catch_warnings(record=True) as captured, create("gemini", handler) as client:
        warnings.simplefilter(warning_policy)
        exchange = client.open_exchange("Policy", "Synthetic question")
        if warning_policy == "error":
            with pytest.raises(UserWarning, match=message):
                exchange.step((RETRIEVE,))
            assert not captured
        else:
            assert exchange.step((RETRIEVE,)).call.name == RETRIEVE.name
            assert [str(warning.message) for warning in captured] == [message]


def test_gemini_overlapping_exchanges_leave_warning_filters_unchanged(adapter):
    httpx, create = adapter
    entered = [Event(), Event()]
    release = [Event(), Event()]
    marker = "private-overlap-enum"
    requests = []

    def handler(index):
        def respond(request):
            requests.append(request)
            entered[index].set()
            assert release[index].wait(5)
            return httpx.Response(200, json=_gemini_reply(_gemini_part(), reason=marker))
        return respond

    def step(client):
        exchange = client.open_exchange("Policy", "Synthetic question")
        with pytest.raises(ProviderError, match="protocol") as error:
            exchange.step((RETRIEVE,))
        assert marker not in str(error.value)

    with (
        warnings.catch_warnings(record=True) as captured,
        create("gemini", handler(0)) as first,
        create("gemini", handler(1)) as second,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        warnings.simplefilter("always")
        original_filters = warnings.filters.copy()
        try:
            first_step = pool.submit(step, first)
            assert entered[0].wait(5)
            second_step = pool.submit(step, second)
            assert entered[1].wait(5)
            assert warnings.filters == original_filters
            release[0].set()
            first_step.result(timeout=5)
            assert warnings.filters == original_filters
            release[1].set()
            second_step.result(timeout=5)
        finally:
            release[0].set()
            release[1].set()
        assert warnings.filters == original_filters
    assert not captured
    assert len(requests) == 2


def test_gemini_ignores_unknown_enums_in_unused_response_metadata(adapter):
    httpx, create = adapter
    reply = _gemini_reply(_gemini_part())
    reply["candidates"][0]["safetyRatings"] = [{"category": "UNRECOGNIZED_CATEGORY"}]
    reply["usageMetadata"]["promptTokensDetails"] = [{"modality": "UNRECOGNIZED_MODALITY"}]
    with warnings.catch_warnings(record=True) as captured, create(
        "gemini", lambda _: httpx.Response(200, json=reply),
    ) as client:
        warnings.simplefilter("error")
        step = client.open_exchange("Policy", "Synthetic question").step((RETRIEVE,))
        assert step.call.id == "call-1"
        assert (step.input_tokens, step.output_tokens) == (17, 8)
    assert not captured


@pytest.mark.parametrize("body", [
    b"{invalid",
    b"[]",
    b'{"candidates":[{"finishReason":"STOP","content":{"role":"model","parts":[42]}}]}',
    b'{"candidates":[{"finishReason":"STOP","content":{"role":"model","parts":[{"mediaResolution":"NEW_VALUE"}]}}]}',
])
def test_gemini_rejects_malformed_raw_response(adapter, body):
    httpx, create = adapter
    with warnings.catch_warnings(record=True) as captured, create(
        "gemini", lambda _: httpx.Response(200, content=body, headers={"content-type": "application/json"}),
    ) as client:
        warnings.simplefilter("error")
        with pytest.raises(ProviderError, match="protocol"):
            client.open_exchange("Policy", "Synthetic question").step((RETRIEVE,))
    assert not captured


@pytest.mark.parametrize("compressed", [False, True])
def test_gemini_rejects_invalid_utf8_before_sdk_decoding(adapter, compressed):
    httpx, create = adapter
    body = json.dumps(_gemini_reply(_gemini_part())).encode("utf-8").replace(b"EMP-1", b"EMP-\xff")
    headers = {"content-type": "application/json"}
    if compressed:
        body = gzip.compress(body)
        headers["content-encoding"] = "gzip"
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, stream=httpx.ByteStream(body), headers=headers)

    with create("gemini", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        with pytest.raises(ProviderError, match=r"^Model request failed \(protocol\)\.$"):
            exchange.step((RETRIEVE,))
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((RETRIEVE,))
    assert len(requests) == 1


@pytest.mark.parametrize("content_type", ["application/json", "application/json; charset=iso-8859-1"])
def test_gemini_preserves_utf8_independent_of_response_charset(adapter, content_type):
    httpx, create = adapter
    reference = "Caf\u00e9 \ufffd \U0001f642"
    reply = _gemini_reply(_gemini_part(args={"reference": reference}))
    body = json.dumps(reply, ensure_ascii=False).encode("utf-8")
    with create("gemini", lambda _: httpx.Response(200, content=body, headers={"content-type": content_type})) as client:
        step = client.open_exchange("Policy", "Synthetic question").step((RETRIEVE,))
    assert step.call.arguments == {"reference": reference}


@pytest.mark.parametrize("part", [
    {},
    {"text": None, "functionCall": None},
    {"partMetadata": {"label": "mock"}},
    {"thoughtSignature": "c2lnbmF0dXJl"},
    {**_gemini_part(), "text": "mixed"},
    {"text": "mock thought", "thought": "false"},
    {"text": "mock thought", "thought": 0},
])
def test_gemini_rejects_invalid_part_before_exposing_call(adapter, part):
    httpx, create = adapter
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=_gemini_reply(part, _gemini_part()))

    with create("gemini", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((RETRIEVE,))
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((RETRIEVE,))
    assert len(requests) == 1


@pytest.mark.parametrize("location", ["prompt", "candidate"])
@pytest.mark.parametrize("blocked", [True, False])
def test_gemini_honors_explicit_safety_rating_blocks(adapter, location, blocked):
    httpx, create = adapter
    reply = _gemini_reply(_gemini_part())
    target = reply.setdefault("promptFeedback", {}) if location == "prompt" else reply["candidates"][0]
    target["safetyRatings"] = [{"category": "UNRECOGNIZED_CATEGORY", "blocked": blocked}]
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(200, json=reply)
        return httpx.Response(200, json=_gemini_reply(_gemini_part(SUBMIT.name, "last", {"status": "answered"})))

    with create("gemini", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        if blocked:
            with pytest.raises(ProviderError, match="refusal"):
                exchange.step((RETRIEVE,))
            with pytest.raises(ProviderError, match="protocol"):
                exchange.step((RETRIEVE,))
        else:
            call = exchange.step((RETRIEVE,)).call
            exchange.step((SUBMIT,), ToolResult(call.id, call.name, {}))
            assert requests[1]["contents"][1]["parts"] == [_gemini_part()]
    assert len(requests) == (1 if blocked else 2)


@pytest.mark.parametrize("location", ["prompt", "candidate"])
@pytest.mark.parametrize("ratings", [
    {"blocked": True}, [42], [{"blocked": "true"}], [{"blocked": None}],
])
def test_gemini_rejects_malformed_safety_ratings_before_exposure(adapter, location, ratings):
    httpx, create = adapter
    reply = _gemini_reply(_gemini_part())
    target = reply.setdefault("promptFeedback", {}) if location == "prompt" else reply["candidates"][0]
    target["safetyRatings"] = ratings
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=reply)

    with create("gemini", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((RETRIEVE,))
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((RETRIEVE,))
    assert len(requests) == 1


@pytest.mark.parametrize("block_reason", ["BLOCK_REASON_UNSPECIFIED", "BLOCKED_REASON_UNSPECIFIED"])
def test_gemini_accepts_neutral_prompt_feedback(adapter, block_reason):
    httpx, create = adapter
    reply = _gemini_reply(_gemini_part())
    reply["promptFeedback"] = {"blockReason": block_reason, "safetyRatings": None}
    reply["candidates"][0]["safetyRatings"] = [{"category": "UNRECOGNIZED_CATEGORY"}]
    with create("gemini", lambda _: httpx.Response(200, json=reply)) as client:
        assert client.open_exchange("Policy", "Synthetic question").step((RETRIEVE,)).call.id == "call-1"


@pytest.mark.parametrize("second_tool", [RETRIEVE, SUBMIT])
def test_gemini_parallel_calls_close_exchange_before_exposure(adapter, second_tool):
    httpx, create = adapter
    args = {"reference": "EMP-2"} if second_tool == RETRIEVE else {"status": "answered"}
    reply = _gemini_reply(_gemini_part(), _gemini_part(second_tool.name, "call-2", args))
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=reply)

    with create("gemini", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        for _ in range(2):
            with pytest.raises(ProviderError, match="protocol"):
                exchange.step((RETRIEVE, SUBMIT))
    assert len(requests) == 1


@pytest.mark.parametrize(("marker", "replacement"), [
    ('"reference": "EMP-1"', '"reference":"EMP-1","reference":"EMP-2"'),
    ('"labels": ["before"]', '"labels":["before"],"labels":["after"]'),
    ('"finishReason": "STOP"', '"finishReason":"SAFETY","finishReason":"STOP"'),
])
def test_gemini_rejects_duplicate_response_object_keys(adapter, marker, replacement):
    httpx, create = adapter
    payload = _gemini_reply(_gemini_part(args={
        "reference": "EMP-1", "metadata": {"labels": ["before"]},
    }))
    body = json.dumps(payload)
    assert marker in body
    body = body.replace(marker, replacement)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=body, headers={"content-type": "application/json"})

    with create("gemini", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        for _ in range(2):
            with pytest.raises(ProviderError, match="protocol"):
                exchange.step((NESTED,))
    assert len(requests) == 1


def test_gemini_allows_repeated_member_names_in_separate_objects(adapter):
    httpx, create = adapter
    part = _gemini_part()
    part["partMetadata"] = {"reference": "EMP-2"}
    with create("gemini", lambda _: httpx.Response(200, json=_gemini_reply(part))) as client:
        assert client.open_exchange("Policy", "Synthetic question").step((RETRIEVE,)).call.arguments == {
            "reference": "EMP-1",
        }


@pytest.mark.parametrize("counter", ["promptTokenCount", "candidatesTokenCount", "thoughtsTokenCount"])
@pytest.mark.parametrize("value", [-1, True, "2", 1.0, None])
def test_gemini_rejects_invalid_supplied_token_counts(adapter, counter, value):
    httpx, create = adapter
    reply = _gemini_reply(_gemini_part())
    reply["usageMetadata"][counter] = value
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=reply)

    with create("gemini", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        for _ in range(2):
            with pytest.raises(ProviderError, match="protocol"):
                exchange.step((RETRIEVE,))
    assert len(requests) == 1


def test_gemini_preserves_zero_counts_with_an_omitted_counter(adapter):
    httpx, create = adapter
    reply = _gemini_reply(_gemini_part())
    reply["usageMetadata"] = {"promptTokenCount": 0, "thoughtsTokenCount": 0}
    with create("gemini", lambda _: httpx.Response(200, json=reply)) as client:
        step = client.open_exchange("Policy", "Synthetic question").step((RETRIEVE,))
    assert (step.input_tokens, step.output_tokens) == (0, 0)


@pytest.mark.parametrize(("detail_overrides", "category"), [
    ({}, "authentication"),
    ({"reason": "OTHER_REASON"}, "model_or_configuration"),
    ({"domain": "other.example"}, "model_or_configuration"),
    ({"@type": "type.googleapis.com/google.rpc.BadRequest"}, "model_or_configuration"),
    (None, "model_or_configuration"),
    ("malformed", "model_or_configuration"),
])
def test_gemini_classifies_structured_invalid_key_errors(adapter, detail_overrides, category, caplog):
    httpx, create = adapter
    message = "private-provider-message API_KEY_INVALID"
    error_body = {"code": 400, "status": "INVALID_ARGUMENT", "message": message}
    if isinstance(detail_overrides, dict):
        error_body["details"] = [None, {
            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
            "domain": "googleapis.com", "reason": "API_KEY_INVALID",
            "metadata": {"service": "private-provider-metadata"}, **detail_overrides,
        }]
    elif detail_overrides is not None:
        error_body["details"] = detail_overrides
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(400, json={"error": error_body})

    with caplog.at_level("DEBUG"), create("gemini", handler) as client:
        with pytest.raises(ProviderError) as error:
            client.open_exchange("Policy", "Synthetic question").step((RETRIEVE,))
    assert error.value.category == category
    assert error.value.__suppress_context__
    assert len(requests) == 1
    for marker in (message, "private-provider-metadata", "fake-gemini"):
        assert marker not in str(error.value)
        assert marker not in caplog.text


@pytest.mark.parametrize(("status", "wire", "category"), [
    (429, b"\xff private-error-body", "quota"),
    (503, b"\xff private-error-body", "service"),
    (400, b"\xff private-error-body", "model_or_configuration"),
    (400, b'{"error":{"details":[],"details":[{"@type":"type.googleapis.com/google.rpc.ErrorInfo",'
          b'"domain":"googleapis.com","reason":"API_KEY_INVALID"}],'
          b'"message":"private-error-body"}}', "model_or_configuration"),
])
def test_gemini_http_status_survives_invalid_error_body(adapter, status, wire, category, caplog):
    httpx, create = adapter
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status, content=wire, headers={"content-type": "application/json"})

    with caplog.at_level("DEBUG"), create("gemini", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        with pytest.raises(ProviderError) as error:
            exchange.step((RETRIEVE,))
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((RETRIEVE,))
    assert error.value.category == category
    assert len(requests) == 1
    for marker in ("private-error-body", "fake-gemini"):
        assert marker not in str(error.value)
        assert marker not in caplog.text


@pytest.mark.parametrize(("provider", "body", "category"), [
    ("gemini", _gemini_reply(_gemini_part(call_id="")), "protocol"),
    ("gemini", _gemini_reply(_gemini_part(call_id=" ")), "protocol"),
    ("gemini", _gemini_reply(_gemini_part(), _gemini_part(call_id="call-2")), "protocol"),
    ("gemini", _gemini_reply({"text": "unsolicited"}), "protocol"),
    ("gemini", _gemini_reply(_gemini_part("unknown")), "protocol"),
    ("gemini", {"candidates": 7}, "protocol"),
    ("gemini", _gemini_reply(_gemini_part(), reason="MAX_TOKENS"), "incomplete"),
    ("gemini", _gemini_reply(_gemini_part(), reason="ESCALATION"), "refusal"),
    ("gemini", _gemini_reply(_gemini_part(), reason="IMAGE_PROHIBITED_CONTENT"), "refusal"),
    ("gemini", _gemini_reply(_gemini_part(), reason="IMAGE_RECITATION"), "refusal"),
    ("gemini", _gemini_reply(_gemini_part(), reason="UNEXPECTED_TOOL_CALL"), "protocol"),
    ("gemini", _gemini_reply(_gemini_part(), reason="MALFORMED_FUNCTION_CALL"), "protocol"),
    ("gemini", _gemini_reply(_gemini_part(), reason="MISSING_THOUGHT_SIGNATURE"), "protocol"),
    ("gemini", _gemini_reply(_gemini_part(), reason="MALFORMED_RESPONSE"), "protocol"),
    ("gemini", _gemini_reply(_gemini_part(), reason="TOO_MANY_TOOL_CALLS"), "incomplete"),
    ("gemini", {**_gemini_reply(_gemini_part()), "error": {"code": 400}}, "protocol"),
    ("gemini", {"promptFeedback": {"blockReason": "SAFETY"}}, "refusal"),
    ("openai", _openai_reply(_openai_call(args='{"x":1,"x":2}')), "protocol"),
    ("openai", _openai_reply(_openai_call(args='["x"]')), "protocol"),
    ("openai", _openai_reply(_openai_call(), _openai_call(call_id="call-2")), "protocol"),
    ("openai", _openai_reply(_openai_call("unknown")), "protocol"),
    ("openai", _openai_reply(_openai_call({"invalid": "name"})), "protocol"),
    ("openai", _openai_reply(_openai_call(["invalid"])), "protocol"),
    ("openai", _openai_reply(_openai_call(None)), "protocol"),
    ("openai", _openai_reply(_openai_call(call_id={"invalid": "id"})), "protocol"),
    ("openai", _openai_reply(_openai_call(), status="incomplete",
                             incomplete_details=42), "protocol"),
    ("openai", _openai_reply(_openai_call(), status="unknown"), "protocol"),
    ("openai", {key: value for key, value in _openai_reply(_openai_call()).items()
                if key != "status"}, "protocol"),
    ("openai", _openai_reply(_openai_call(), status="queued"), "incomplete"),
    ("openai", _openai_reply(_openai_call(), status="in_progress"), "incomplete"),
    ("openai", _openai_reply(_openai_call(), status="cancelled"), "incomplete"),
    ("openai", _openai_reply(_openai_call(), status="queued",
                             incomplete_details={"reason": "content_filter"}), "protocol"),
    ("openai", _openai_reply(status="failed",
                             incomplete_details={"reason": "max_output_tokens"}), "protocol"),
    ("openai", _openai_reply(_openai_call(), status="incomplete",
                             incomplete_details={"reason": "content_filter"}), "refusal"),
    ("openai", {**_openai_reply(_openai_call()), "usage": {"input_tokens": "bad"}}, "protocol"),
    ("openai", _openai_reply({
        "type": "message", "id": "msg_mock", "role": "assistant", "status": "completed",
        "content": 42,
    }, _openai_call()), "protocol"),
    ("openai", _openai_reply(_openai_call(), status="incomplete",
                             incomplete_details={"reason": "max_output_tokens"}), "incomplete"),
    ("openai", _openai_reply({
        "type": "message", "id": "msg_mock", "role": "assistant", "status": "completed",
        "content": [{"type": "refusal", "refusal": "provider-only text"}],
    }), "refusal"),
])
def test_invalid_responses_are_rejected_without_retry(adapter, provider, body, category):
    httpx, create = adapter
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=body)

    with create(provider, handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        with pytest.raises(ProviderError) as error:
            exchange.step((RETRIEVE, SUBMIT))
        assert error.value.category == category
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((RETRIEVE, SUBMIT))
    assert len(requests) == 1


@pytest.mark.parametrize("provider", ["gemini", "openai"])
@pytest.mark.parametrize("number", ["1e999", "-1e999", "NaN"])
def test_nonfinite_nested_arguments_cannot_be_exposed_or_replayed(adapter, provider, number):
    httpx, create = adapter
    arguments = '{"nested":[{"amount":' + number + '}]}'
    if provider == "gemini":
        body = json.dumps(_gemini_reply(_gemini_part(args={"marker": "replace-me"})))
        body = body.replace('{"marker": "replace-me"}', arguments)
        assert arguments in body
    else:
        body = json.dumps(_openai_reply(_openai_call(args=arguments)))
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=body, headers={"content-type": "application/json"})

    with create(provider, handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((NUMERIC_LIST, SUBMIT))
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((SUBMIT,), ToolResult("call-1", RETRIEVE.name, {}))
    assert len(requests) == 1


@pytest.mark.parametrize("provider", ["gemini", "openai"])
@pytest.mark.parametrize(("wire_format", "valid"), [
    ("utf8", True), ("utf8-gzip", True), ("utf8-bom", True),
    ("utf16", False), ("invalid-utf8", False), ("invalid-utf8-gzip", False),
    ("duplicate-member", False), ("nan", False), ("infinity", False),
])
def test_provider_success_envelope_uses_strict_utf8_json(adapter, provider, wire_format, valid):
    httpx, create = adapter
    arguments = {"reference": "Åsa"}
    reply = (
        _gemini_reply(_gemini_part(args=arguments)) if provider == "gemini"
        else _openai_reply(_openai_call(args=json.dumps(arguments, ensure_ascii=False)))
    )
    serialized = json.dumps({**reply, "unused": "private-wire-marker"}, ensure_ascii=False)
    wire = serialized.encode("utf-8")
    headers = {"content-type": "application/json; charset=iso-8859-1"}
    if wire_format == "utf16":
        wire = serialized.encode("utf-16")
    elif wire_format == "utf8-bom":
        wire = serialized.encode("utf-8-sig")
    elif wire_format.startswith("invalid-utf8"):
        wire = wire.replace(b"private-wire-marker", b"\xff")
    elif wire_format == "duplicate-member":
        wire = wire.replace(b'"unused":', b'"unused":null,"unused":')
    elif wire_format in ("nan", "infinity"):
        number = b"NaN" if wire_format == "nan" else b"Infinity"
        wire = wire.replace(b'"private-wire-marker"', number)
    if wire_format.endswith("-gzip"):
        headers["content-encoding"] = "gzip"
        wire = gzip.compress(wire)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=wire, headers=headers)

    with create(provider, handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        if valid:
            assert exchange.step((RETRIEVE,)).call.arguments == arguments
        else:
            with pytest.raises(ProviderError, match=r"^Model request failed \(protocol\)\.$"):
                exchange.step((RETRIEVE,))
            with pytest.raises(ProviderError, match="protocol"):
                exchange.step((RETRIEVE,))
    assert len(requests) == 1


@pytest.mark.parametrize("provider", ["gemini", "openai"])
@pytest.mark.parametrize(("instructions", "context"), [
    ("\ud800", "Context"), ("Policy", "\udfff"), (None, "Context"), ("Policy", 42),
])
def test_invalid_exchange_text_is_rejected_before_transport(adapter, provider, instructions, context):
    _, create = adapter
    with create(provider, lambda _: pytest.fail("Invalid exchange text reached transport.")) as client:
        with pytest.raises(ProviderError, match=r"^Model request failed \(configuration\)\.$"):
            client.open_exchange(instructions, context)


@pytest.mark.parametrize("provider", ["gemini", "openai"])
@pytest.mark.parametrize(("failure", "category"), [
    (401, "authentication"), (404, "model_or_configuration"), (429, "quota"),
    (503, "service"), (307, "service"), ("timeout", "timeout"), ("plain-timeout", "timeout"),
])
def test_provider_failures_are_sanitized_and_single_attempt(adapter, provider, failure, category, caplog):
    httpx, create = adapter
    requests = []

    def handler(request):
        requests.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("private-marker", request=request)
        if failure == "plain-timeout":
            raise TimeoutError("private-marker")
        return httpx.Response(
            failure, json={"error": {"code": failure, "message": "private-marker"}},
            headers={"Location": "https://wrong.example/"},
        )

    with caplog.at_level("DEBUG"), create(provider, handler) as client:
        exchange = client.open_exchange("Policy", "private-question")
        with pytest.raises(ProviderError) as error:
            exchange.step((RETRIEVE, SUBMIT))
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((RETRIEVE, SUBMIT))
    assert error.value.category == category
    assert len(requests) == 1
    for marker in ("private-marker", "private-question", "fake-gemini", "fake-openai"):
        assert marker not in str(error.value)
        assert marker not in caplog.text


@pytest.mark.parametrize("provider", ["gemini", "openai"])
@pytest.mark.parametrize(("enum_case", "valid"), [
    ("single_at_limit", True), ("single_over_limit", False),
    ("nested_at_limit", True), ("nested_over_limit", False),
    ("separate_tools", True), ("250_strings", True),
    ("15000_characters", True), ("15001_characters", False),
])
def test_portable_enum_limits(adapter, provider, enum_case, valid):
    httpx, create = adapter
    fields = {"reference": {"type": "integer", "enum": list(range(1000))}}
    args = {"reference": 0}
    if enum_case == "single_over_limit":
        fields["reference"]["enum"].append(1000)
    if enum_case.startswith("nested"):
        fields["reference"]["enum"] = list(range(500))
        count = 500 if valid else 501
        fields["nested"] = {"type": "array", "items": {
            "type": "object",
            "properties": {"value": {"type": "integer", "enum": list(range(count))}},
            "required": ["value"], "additionalProperties": False,
        }}
        args["nested"] = [{"value": 0}]
    if enum_case in ("250_strings", "15000_characters", "15001_characters"):
        count = 250 if enum_case == "250_strings" else 251
        values = [f"{i:03d}" + "a" * 57 for i in range(count)]
        if count == 250:
            values[-1] += "a"
        else:
            values[-1] = "end" if not valid else "en"
            values[-2] = values[-2][:-2]
        fields["reference"] = {"type": "string", "enum": values}
        args["reference"] = values[0]
    tool = ToolSpec(RETRIEVE.name, RETRIEVE.description, {
        "type": "object", "properties": fields, "required": list(fields), "additionalProperties": False,
    })
    tools = (tool,)
    if enum_case == "separate_tools":
        tools += (ToolSpec("another_tool", tool.description, tool.parameters),)
    body = (
        _gemini_reply(_gemini_part(args=args)) if provider == "gemini"
        else _openai_reply(_openai_call(args=json.dumps(args)))
    )
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=body)

    with create(provider, handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        if valid:
            assert exchange.step(tools).call.arguments == args
        else:
            with pytest.raises(ProviderError, match="configuration"):
                exchange.step(tools)
    assert len(requests) == int(valid)


@pytest.mark.parametrize("model", ["gemini-3.8-flash", "gemini-3.6-flash"])
@pytest.mark.parametrize("signature", ["missing", "empty", "sibling", "signed", "terminal"])
def test_gemini_checks_signature_on_the_replayable_call_part(adapter, model, signature):
    httpx, create = adapter
    terminal = signature == "terminal"
    last = _gemini_part(SUBMIT.name, "last", {"status": "answered"})
    part = last if terminal else _gemini_part(call_id=None)
    sibling = {"text": "Thought", "thought": True, "thoughtSignature": part["thoughtSignature"]}
    if signature != "signed":
        del part["thoughtSignature"]
    if signature == "empty":
        part["thoughtSignature"] = ""
    parts = (sibling, part) if signature == "sibling" else (part,)
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=_gemini_reply(*parts) if len(requests) == 1 else _gemini_reply(last))

    with create("gemini", handler, model=model) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        if signature == "signed":
            call = exchange.step((RETRIEVE,)).call
            assert call.id.startswith("gemini-local-")
            exchange.step((SUBMIT,), ToolResult(call.id, call.name, {}))
            assert requests[1]["contents"][1]["parts"] == [part]
            assert "id" not in requests[1]["contents"][2]["parts"][0]["functionResponse"]
        elif terminal:
            assert exchange.step((SUBMIT,)).call.name == SUBMIT.name
        else:
            with pytest.raises(ProviderError, match="protocol"):
                exchange.step((RETRIEVE,))
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((SUBMIT,))
    assert len(requests) == (2 if signature == "signed" else 1)


@pytest.mark.parametrize(("provider", "field"), [
    ("gemini", "text"), ("gemini", "id"),
    ("openai", "text"), ("openai", "reasoning"), ("openai", "id"),
])
@pytest.mark.parametrize("valid", [False, True])
def test_replay_strings_must_be_utf8(adapter, provider, field, valid):
    httpx, create = adapter
    value = "Caf\u00e9 \U0001f642" if valid else "\ud800"
    if provider == "gemini":
        parts = [_gemini_part(call_id=value if field == "id" else "call-1")]
        if field == "text":
            parts.insert(0, {"text": value, "thought": True})
        first = _gemini_reply(*parts)
        last = _gemini_reply(_gemini_part(SUBMIT.name, "last", {"status": "answered"}))
    else:
        items = [_openai_call(call_id=value if field == "id" else "call-1")]
        if field == "text":
            items.insert(0, {"type": "message", "id": "msg_mock", "role": "assistant", "status": "completed",
                             "content": [{"type": "output_text", "text": value, "annotations": []}]})
        if field == "reasoning":
            items.insert(0, {"type": "reasoning", "id": "rs_mock", "encrypted_content": "opaque",
                             "summary": [{"type": "summary_text", "text": value}]})
        first = _openai_reply(*items)
        last = _openai_reply(_openai_call(SUBMIT.name, "last", '{"status":"answered"}'))
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        body = first if len(requests) == 1 else last
        return httpx.Response(200, content=json.dumps(body), headers={"content-type": "application/json"})

    with create(provider, handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        if valid:
            call = exchange.step((RETRIEVE,)).call
            exchange.step((SUBMIT,), ToolResult(call.id, call.name, {}))
            assert value in json.dumps(requests[1], ensure_ascii=False)
        else:
            with pytest.raises(ProviderError, match="protocol"):
                exchange.step((RETRIEVE,))
            with pytest.raises(ProviderError, match="protocol"):
                exchange.step((SUBMIT,))
    assert len(requests) == (2 if valid else 1)


@pytest.mark.parametrize("provider", ["gemini", "openai"])
@pytest.mark.parametrize("nested", [False, True])
def test_tool_declaration_rejects_lone_surrogate_before_transport(adapter, provider, nested):
    _, create = adapter
    tool = ToolSpec(RETRIEVE.name, "\ud800", RETRIEVE.parameters)
    if nested:
        tool = ToolSpec(RETRIEVE.name, RETRIEVE.description, {**RETRIEVE.parameters, "description": "\ud800"})
    with create(provider, lambda _: pytest.fail("Invalid declaration reached transport")) as client:
        with pytest.raises(ProviderError, match="configuration"):
            client.open_exchange("Policy", "Synthetic question").step((tool,))


@pytest.mark.parametrize("provider", ["gemini", "openai"])
def test_request_size_is_checked_before_transport(adapter, provider):
    _, create = adapter
    with create(provider, lambda _: pytest.fail("oversized request reached transport")) as client:
        with pytest.raises(ProviderError) as error:
            client.open_exchange("Policy", "x" * (32 * 1024)).step((SUBMIT,))
    assert error.value.category == "request_limit"


def test_gemini_wrapped_tool_result_counts_toward_request_size(adapter):
    httpx, create = adapter
    result_requests = []

    def handler(request):
        body = json.loads(request.content)
        if len(body["contents"]) == 1:
            return httpx.Response(200, json=_gemini_reply(_gemini_part()))
        result_requests.append(request.content)
        return httpx.Response(
            200, json=_gemini_reply(_gemini_part(SUBMIT.name, "last", {"status": "answered"}))
        )

    with create("gemini", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        call = exchange.step((RETRIEVE,)).call
        exchange.step((SUBMIT,), ToolResult(call.id, call.name, {"error": ""}))
        available_bytes = MAX_REQUEST_BYTES - len(result_requests[0])

        exchange = client.open_exchange("Policy", "Synthetic question")
        call = exchange.step((RETRIEVE,)).call
        result = ToolResult(call.id, call.name, {"error": "x" * available_bytes})
        assert exchange.step((SUBMIT,), result).call.name == SUBMIT.name
        assert len(result_requests[1]) == MAX_REQUEST_BYTES

        exchange = client.open_exchange("Policy", "Synthetic question")
        call = exchange.step((RETRIEVE,)).call
        result = ToolResult(call.id, call.name, {"error": "x" * (available_bytes + 1)})
        with pytest.raises(ProviderError, match=r"\(request_limit\)"):
            exchange.step((SUBMIT,), result)
        with pytest.raises(ProviderError, match=r"\(protocol\)"):
            exchange.step((SUBMIT,), result)
    assert len(result_requests) == 2


@pytest.mark.parametrize("provider", ["gemini", "openai"])
@pytest.mark.parametrize("wrong_id", [False, True])
def test_exchange_rejects_mismatched_results_and_duplicate_call_ids(adapter, provider, wrong_id):
    httpx, create = adapter
    body = _gemini_reply(_gemini_part()) if provider == "gemini" else _openai_reply(_openai_call())
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=body)

    with create(provider, handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        exchange.step((RETRIEVE, SUBMIT))
        call_id = "unrelated" if wrong_id else "call-1"
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((RETRIEVE, SUBMIT), ToolResult(call_id, RETRIEVE.name, {}))
    assert len(requests) == (1 if wrong_id else 2)


@pytest.mark.parametrize(("reason", "candidate_fields", "category"), [
    ("STOP", {}, None),
    ("STOP", {"continuationToken": None}, None),
    ("STOP", {"continuationToken": "dG9rZW4="}, "protocol"),
    ("STOP", {"continuationToken": ""}, "protocol"),
    ("STOP", {"continuationToken": {"invalid": "private-marker"}}, "protocol"),
    ("STOP", {
        "continuationToken": "dG9rZW4=",
        "safetyRatings": [42, {"blocked": True}],
    }, "refusal"),
    ("CONTINUATION", {"continuationToken": "dG9rZW4="}, "incomplete"),
])
@pytest.mark.parametrize("tool", [RETRIEVE, SUBMIT], ids=["retrieval", "terminal"])
def test_gemini_validates_continuation_before_exposing_a_call(
    adapter, reason, candidate_fields, category, tool
):
    httpx, create = adapter
    args = {"status": "answered"} if tool is SUBMIT else {"reference": "EMP-1"}
    body = _gemini_reply(_gemini_part(tool.name, args=args), reason=reason)
    body["candidates"][0].update(candidate_fields)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=body)

    with create("gemini", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        if category is None:
            assert exchange.step((tool,)).call.name == tool.name
        else:
            with pytest.raises(ProviderError) as error:
                exchange.step((tool,))
            assert str(error.value) == f"Model request failed ({category})."
        if category is not None or tool is SUBMIT:
            with pytest.raises(ProviderError, match="protocol"):
                exchange.step((tool,))
    assert len(requests) == 1


@pytest.mark.parametrize("model", ["gemini-3.8-flash", "gemini-3.6-flash"])
def test_gemini_pairs_idless_calls_locally_and_replays_original_parts(adapter, model):
    httpx, create = adapter
    requests = []
    initial = _gemini_part(call_id=None)
    replies = iter([
        _gemini_reply(initial),
        _gemini_reply(_gemini_part(SUBMIT.name, None, {"status": "answered"})),
    ])

    def handler(request):
        assert request.url.path == f"/v1/models/{model}:generateContent"
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=next(replies))

    with create("gemini", handler, model=model) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        call = exchange.step((RETRIEVE, SUBMIT)).call
        assert call.id.startswith("gemini-local-")
        final = exchange.step((SUBMIT,), ToolResult(call.id, call.name, {})).call
        assert final.id.startswith("gemini-local-") and final.id != call.id
    if model == "gemini-3.6-flash":
        assert "thinkingConfig" not in requests[0]["generationConfig"]
    assert requests[1]["contents"][1]["parts"] == [initial]
    response = requests[1]["contents"][2]["parts"][0]["functionResponse"]
    assert response == {"name": RETRIEVE.name, "response": {"output": {}}}


@pytest.mark.parametrize("failure_point", [None, "construction", "exchange", "close"])
def test_gemini_closes_owned_http_transport(adapter, monkeypatch, failure_point):
    httpx, create = adapter
    genai = pytest.importorskip("google.genai")
    closed = []

    def unexpected_request(_request):
        pytest.fail("No network request was expected.")

    class TrackingTransport(httpx.MockTransport):
        def close(self):
            closed.append(True)
            super().close()

    def fail(*_args, **_kwargs):
        raise RuntimeError("test failure")

    transport = TrackingTransport(unexpected_request)
    if failure_point == "construction":
        monkeypatch.setattr(genai, "Client", fail)
    elif failure_point == "close":
        monkeypatch.setattr(genai.Client, "close", fail)
    expected_error = pytest.raises(RuntimeError, match="test failure") if failure_point else nullcontext()
    with expected_error:
        with create("gemini", unexpected_request, transport=transport) as client:
            retained_exchange = client.open_exchange("Policy", "Synthetic question")
            assert not closed
            if failure_point == "exchange":
                fail()
    assert closed == [True]
    if failure_point != "construction":
        assert retained_exchange is not None


def test_mutating_gemini_arguments_leaves_native_replay_intact(adapter):
    httpx, create = adapter
    original = _gemini_part(args={"reference": "EMP-1", "metadata": {"labels": ["original"]}})
    requests = []
    replies = iter([
        _gemini_reply(original),
        _gemini_reply(_gemini_part(SUBMIT.name, "last", {"status": "answered"})),
    ])

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=next(replies))

    with create("gemini", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        call = exchange.step((NESTED, SUBMIT)).call
        call.arguments["reference"] = "EMP-2"
        call.arguments["metadata"]["labels"].append("local")
        exchange.step((SUBMIT,), ToolResult(call.id, call.name, {}))

    assert requests[1]["contents"][1]["parts"] == [original]


@pytest.mark.parametrize("omit_args", [False, True])
@pytest.mark.parametrize(("schema", "expected_error"), [
    ({"type": "object", "properties": {}, "required": [], "additionalProperties": False}, None),
    (RETRIEVE.parameters, "protocol"),
])
def test_gemini_empty_arguments_must_be_allowed_by_schema(adapter, schema, expected_error, omit_args):
    httpx, create = adapter
    part = _gemini_part(args={})
    if omit_args:
        del part["functionCall"]["args"]
    tool = ToolSpec(RETRIEVE.name, RETRIEVE.description, schema)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=_gemini_reply(part))

    with create("gemini", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        if expected_error is None:
            assert exchange.step((tool,)).call.arguments == {}
        else:
            with pytest.raises(ProviderError) as error:
                exchange.step((tool,))
            assert error.value.category == expected_error
            with pytest.raises(ProviderError, match="protocol"):
                exchange.step((SUBMIT,), ToolResult("call-1", tool.name, {}))
    assert len(requests) == 1


@pytest.mark.parametrize("provider", ["gemini", "openai"])
@pytest.mark.parametrize("schema", [
    {"type": "object", "properties": {"hint": {"type": "string"}},
     "required": [], "additionalProperties": False},
    {"type": "object", "properties": {}, "required": []},
    {"type": "object", "properties": {"records": {"type": "array", "items": {
        "type": "object", "properties": {}, "required": [], "additionalProperties": True,
    }}}, "required": ["records"], "additionalProperties": False},
    {"type": "object", "$ref": "https://wrong.example/external-schema"},
])
def test_nonportable_schema_is_rejected_before_both_transports(adapter, provider, schema):
    _, create = adapter
    tool = ToolSpec(RETRIEVE.name, RETRIEVE.description, schema)
    with create(provider, lambda _: pytest.fail("invalid schema reached HTTP transport")) as client:
        with pytest.raises(ProviderError, match="configuration"):
            client.open_exchange("Policy", "Synthetic question").step((tool,))


@pytest.mark.parametrize("provider", ["gemini", "openai"])
def test_portable_nested_schema_reaches_both_transports_unchanged(adapter, provider):
    httpx, create = adapter
    arguments = {"reference": "EMP-1", "metadata": {"labels": ["recorded"]}}
    if provider == "gemini":
        reply = _gemini_reply(_gemini_part(args=arguments))
    else:
        reply = _openai_reply(_openai_call(args=json.dumps(arguments)))
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=reply)

    with create(provider, handler) as client:
        call = client.open_exchange("Policy", "Synthetic question").step((NESTED,)).call
        assert call.arguments == arguments
    assert len(requests) == 1
    declaration = requests[0]["tools"][0]
    if provider == "gemini":
        assert declaration["functionDeclarations"][0] == {
            "name": NESTED.name,
            "description": NESTED.description,
            "parameters_json_schema": NESTED.parameters,
        }
    else:
        assert declaration["parameters"] == NESTED.parameters
        assert declaration["strict"] is True


@pytest.mark.parametrize("provider", ["gemini", "openai"])
@pytest.mark.parametrize(("tool", "arguments"), [
    (RETRIEVE, {"other": "x"}),
    (RETRIEVE, {"reference": "EMP-1", "other": "x"}),
    (RETRIEVE, {"reference": None}),
    (NESTED, {"reference": "EMP-1", "metadata": {}}),
    (NESTED, {"reference": "EMP-1", "metadata": {"labels": [], "extra": True}}),
    (NESTED, {"reference": "EMP-1", "metadata": {"labels": "recorded"}}),
    (NESTED, {"reference": "EMP-1", "metadata": {"labels": [1]}}),
    (NUMERIC_LIST, {"nested": [{"amount": True}]}),
    (NUMERIC_LIST, {"nested": [{"amount": "1.25"}]}),
    (NUMERIC_LIST, {"nested": ["not an object"]}),
])
def test_returned_arguments_must_match_declared_schema(adapter, provider, tool, arguments):
    httpx, create = adapter
    requests = []
    if provider == "gemini":
        reply = _gemini_reply(_gemini_part(args=arguments))
    else:
        reply = _openai_reply(_openai_call(args=json.dumps(arguments)))

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=reply)

    with create(provider, handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((tool,))
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((SUBMIT,), ToolResult("call-1", tool.name, {}))
    assert len(requests) == 1


@pytest.mark.parametrize("provider", ["gemini", "openai"])
@pytest.mark.parametrize(("schema", "value", "valid"), [
    ({"type": "string", "enum": ["answered"]}, "answered", True),
    ({"type": "string", "enum": ["answered"]}, "invented", False),
    ({"type": "integer", "enum": [1, 2]}, 1.0, True),
    ({"type": "integer", "enum": [1, 2]}, 1.5, False),
    ({"type": "integer", "enum": [1, 2]}, True, False),
    ({"type": "number", "enum": [1.5]}, 1.5, True),
    ({"type": "boolean", "enum": [True]}, False, False),
    ({"type": "boolean"}, True, True),
    ({"type": "boolean"}, 1, False),
])
def test_terminal_arguments_enforce_scalar_types_and_enums(adapter, provider, schema, value, valid):
    httpx, create = adapter
    tool = ToolSpec(SUBMIT.name, SUBMIT.description, {
        "type": "object", "properties": {"status": schema},
        "required": ["status"], "additionalProperties": False,
    })
    arguments = {"status": value}
    if provider == "gemini":
        reply = _gemini_reply(_gemini_part(SUBMIT.name, args=arguments))
    else:
        reply = _openai_reply(_openai_call(SUBMIT.name, args=json.dumps(arguments)))
    with create(provider, lambda _: httpx.Response(200, json=reply)) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        if valid:
            assert exchange.step((tool,)).call.arguments == arguments
        else:
            with pytest.raises(ProviderError, match="protocol"):
                exchange.step((tool,))


@pytest.mark.parametrize("provider", ["gemini", "openai"])
def test_exchange_uses_the_declaration_snapshot_for_reply_validation(adapter, provider):
    httpx, create = adapter
    tool = ToolSpec(RETRIEVE.name, RETRIEVE.description, {
        "type": "object", "properties": {"reference": {"type": "string"}},
        "required": ["reference"], "additionalProperties": False,
    })
    reply = _gemini_reply(_gemini_part()) if provider == "gemini" else _openai_reply(_openai_call())

    def handler(_request):
        tool.parameters["properties"]["reference"]["type"] = "integer"
        return httpx.Response(200, json=reply)

    with create(provider, handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        assert exchange.step((tool,)).call.arguments == {"reference": "EMP-1"}


@pytest.mark.parametrize("provider", ["gemini", "openai"])
def test_replay_preserves_submitted_result_and_exposed_call_arguments(adapter, provider):
    httpx, create = adapter
    if provider == "gemini":
        replies = iter([
            _gemini_reply(_gemini_part()),
            _gemini_reply(_gemini_part(call_id="call-2")),
            _gemini_reply(_gemini_part(SUBMIT.name, "final", {"status": "answered"})),
        ])
    else:
        replies = iter([
            _openai_reply(_openai_call()),
            _openai_reply(_openai_call(call_id="call-2")),
            _openai_reply(_openai_call(SUBMIT.name, "final", '{"status":"answered"}')),
        ])
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=next(replies))

    payload = {"facts": [{"labels": ["original", "Å"], "values": [True, None, 1, 0.5]}]}
    with create(provider, handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        first = exchange.step((RETRIEVE, SUBMIT)).call
        first.arguments["reference"] = "EMP-2"
        second = exchange.step((RETRIEVE, SUBMIT), ToolResult(first.id, first.name, payload)).call
        payload["facts"][0]["labels"].append("local")
        payload["facts"].append({"labels": ["added"]})
        exchange.step((SUBMIT,), ToolResult(second.id, second.name, {}))

    expected = {"facts": [{"labels": ["original", "Å"], "values": [True, None, 1, 0.5]}]}
    for request in requests[1:]:
        if provider == "gemini":
            assert request["contents"][1]["parts"] == [_gemini_part()]
            assert request["contents"][2]["parts"][0]["functionResponse"]["response"] == {"output": expected}
        else:
            assert json.loads(request["input"][1]["arguments"]) == {"reference": "EMP-1"}
            assert json.loads(request["input"][2]["output"]) == expected


@pytest.mark.parametrize("provider", ["gemini", "openai"])
@pytest.mark.parametrize("case", [
    "nan", "infinity", "integer key", "tuple", "set", "cycle", "array root", "invalid unicode",
])
def test_invalid_tool_result_stops_before_follow_up(adapter, provider, case):
    httpx, create = adapter
    payloads = {
        "nan": {"rows": [{"value": float("nan")}]},
        "infinity": {"rows": [float("inf")]},
        "integer key": {"row": {1: "value"}},
        "tuple": {"row": (1, 2)},
        "set": {"row": {1, 2}},
        "array root": [],
        "invalid unicode": {"row": chr(0xD800)},
        "cycle": {},
    }
    payload = payloads[case]
    if case == "cycle":
        payload["self"] = payload
    requests = []
    reply = _gemini_reply(_gemini_part()) if provider == "gemini" else _openai_reply(_openai_call())

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=reply)

    with create(provider, handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        call = exchange.step((RETRIEVE,)).call
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((SUBMIT,), ToolResult(call.id, call.name, payload))
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((SUBMIT,), ToolResult(call.id, call.name, {}))
    assert len(requests) == 1


@pytest.mark.parametrize("parts", [
    [_gemini_part(), {"functionResponse": {"name": RETRIEVE.name, "response": {"source": "model"}}}],
    [{**_gemini_part(), "text": "Mock text mixed with a function call"}],
    [{**_gemini_part(), "partMetadata": {"score": "replace-me"}}],
])
def test_gemini_rejects_unsafe_model_replay_before_exposing_call(adapter, parts):
    httpx, create = adapter
    body = json.dumps(_gemini_reply(*parts)).replace('"replace-me"', "1e999")
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=body, headers={"content-type": "application/json"})

    with create("gemini", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((RETRIEVE,))
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((SUBMIT,), ToolResult("call-1", RETRIEVE.name, {}))
    assert len(requests) == 1


@pytest.mark.parametrize("provider", ["gemini", "openai"])
def test_retained_exchange_after_provider_exit_fails_without_network(adapter, provider):
    httpx, create = adapter
    closures = []

    def unexpected_request(_request):
        pytest.fail("A closed provider reached HTTP transport.")

    class TrackingTransport(httpx.MockTransport):
        def close(self):
            closures.append(True)
            super().close()

    with create(provider, unexpected_request, transport=TrackingTransport(unexpected_request)) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
    assert closures == [True]
    with pytest.raises(ProviderError, match="transport"):
        exchange.step((RETRIEVE,))


@pytest.mark.parametrize("provider", ["gemini", "openai"])
@pytest.mark.parametrize("name", ["", "graph.lookup", "graph:lookup", "7lookup", "-lookup",
                                 "look up", "lookup\n", "lök", "a" * 65])
def test_nonportable_tool_names_are_rejected_before_transport(adapter, provider, name):
    _, create = adapter
    tool = ToolSpec(name, RETRIEVE.description, RETRIEVE.parameters)
    with create(provider, lambda _: pytest.fail("invalid tool name reached HTTP transport")) as client:
        with pytest.raises(ProviderError, match="configuration"):
            client.open_exchange("Policy", "Synthetic question").step((tool,))


@pytest.mark.parametrize("provider", ["gemini", "openai"])
@pytest.mark.parametrize("name", ["a", "_", "_A-9" + "z" * 60])
def test_portable_tool_name_boundaries_and_valid_unicode(adapter, provider, name):
    httpx, create = adapter
    tool = ToolSpec(name, RETRIEVE.description, RETRIEVE.parameters)
    arguments = {"reference": "A\u030a 東京 🌍"}
    reply = (
        _gemini_reply(_gemini_part(name, args=arguments))
        if provider == "gemini" else _openai_reply(_openai_call(name, args=json.dumps(arguments)))
    )
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, content=json.dumps(reply), headers={"content-type": "application/json"})

    with create(provider, handler) as client:
        call = client.open_exchange("Policy", "Synthetic question").step((tool,)).call
        assert (call.name, call.arguments) == (name, arguments)
    assert len(requests) == 1
    declaration = requests[0]["tools"][0]
    if provider == "gemini":
        declaration = declaration["functionDeclarations"][0]
    assert declaration["name"] == name


@pytest.mark.parametrize("provider", ["gemini", "openai"])
@pytest.mark.parametrize("surrogate", [0xD800, 0xDFFF])
def test_lone_surrogate_in_nested_arguments_is_rejected_before_replay(adapter, provider, surrogate):
    httpx, create = adapter
    arguments = {"reference": "EMP-1", "metadata": {"labels": [chr(surrogate)]}}
    reply = (
        _gemini_reply(_gemini_part(args=arguments))
        if provider == "gemini" else _openai_reply(_openai_call(args=json.dumps(arguments)))
    )
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=json.dumps(reply), headers={"content-type": "application/json"})

    with create(provider, handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((NESTED,))
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((SUBMIT,), ToolResult("call-1", NESTED.name, {}))
    assert len(requests) == 1


@pytest.mark.parametrize(("usage", "expected"), [
    ({"candidatesTokenCount": 8, "thoughtsTokenCount": 6}, 14),
    ({"candidatesTokenCount": 8}, 8),
    ({"thoughtsTokenCount": 6}, 6),
    ({"candidatesTokenCount": 0, "thoughtsTokenCount": 0}, 0),
    ({}, None),
    (None, None),
])
def test_gemini_output_usage_includes_thinking_tokens(adapter, usage, expected):
    httpx, create = adapter
    body = _gemini_reply(_gemini_part())
    del body["usageMetadata"]
    if usage is not None:
        body["usageMetadata"] = {"promptTokenCount": 17, **usage}

    with create("gemini", lambda _: httpx.Response(200, json=body)) as client:
        step = client.open_exchange("Policy", "Synthetic question").step((RETRIEVE,))
    assert step.input_tokens == (17 if usage is not None else None)
    assert step.output_tokens == expected


@pytest.mark.parametrize(("status", "body", "category", "read_count"), [
    (200, "corrupt", "transport", 1),
    (400, "corrupt", "model_or_configuration", 1),
    (429, "corrupt", "quota", 0),
    (503, "corrupt", "service", 0),
    (400, "invalid_key", "authentication", 1),
    (400, "read_timeout", "timeout", 1),
    (400, "plain_timeout", "timeout", 1),
])
def test_gemini_compressed_response_error_is_sanitized_without_retry(
    adapter, caplog, status, body, category, read_count
):
    httpx, create = adapter
    requests = []

    class TrackingStream(httpx.SyncByteStream):
        reads = 0
        closed = False

        def __iter__(self):
            self.reads += 1
            if body == "read_timeout":
                raise httpx.ReadTimeout("private-marker")
            if body == "plain_timeout":
                raise TimeoutError("private-marker")
            if body == "invalid_key":
                error = {"message": "private-marker", "details": [{
                    "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                    "domain": "googleapis.com",
                    "reason": "API_KEY_INVALID",
                }]}
                yield gzip.compress(json.dumps({"error": error}).encode("utf-8"))
            else:
                yield b"private-marker: not a gzip stream"

        def close(self):
            self.closed = True

    stream = TrackingStream()

    def handler(request):
        requests.append(request)
        return httpx.Response(
            status,
            headers={"content-encoding": "gzip", "content-type": "application/json"},
            stream=stream,
        )

    with caplog.at_level("DEBUG"), create("gemini", handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        with pytest.raises(ProviderError) as error:
            exchange.step((RETRIEVE,))
        with pytest.raises(ProviderError, match="protocol"):
            exchange.step((RETRIEVE,))
    assert str(error.value) == f"Model request failed ({category})."
    assert "private-marker" not in caplog.text
    assert "fake-gemini" not in caplog.text
    assert len(requests) == 1
    assert stream.reads == read_count
    assert stream.closed


@pytest.mark.parametrize("invalid_file", [False, True])
def test_gemini_ignores_ambient_ca_file_with_mock_transport(adapter, monkeypatch, tmp_path, invalid_file):
    httpx, create = adapter
    ca_file = tmp_path / "ambient-ca.pem"
    if invalid_file:
        ca_file.write_text("invalid mock CA bundle", encoding="utf-8")
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))
    closed = []

    class TrackingTransport(httpx.MockTransport):
        def close(self):
            closed.append(True)
            super().close()

    def handler(_request):
        return httpx.Response(200, json=_gemini_reply(_gemini_part()))

    with create("gemini", handler, transport=TrackingTransport(handler)) as client:
        assert client.open_exchange("Policy", "Synthetic question").step((RETRIEVE,)).call.id == "call-1"
    assert closed == [True]


@pytest.mark.parametrize("provider", ["gemini", "openai"])
@pytest.mark.parametrize("depth", [10, 11])
@pytest.mark.parametrize("include_arrays", [False, True])
def test_portable_schema_container_depth(adapter, provider, depth, include_arrays):
    httpx, create = adapter
    schema, arguments = {"type": "string"}, "leaf"
    for level in range(depth, 0, -1):
        if include_arrays and level % 2 == 0:
            schema, arguments = {"type": "array", "items": schema}, [arguments]
        else:
            schema = {
                "type": "object", "properties": {"next": schema},
                "required": ["next"], "additionalProperties": False,
            }
            arguments = {"next": arguments}
    tool = ToolSpec(RETRIEVE.name, RETRIEVE.description, schema)
    requests = []
    reply = (
        _gemini_reply(_gemini_part(args=arguments))
        if provider == "gemini" else _openai_reply(_openai_call(args=json.dumps(arguments)))
    )

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=reply)

    with create(provider, handler) as client:
        exchange = client.open_exchange("Policy", "Synthetic question")
        if depth == 10:
            assert exchange.step((tool,)).call.arguments == arguments
        else:
            with pytest.raises(ProviderError, match="configuration"):
                exchange.step((tool,))
    assert len(requests) == (1 if depth == 10 else 0)
