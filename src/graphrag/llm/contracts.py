"""Provider-neutral messages for a single question's native tool exchange."""

from copy import deepcopy
from dataclasses import dataclass
import json
from math import isfinite
import re
from typing import Any, Protocol

MAX_REQUEST_BYTES = 32 * 1024
MAX_OUTPUT_TOKENS = 1536
MAX_TIMEOUT_SECONDS = 15.0
SUBMIT_ANSWER = "submit_answer"
_PORTABLE_TOOL_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}")
_MAX_TOOL_SCHEMA_DEPTH = 10


class ProviderError(RuntimeError):
    """A controlled provider failure suitable for an application diagnostic."""

    def __init__(self, category: str, *, hint: str | None = None, provider: str | None = None):
        self.category = category
        self.provider = provider
        message = f"Model request failed ({category})."
        super().__init__(f"{message} {hint}" if hint else message)


@dataclass(frozen=True)
class ToolSpec:
    """A native tool with an inline, closed-object schema portable across providers."""

    name: str
    description: str
    parameters: dict[str, Any]


_SCALAR_TYPES = {"string": (str,), "boolean": (bool,), "integer": (int,), "number": (int, float)}


def _portable_schema(schema: object) -> bool:
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return False
    pending = [(schema, 1)]
    enum_count = 0
    while pending:
        node, depth = pending.pop()
        if not isinstance(node, dict) or not isinstance(node.get("type"), str):
            return False
        if "description" in node and not isinstance(node["description"], str):
            return False
        kind = node["type"]
        if kind in ("object", "array") and depth > _MAX_TOOL_SCHEMA_DEPTH:
            return False
        fields = node.keys() - {"type", "description"}
        if kind == "object":
            properties = node.get("properties")
            required = node.get("required")
            if not (
                fields == {"properties", "required", "additionalProperties"}
                and node["additionalProperties"] is False
                and isinstance(properties, dict)
                and isinstance(required, list)
                and all(isinstance(name, str) for name in required)
                and len(required) == len(properties)
                and set(required) == properties.keys()
            ):
                return False
            pending.extend((child, depth + 1) for child in properties.values())
        elif kind == "array":
            if fields != {"items"}:
                return False
            pending.append((node["items"], depth + 1))
        elif kind not in _SCALAR_TYPES:
            return False
        elif fields:
            values = node.get("enum")
            if fields != {"enum"} or not isinstance(values, list) or not values:
                return False
            enum_count += len(values)
            if enum_count > 1000 or not all(
                type(value) in _SCALAR_TYPES[kind]
                and (not isinstance(value, float) or isfinite(value))
                for value in values
            ):
                return False
            if len(set(values)) != len(values):
                return False
            if kind == "string" and len(values) > 250 and sum(map(len, values)) > 15_000:
                return False
    return True


def validate_tool_arguments(
    name: str, arguments: object, tools: tuple[ToolSpec, ...]
) -> dict[str, Any]:
    """Validate a reply against the same portable declaration sent to the model."""
    spec = next((tool for tool in tools if tool.name == name), None)
    if spec is None:
        raise ProviderError("protocol")
    arguments = snapshot_json_object(arguments)
    pending = [(spec.parameters, arguments)]
    while pending:
        schema, value = pending.pop()
        kind = schema["type"]
        if kind == "object":
            properties = schema["properties"]
            if not isinstance(value, dict) or value.keys() != properties.keys():
                raise ProviderError("protocol")
            pending.extend((child, value[key]) for key, child in properties.items())
        elif kind == "array":
            if not isinstance(value, list):
                raise ProviderError("protocol")
            pending.extend((schema["items"], item) for item in value)
        else:
            # JSON Schema treats finite whole numbers such as 1.0 as integers.
            integral_float = kind == "integer" and type(value) is float and value.is_integer()
            if type(value) not in _SCALAR_TYPES[kind] and not integral_float:
                raise ProviderError("protocol")
            if "enum" in schema and value not in schema["enum"]:
                raise ProviderError("protocol")
    return arguments


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    name: str
    payload: dict[str, Any]


def _copy_json_value(value: Any) -> Any:
    kind = type(value)
    if kind is dict:
        snapshot = {}
        for key, child in value.items():
            if type(key) is not str:
                raise ProviderError("protocol")
            snapshot[key] = _copy_json_value(child)
        return snapshot
    if kind is list:
        return [_copy_json_value(child) for child in value]
    if value is not None and kind not in (str, bool, int, float):
        raise ProviderError("protocol")
    return value


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate object members before the JSON decoder can discard them."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field.")
        result[key] = value
    return result


