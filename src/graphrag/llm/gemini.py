"""Stateless native function calling through the Gemini Developer API."""

from enum import Enum
from typing import Any

import httpx
from google import genai
from google.genai import errors, types
from google.genai.client import DebugConfig

from graphrag.config import DEFAULT_GEMINI_MODEL, LLMSettings

from . import _FACTORY_AUTHORIZATION
from ._transport import provider_http_client, quiet_sdk_logs, transport_category
from .contracts import (
    MAX_OUTPUT_TOKENS, SUBMIT_ANSWER, Exchange, ModelStep, ProviderError, ToolCall, ToolResult,
    ToolSpec, decode_json, snapshot_json_object, status_category, validate_exchange_text,
    validate_tool_arguments,
)

_HOST = "generativelanguage.googleapis.com"
_SEQUENTIAL_TOOL_INSTRUCTION = (
    "Make exactly one tool call per response. "
    "If another call is needed, wait for the current tool result before making it."
)
_PART_FIELDS = {"text", "functionCall", "thought", "thoughtSignature", "partMetadata"}
_TOKEN_FIELDS = ("promptTokenCount", "candidatesTokenCount", "thoughtsTokenCount")
_REFUSAL_REASONS = {
    types.FinishReason.SAFETY, types.FinishReason.RECITATION,
    types.FinishReason.BLOCKLIST, types.FinishReason.PROHIBITED_CONTENT,
    types.FinishReason.SPII, types.FinishReason.ESCALATION,
    types.FinishReason.IMAGE_SAFETY, types.FinishReason.IMAGE_PROHIBITED_CONTENT,
    types.FinishReason.IMAGE_RECITATION,
}
_PROTOCOL_REASONS = {
    types.FinishReason.UNEXPECTED_TOOL_CALL, types.FinishReason.MALFORMED_FUNCTION_CALL,
    types.FinishReason.MISSING_THOUGHT_SIGNATURE, types.FinishReason.MALFORMED_RESPONSE,
}


def _is_invalid_key_response(body: object) -> bool:
    error = body.get("error") if isinstance(body, dict) else None
    details = error.get("details") if isinstance(error, dict) else None
    return isinstance(details, list) and any(
        isinstance(detail, dict)
        and detail.get("@type") == "type.googleapis.com/google.rpc.ErrorInfo"
        and detail.get("domain") == "googleapis.com"
        and detail.get("reason") == "API_KEY_INVALID"
        for detail in details
    )


def _response_object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProviderError("protocol")
    return value


def _validate_http_response(response: httpx.Response) -> None:
    # Preserve the HTTP status before the SDK attempts to parse error bodies.
    if response.status_code != 200:
        category = status_category(response.status_code)
        if response.status_code == 400:
            try:
                body = decode_json(response.read())
            except (httpx.DecodingError, ValueError, RecursionError):
                raise ProviderError(category) from None
            if _is_invalid_key_response(body):
                category = "authentication"
        raise ProviderError(category) from None
    try:
        response.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ProviderError("protocol") from None
    # The SDK reads response.text, so use the encoding we just validated.
    response.encoding = "utf-8-sig"


def _has_safety_block(body: dict[str, Any]) -> bool:
    ratings = body.get("safetyRatings")
    if ratings is None:
        return False
    if not isinstance(ratings, list):
        raise ProviderError("protocol")
    if any(isinstance(rating, dict) and rating.get("blocked") is True for rating in ratings):
        return True
    if any(
        not isinstance(rating, dict) or ("blocked" in rating and type(rating["blocked"]) is not bool)
        for rating in ratings
    ):
        raise ProviderError("protocol")
    return False


def _known_enum(value: object, enum_type: type[Enum]) -> Enum | None:
    if value is None:
        return None
    member = enum_type.__members__.get(value.upper()) if isinstance(value, str) else None
    if member is None:
        raise ProviderError("protocol") from None
    return member


