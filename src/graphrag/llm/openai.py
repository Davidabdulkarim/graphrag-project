"""Stateless native function calling through OpenAI Responses."""

import json
from typing import Any

import httpx
from openai import APIConnectionError, APIError, APIStatusError, APITimeoutError, OpenAI
from openai.types.responses import (
    Response, ResponseFunctionToolCall, ResponseFunctionToolCallParam, ResponseOutputMessage,
    ResponseOutputMessageParam, ResponseOutputRefusal, ResponseOutputText, ResponseReasoningItem,
    ResponseReasoningItemParam, ResponseUsage,
)
from pydantic import TypeAdapter, ValidationError
from pydantic_core import PydanticSerializationError

from graphrag.config import LLMSettings

from . import _FACTORY_AUTHORIZATION
from ._transport import provider_http_client, quiet_sdk_logs, transport_category
from .contracts import (
    MAX_OUTPUT_TOKENS, SUBMIT_ANSWER, Exchange, ModelStep, ProviderError, ToolCall, ToolResult,
    ToolSpec, decode_json, snapshot_json_object, status_category, validate_exchange_text,
    validate_tool_arguments,
)

_HOST = "api.openai.com"
_FAILED_RESPONSE_CATEGORIES = {
    "rate_limit_exceeded": "quota",
    "invalid_prompt": "model_or_configuration",
    "vector_store_timeout": "timeout",
}
_REPLAY_INPUTS = {
    ResponseOutputMessage: TypeAdapter(ResponseOutputMessageParam),
    ResponseReasoningItem: TypeAdapter(ResponseReasoningItemParam),
    ResponseFunctionToolCall: TypeAdapter(ResponseFunctionToolCallParam),
}


def _validate_response_status(envelope: dict[str, Any]) -> None:
    status = envelope.get("status")
    error = envelope.get("error")
    details = envelope.get("incomplete_details")
    if details is not None and status != "incomplete":
        raise ProviderError("protocol")
    if status == "failed":
        code = error.get("code") if isinstance(error, dict) else None
        category = "service"
        if isinstance(code, str):
            category = _FAILED_RESPONSE_CATEGORIES.get(code, category)
        raise ProviderError(category)
    if error is not None:
        raise ProviderError("protocol")
    if status == "completed":
        return
    if status == "incomplete":
        if details is not None:
            if not isinstance(details, dict) or details.get("reason") not in (
                None, "max_output_tokens", "content_filter"
            ):
                raise ProviderError("protocol")
            if details.get("reason") == "content_filter":
                raise ProviderError("refusal")
        raise ProviderError("incomplete")
    if status in ("queued", "in_progress", "cancelled"):
        raise ProviderError("incomplete")
    raise ProviderError("protocol")


class _OpenAIProvider:
    @quiet_sdk_logs()
    def __init__(
        self, settings: LLMSettings, transport: httpx.BaseTransport | None = None,
        *, _authorization: object | None = None,
    ):
        if _authorization is not _FACTORY_AUTHORIZATION:
            raise ProviderError("configuration")
        self._model = settings.model
        http_client = provider_http_client(_HOST, "/v1/responses", transport)
        try:
            self._client = OpenAI(
                api_key=settings.api_key.get_secret_value(),
                organization="",
                project="",
                webhook_secret="",
                base_url=f"https://{_HOST}/v1",
                max_retries=0,
                http_client=http_client,
            )
        except BaseException:
            http_client.close()
            raise

    def open_exchange(self, instructions: str, user_context: str) -> Exchange:
        return _OpenAIExchange(self._client, self._model, instructions, user_context)

    @quiet_sdk_logs()
    def close(self) -> None:
        self._client.close()


