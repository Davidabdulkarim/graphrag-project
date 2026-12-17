"""Provider-independent disclosure policy and a strictly in-memory exchange."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
import json

from graphrag.authorization.contracts import AccessPurpose, InformationClass, utc_interval
from graphrag.authorization.policy import has_purpose_role
from graphrag.identity import ExecutionMode, RequestContext
from graphrag.llm.contracts import (
    Exchange, MAX_REQUEST_BYTES, ModelStep, ProviderError, SUBMIT_ANSWER, ToolCall, ToolResult, ToolSpec,
)


def _aware(value: datetime) -> bool:
    return type(value) is datetime and value.utcoffset() is not None


@dataclass(frozen=True, slots=True)
class ProviderDestination:
    provider: str
    model: str
    deployment: str

    def __post_init__(self):
        if not all(type(v) is str and v.strip() for v in (self.provider, self.model, self.deployment)):
            raise ValueError("Invalid destination.")


@dataclass(frozen=True, slots=True)
class ProviderApproval:
    destination: ProviderDestination
    purpose: AccessPurpose
    classes: frozenset[InformationClass]
    valid_from: datetime
    valid_until: datetime

    def __post_init__(self):
        if (type(self.destination) is not ProviderDestination or type(self.purpose) is not AccessPurpose
                or type(self.classes) is not frozenset or any(type(c) is not InformationClass for c in self.classes)):
            raise ValueError("Invalid processing approval.")
        start, end = utc_interval(self.valid_from, self.valid_until)
        object.__setattr__(self, "valid_from", start)
        object.__setattr__(self, "valid_until", end)


@dataclass(frozen=True, slots=True)
class DisclosureRequest:
    destination: ProviderDestination
    purpose: AccessPurpose
    classifications: tuple[InformationClass | None, ...]


class DisclosureDecision(StrEnum):
    ALLOW = "allow"
    INVALID = "invalid"
    UNCLASSIFIED = "unclassified"
    RESTRICTED = "restricted"
    NO_APPROVAL = "no_approval"


def evaluate_disclosure(context: RequestContext, request: DisclosureRequest, approval: ProviderApproval | None,
                        *, now: datetime) -> DisclosureDecision:
    """An ALLOW is a policy decision only. It never grants access to a transport."""
    if (type(context) is not RequestContext or context.mode is not ExecutionMode.ENTERPRISE
            or not _aware(now) or not context.created_at <= now < context.principal.valid_until
            or type(request) is not DisclosureRequest or type(request.destination) is not ProviderDestination
            or not has_purpose_role(context.principal.roles, request.purpose)):
        return DisclosureDecision.INVALID
    levels = request.classifications
    if type(levels) is not tuple or not levels or any(type(c) is not InformationClass for c in levels):
        return DisclosureDecision.UNCLASSIFIED
    if any(c not in (InformationClass.INTERNAL, InformationClass.RESTRICTED) for c in levels):
        return DisclosureDecision.RESTRICTED
    if (type(approval) is not ProviderApproval or approval.destination != request.destination
            or approval.purpose is not request.purpose or not approval.valid_from <= now < approval.valid_until
            or not approval.classes.issuperset(levels)):
        return DisclosureDecision.NO_APPROVAL
    return DisclosureDecision.ALLOW


def _encode(value) -> bytes:
    try:
        data = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    except (TypeError, ValueError, RecursionError):
        raise ProviderError("protocol") from None
    if len(data) > MAX_REQUEST_BYTES:
        raise ProviderError("request_limit")
    return data


def _packet(tools: tuple[ToolSpec, ...], result: ToolResult | None) -> bytes:
    declarations = [(t.name, t.description, t.parameters) for t in tools]
    evidence = (result.call_id, result.name, result.payload) if result else None
    return _encode([declarations, evidence])


@dataclass(frozen=True, slots=True, repr=False)
class OfflineScript:
    """A per-question sequence of native tool calls, followed by deterministic citations.

    No endpoint, client or caller-provided transport is accepted. A destination
    simulates external disclosure checks. None selects internal synthetic testing.
    """
    calls: tuple[ToolCall, ...]
    destination: ProviderDestination | None = None

    def __post_init__(self):
        if (type(self.calls) is not tuple or any(type(c) is not ToolCall for c in self.calls)
                or (self.destination is not None and type(self.destination) is not ProviderDestination)):
            raise ValueError("Invalid offline script.")


@dataclass(frozen=True, slots=True)
class _Part:
    data: bytes = field(repr=False)
    levels: tuple[InformationClass | None, ...]


class GovernedExchange(Exchange):
    """Single-use exchange. Preflight precedes request accounting in the chat loop."""

    def __init__(self, instructions: str, user_context: str, calls, classify: Callable,
                 check: Callable[[tuple[InformationClass | None, ...]], None]):
        super().__init__()
        self._calls = calls
        self._classify = classify
        self._check = check
        self._history = [_Part(_encode([instructions, user_context]), (InformationClass.INTERNAL,))]
        self._refs: dict[str, None] = {}
        self._ready = None

    def preflight(self, tools: tuple[ToolSpec, ...], result: ToolResult | None, levels: tuple) -> None:
        if self._closed or self._ready is not None:
            raise ProviderError("protocol")
        try:
            self._history.append(_Part(_packet(tools, result), levels))
            if sum(len(p.data) for p in self._history) > MAX_REQUEST_BYTES:
                raise ProviderError("request_limit")
            self._check(tuple(level for part in self._history for level in part.levels))
        except BaseException:
            self.close()
            raise
        self._ready = self._history[-1].data

    def close(self):
        self._closed = True
        self._history.clear()
        self._refs.clear()
        self._ready = self._pending = self._calls = self._check = self._classify = None

    def _request(self, tools, result, timeout):
        if self._ready != _packet(tools, result):
            raise ProviderError("protocol")
        self._ready = None
        if result is not None:
            for row in result.payload.get("records", ()):
                self._refs[row["evidence_ref"]] = None
        call = next(self._calls, None)
        if call is None:
            refs = list(self._refs)
            excerpts = "Current mode is excerpts." in tools[-1].description
            call_id = "terminal"
            suffix = 0
            while call_id in self._call_ids:
                suffix += 1
                call_id = f"terminal-{suffix}"
            call = ToolCall(call_id, SUBMIT_ANSWER, {
                "status": "answered" if refs else "insufficient_evidence",
                "statements": [{"text": "Recorded evidence", "evidence_refs": refs}] if refs and not excerpts else [],
                "excerpt_refs": refs if excerpts else [],
            })
        data = _encode([call.id, call.name, call.arguments])
        self._history.append(_Part(data, (self._classify(data.decode()),)))
        return ModelStep(call)