def _decode_response(
    response: types.HttpResponse | None,
) -> tuple[types.Content, types.GenerateContentResponseUsageMetadata | None]:
    if response is None or response.body is None:
        raise ProviderError("protocol")
    body = _response_object(decode_json(response.body))
    if body.get("error") is not None:
        raise ProviderError("protocol")
    feedback = body.get("promptFeedback")
    if feedback is not None:
        feedback = _response_object(feedback)
        if _has_safety_block(feedback):
            raise ProviderError("refusal")
        block_reason = feedback.get("blockReason")
        if isinstance(block_reason, str) and block_reason.upper() == "BLOCK_REASON_UNSPECIFIED":
            block_reason = types.BlockedReason.BLOCKED_REASON_UNSPECIFIED.value
        block_reason = _known_enum(block_reason, types.BlockedReason)
        if block_reason not in (None, types.BlockedReason.BLOCKED_REASON_UNSPECIFIED):
            raise ProviderError("refusal")
    candidates = body.get("candidates")
    if not isinstance(candidates, list) or len(candidates) != 1:
        raise ProviderError("protocol")
    candidate = _response_object(candidates[0])
    if _has_safety_block(candidate):
        raise ProviderError("refusal")
    finish_reason = _known_enum(candidate.get("finishReason"), types.FinishReason)
    if finish_reason in _REFUSAL_REASONS:
        raise ProviderError("refusal")
    if finish_reason in _PROTOCOL_REASONS:
        raise ProviderError("protocol")
    if finish_reason != types.FinishReason.STOP:
        raise ProviderError("incomplete")
    if candidate.get("continuationToken") is not None:
        raise ProviderError("protocol")

    content = _response_object(candidate.get("content"))
    parts = content.get("parts")
    if content.get("role") != "model" or not isinstance(parts, list):
        raise ProviderError("protocol")
    native_parts = []
    for raw_part in parts:
        part = _response_object(raw_part)
        # Reject unsupported content before the SDK constructs any nested enums.
        if any(value is not None and key not in _PART_FIELDS for key, value in part.items()):
            raise ProviderError("protocol")
        has_text = part.get("text") is not None
        has_call = part.get("functionCall") is not None
        if has_text == has_call:
            raise ProviderError("protocol")
        thought = part.get("thought")
        if thought is not None and not isinstance(thought, bool):
            raise ProviderError("protocol")
        native_parts.append({key: value for key, value in part.items() if key in _PART_FIELDS})
    native_content = types.Content.model_validate({"role": "model", "parts": native_parts})
    raw_usage = body.get("usageMetadata")
    usage = None
    if raw_usage is not None:
        counters = _response_object(raw_usage)
        consumed = {key: counters[key] for key in _TOKEN_FIELDS if key in counters}
        if any(type(value) is not int or value < 0 for value in consumed.values()):
            raise ProviderError("protocol")
        usage = types.GenerateContentResponseUsageMetadata.model_validate(consumed)
    return native_content, usage


class _GeminiProvider:
    @quiet_sdk_logs()
    def __init__(
        self, settings: LLMSettings, transport: httpx.BaseTransport | None = None,
        *, _authorization: object | None = None,
    ):
        if _authorization is not _FACTORY_AUTHORIZATION:
            raise ProviderError("configuration")
        self._model = settings.model
        path = f"/v1/models/{self._model}:generateContent"
        self._http_client = provider_http_client(_HOST, path, transport)
        try:
            self._http_client.event_hooks["response"].append(_validate_http_response)
            # The SDK initializes TLS for async HTTP and WebSockets even for sync calls.
            tls = httpx.create_ssl_context(trust_env=False)
            self._client = genai.Client(
                enterprise=False,
                api_key=settings.api_key.get_secret_value(),
                debug_config=DebugConfig(client_mode=None, replays_directory=None, replay_id=None),
                http_options=types.HttpOptions(
                    base_url=f"https://{_HOST}",
                    api_version="v1",
                    retry_options=types.HttpRetryOptions(attempts=1),
                    httpx_client=self._http_client,
                    async_client_args={
                        "verify": tls,
                        "ssl": tls,
                        "trust_env": False,
                        "follow_redirects": False,
                        "transport": httpx.AsyncHTTPTransport(verify=tls, trust_env=False),
                    },
                ),
            )
        except BaseException:
            self._http_client.close()
            raise

    def open_exchange(self, instructions: str, user_context: str) -> Exchange:
        return _GeminiExchange(self._client, self._http_client, self._model, instructions, user_context)

    @quiet_sdk_logs()
    def close(self) -> None:
        try:
            self._client.close()
        finally:
            self._http_client.close()