class _OpenAIExchange(Exchange):
    def __init__(self, client: OpenAI, model: str, instructions: str, user_context: str):
        super().__init__()
        validate_exchange_text(instructions, user_context)
        self._client = client
        self._model = model
        self._instructions = instructions
        self._history: list[dict[str, Any]] = [{"role": "user", "content": user_context}]

    def _request(
        self, tools: tuple[ToolSpec, ...], result: ToolResult | None, timeout: float
    ) -> ModelStep:
        if self._client.is_closed():
            raise ProviderError("transport")
        if result is not None:
            self._history.append({
                "type": "function_call_output",
                "call_id": result.call_id,
                "output": json.dumps(result.payload, allow_nan=False, separators=(",", ":")),
            })
        declarations = [
            {
                "type": "function", "name": tool.name, "description": tool.description,
                "parameters": tool.parameters, "strict": True,
            }
            for tool in tools
        ]
        choice = {"type": "function", "name": tools[0].name} if len(tools) == 1 else "required"
        with quiet_sdk_logs():
            try:
                raw = self._client.responses.with_raw_response.create(
                    model=self._model,
                    instructions=self._instructions,
                    input=self._history,
                    tools=declarations,
                    tool_choice=choice,
                    parallel_tool_calls=False,
                    store=False,
                    include=["reasoning.encrypted_content"],
                    max_output_tokens=MAX_OUTPUT_TOKENS,
                    timeout=timeout,
                )
                envelope = decode_json(raw.http_response.content)
                if (
                    not isinstance(envelope, dict) or envelope.get("object") != "response"
                    or not isinstance(envelope.get("output"), list)
                ):
                    raise ProviderError("protocol")
                _validate_response_status(envelope)
                reply = raw.parse()
            except APITimeoutError:
                raise ProviderError("timeout") from None
            except APIStatusError as exc:
                raise ProviderError(status_category(exc.status_code)) from None
            except APIConnectionError as exc:
                raise ProviderError(transport_category(exc) or "transport") from None
            except (APIError, ValueError, TypeError, AttributeError, RecursionError) as exc:
                raise ProviderError(transport_category(exc) or "protocol") from None

        if not isinstance(reply, Response):
            raise ProviderError("protocol")
        output = reply.output
        if not isinstance(output, list):
            raise ProviderError("protocol")
        for item in output:
            if type(item) not in _REPLAY_INPUTS:
                raise ProviderError("protocol")
            if getattr(item, "status", None) in ("in_progress", "incomplete"):
                raise ProviderError("protocol")
            if isinstance(item, ResponseOutputMessage):
                if not isinstance(item.content, list) or any(
                    not isinstance(part, (ResponseOutputText, ResponseOutputRefusal))
                    for part in item.content
                ):
                    raise ProviderError("protocol")
                if any(isinstance(part, ResponseOutputRefusal) for part in item.content):
                    raise ProviderError("refusal")
        calls = [item for item in output if isinstance(item, ResponseFunctionToolCall)]
        if len(calls) != 1:
            raise ProviderError("protocol")
        call = calls[0]
        if (
            not isinstance(call.name, str) or not call.name.strip()
            or not isinstance(call.call_id, str) or not call.call_id.strip()
            or call.status not in (None, "completed")
        ):
            raise ProviderError("protocol")
        try:
            arguments = decode_json(call.arguments)
        except (TypeError, ValueError, RecursionError):
            raise ProviderError("protocol") from None
        arguments = validate_tool_arguments(call.name, arguments, tools)
        usage = reply.usage
        if usage is not None and (
            not isinstance(usage, ResponseUsage)
            or any(type(count) is not int or count < 0 for count in (usage.input_tokens, usage.output_tokens))
        ):
            raise ProviderError("protocol")
        history = []
        try:
            for item in output:
                payload = item.model_dump(mode="json", exclude_none=True, warnings="error")
                # The SDK can construct output items with missing fields.
                type(item).model_validate(payload, strict=True)
                if isinstance(item, (ResponseOutputMessage, ResponseReasoningItem)) and not payload["id"].strip():
                    raise ProviderError("protocol")
                if call.name != SUBMIT_ANSWER and isinstance(item, ResponseReasoningItem):
                    encrypted_content = payload.get("encrypted_content")
                    if not isinstance(encrypted_content, str) or not encrypted_content.strip():
                        raise ProviderError("protocol")
                # Project through the input type and materialize its lazy nested iterables.
                replay_type = _REPLAY_INPUTS[type(item)]
                replay = replay_type.validate_python(payload, strict=True, extra="ignore")
                replay = replay_type.dump_python(replay, mode="json", exclude_none=True, warnings="error")
                history.append(snapshot_json_object(replay))
        except (PydanticSerializationError, ValidationError):
            raise ProviderError("protocol") from None
        self._history.extend(history)
        return ModelStep(
            ToolCall(call.call_id, call.name, arguments),
            usage.input_tokens if usage else None,
            usage.output_tokens if usage else None,
        )