def _invalid_json_constant(_value: str) -> None:
    raise ValueError("Invalid JSON number.")


def decode_json(value: bytes | str) -> Any:
    """Parse UTF-8 JSON with unique member names and standard number syntax."""
    if isinstance(value, bytes):
        value = value.decode("utf-8-sig")
    return json.loads(
        value, object_pairs_hook=_unique_json_object, parse_constant=_invalid_json_constant
    )


def validate_exchange_text(instructions: str, user_context: str) -> None:
    for text in (instructions, user_context):
        if not isinstance(text, str):
            raise ProviderError("configuration")
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            raise ProviderError("configuration") from None


def snapshot_json_object(value: object) -> dict[str, Any]:
    """Return an owned JSON object without implicit Python-to-JSON coercions."""
    if type(value) is not dict:
        raise ProviderError("protocol")
    try:
        snapshot = _copy_json_value(value)
        json.dumps(snapshot, allow_nan=False, ensure_ascii=False).encode("utf-8")
        return snapshot
    except (ValueError, RecursionError):
        raise ProviderError("protocol") from None


@dataclass(frozen=True)
class ModelStep:
    call: ToolCall
    input_tokens: int | None = None
    output_tokens: int | None = None


class Exchange:
    """Validate native turn sequencing before exposing a call or sending a result."""

    def __init__(self):
        self._pending: ToolCall | None = None
        self._call_ids: set[str] = set()
        self._closed = False

    def step(
        self,
        tools: tuple[ToolSpec, ...],
        result: ToolResult | None = None,
        *,
        timeout: float = MAX_TIMEOUT_SECONDS,
    ) -> ModelStep:
        """Advance the exchange with HTTP phase timeouts capped at 15 seconds.

        Total elapsed time can exceed the timeout while network operations make progress.
        """
        if self._closed:
            raise ProviderError("protocol")
        # A failed exchange cannot resume or retry an uncertain outbound request.
        self._closed = True
        if (
            type(timeout) not in (int, float) or timeout <= 0
            or (type(timeout) is float and not isfinite(timeout))
        ):
            raise ProviderError("timeout")
        # Use the same declarations for request serialization and reply validation.
        try:
            tools = deepcopy(tools)
        except RecursionError:
            raise ProviderError("configuration") from None
        if any(not isinstance(tool.name, str) or not _PORTABLE_TOOL_NAME.fullmatch(tool.name) for tool in tools):
            raise ProviderError("configuration")
        allowed = {tool.name for tool in tools}
        if not allowed or len(allowed) != len(tools):
            raise ProviderError("configuration")
        for tool in tools:
            if not isinstance(tool.description, str) or not _portable_schema(tool.parameters):
                raise ProviderError("configuration")
            try:
                snapshot_json_object({"description": tool.description, "parameters": tool.parameters})
            except ProviderError:
                raise ProviderError("configuration") from None
        if self._pending is None:
            if result is not None:
                raise ProviderError("protocol")
        elif result is None or (result.call_id, result.name) != (self._pending.id, self._pending.name):
            raise ProviderError("protocol")

        if result is not None:
            result = ToolResult(result.call_id, result.name, snapshot_json_object(result.payload))
        step = self._request(tools, result, float(min(timeout, MAX_TIMEOUT_SECONDS)))
        call = step.call
        if (
            not isinstance(call.id, str) or not call.id.strip() or call.id in self._call_ids
            or not isinstance(call.name, str) or call.name not in allowed
        ):
            raise ProviderError("protocol")
        if not isinstance(call.arguments, dict):
            raise ProviderError("protocol")
        self._call_ids.add(call.id)
        self._pending = call
        self._closed = call.name == SUBMIT_ANSWER
        return step

    def _request(
        self, tools: tuple[ToolSpec, ...], result: ToolResult | None, timeout: float
    ) -> ModelStep:
        raise NotImplementedError


class Provider(Protocol):
    def open_exchange(self, instructions: str, user_context: str) -> Exchange: ...

    def close(self) -> None: ...


def status_category(status: int | None) -> str:
    if status in (401, 403):
        return "authentication"
    if status == 429:
        return "quota"
    if status in (408, 504):
        return "timeout"
    if status in (400, 404, 422):
        return "model_or_configuration"
    return "service"