def _output_tokens(usage: types.GenerateContentResponseUsageMetadata | None) -> int | None:
    if usage is None:
        return None
    counts = [
        count for count in (usage.candidates_token_count, usage.thoughts_token_count)
        if count is not None
    ]
    return sum(counts) if counts else None


class _GeminiExchange(Exchange):
    def __init__(
        self, client: genai.Client, http_client: httpx.Client, model: str,
        instructions: str, user_context: str,
    ):
        super().__init__()
        validate_exchange_text(instructions, user_context)
        self._client = client
        self._http_client = http_client
        self._model = model
        self._instructions = instructions
        self._history = [types.Content(role="user", parts=[types.Part(text=user_context)])]
        self._native_call_id: str | None = None

    def _request(
        self, tools: tuple[ToolSpec, ...], result: ToolResult | None, timeout: float
    ) -> ModelStep:
        if self._http_client.is_closed:
            raise ProviderError("transport")
        if result is not None:
            # Keep tool data separate from Gemini's output and error fields.
            response = types.FunctionResponse(
                id=self._native_call_id, name=result.name, response={"output": result.payload}
            )
            self._history.append(
                types.Content(role="user", parts=[types.Part(function_response=response)])
            )
        declarations = [
            types.FunctionDeclaration(
                name=tool.name, description=tool.description, parameters_json_schema=tool.parameters
            )
            for tool in tools
        ]
        thinking = (
            types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW)
            if self._model == DEFAULT_GEMINI_MODEL else None
        )
        config = types.GenerateContentConfig(
            should_return_http_response=True,
            system_instruction=f"{self._instructions}\n\n{_SEQUENTIAL_TOOL_INSTRUCTION}",
            tools=[types.Tool(function_declarations=declarations)],
            tool_config=types.ToolConfig(
                function_calling_config=types.FunctionCallingConfig(
                    mode=types.FunctionCallingConfigMode.ANY,
                    allowed_function_names=[tool.name for tool in tools],
                ),
            ),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            automatic_continuation=False,
            thinking_config=thinking,
            max_output_tokens=MAX_OUTPUT_TOKENS,
            http_options=types.HttpOptions(timeout=max(1, int(timeout * 1000))),
        )
        with quiet_sdk_logs():
            try:
                reply = self._client.models.generate_content(
                    model=self._model, contents=self._history, config=config
                )
                content, usage = _decode_response(reply.sdk_http_response)
            except errors.APIError as exc:
                raise ProviderError(status_category(exc.code)) from None
            except TimeoutError:
                raise ProviderError("timeout") from None
            except (ValueError, TypeError, AttributeError, RecursionError) as exc:
                raise ProviderError(transport_category(exc) or "protocol") from None
            except httpx.RequestError as exc:
                raise ProviderError(transport_category(exc) or "transport") from None

        calls = []
        for part in content.parts or ():
            if part.part_metadata is not None:
                snapshot_json_object(part.part_metadata)
            if part.text is not None:
                snapshot_json_object({"text": part.text})
            if part.function_call is not None:
                calls.append(part)
        if len(calls) != 1:
            raise ProviderError("protocol")
        call_part = calls[0]
        call = call_part.function_call
        if not call.name:
            raise ProviderError("protocol")
        if (
            call.name != SUBMIT_ANSWER
            and self._model.startswith(("gemini-3.", "gemini-3-", "gemini-4.", "gemini-4-"))
            and not call_part.thought_signature
        ):
            raise ProviderError("protocol")
        # The Developer API cannot replay Enterprise streaming fields.
        if call.partial_args is not None or call.will_continue is not None:
            raise ProviderError("protocol")
        if call.id is not None:
            if not call.id.strip():
                raise ProviderError("protocol")
            snapshot_json_object({"id": call.id})
        arguments = validate_tool_arguments(
            call.name, call.args if call.args is not None else {}, tools
        )
        self._native_call_id = call.id
        # Preserve provider parts intact, including opaque thought signatures.
        self._history.append(content)
        return ModelStep(
            ToolCall(call.id or f"gemini-local-{len(self._history)}", call.name, arguments),
            usage.prompt_token_count if usage else None,
            _output_tokens(usage),
        )
