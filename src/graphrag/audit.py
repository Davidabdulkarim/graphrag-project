"""Bounded C3 audit records for trusted offline integrations."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from queue import Empty, SimpleQueue
from threading import Lock
from typing import TYPE_CHECKING, Iterator, Protocol
from uuid import UUID, uuid4

if TYPE_CHECKING:
    from graphrag.authorization.contracts import AccessPurpose, InformationClass, Operation


class AuditUnavailable(RuntimeError):
    def __init__(self):
        super().__init__("Required audit capacity unavailable.")


class AuditEventType(StrEnum):
    OPEN = "open"
    IDENTITY = "identity"
    QUESTION = "question"
    RELEASE_BLOCKED = "release_blocked"
    RESET = "reset"
    CLOSE = "close"
    BIND = "bind"
    SESSION = "session"
    RETRIEVAL = "retrieval"
    DISCLOSURE = "disclosure"
    PROVIDER_STEP = "offline_step"
    BUILD = "build"
    REPLAY = "replay"
    REBUILD = "rebuild"
    VERIFY = "verify"
    ACTIVATE = "activate"
    WITHDRAW = "withdraw"
    RECONCILE = "reconcile"


class AuditOutcome(StrEnum):
    SUCCESS = "success"
    DENIED = "denied"
    FAILED = "failed"
    CANCELLED = "cancelled"
    PARTIAL = "partial"
    UNKNOWN = "unknown"


class AuditReason(StrEnum):
    IDENTITY = "identity"
    AUTHORITY = "authority"
    SCOPE = "scope"
    PUBLICATION = "publication"
    SCHEMA = "schema"
    DATABASE = "database"
    INVALID = "invalid"
    UNCLASSIFIED = "unclassified"
    RESTRICTED = "restricted"
    NO_APPROVAL = "no_approval"
    CAPACITY = "capacity"
    RESOURCE_LIMIT = "resource_limit"
    CONFIRMED = "confirmed"
    UNCHANGED = "unchanged"
    CONFLICT = "conflict"


@dataclass(frozen=True, slots=True)
class ConfigurationReference:
    configuration_version: int
    policy_version: int

    def __post_init__(self):
        if any(type(n) is not int or not 1 <= n < 2**63
               for n in (self.configuration_version, self.policy_version)):
            raise ValueError("Invalid governance version.")


@dataclass(frozen=True, slots=True, repr=False)
class AuditEvent:
    kind: AuditEventType
    reference: ConfigurationReference
    outcome: AuditOutcome
    event_id: UUID = field(default_factory=uuid4)
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_version: int = field(default=1, init=False)
    reason: AuditReason | None = None
    request_id: UUID | None = None
    conversation_id: UUID | None = None
    publication_id: UUID | None = None
    previous_id: UUID | None = None
    expected_revision: int | None = None
    revision: int | None = None
    purpose: AccessPurpose | None = None
    operation: Operation | None = None
    classification: InformationClass | None = None

    def __post_init__(self):
        from graphrag.authorization.contracts import AccessPurpose, InformationClass, Operation

        if (type(self.kind) is not AuditEventType or type(self.reference) is not ConfigurationReference
                or type(self.outcome) is not AuditOutcome or type(self.started_at) is not datetime
                or self.started_at.tzinfo is not UTC or type(self.event_id) is not UUID or not self.event_id.int):
            raise ValueError("Invalid audit event.")
        for value in (self.request_id, self.conversation_id, self.publication_id, self.previous_id):
            if value is not None and (type(value) is not UUID or not value.int):
                raise ValueError("Invalid audit correlation.")
        for value in (self.expected_revision, self.revision):
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError("Invalid audit revision.")
        for value, expected in ((self.reason, AuditReason), (self.purpose, AccessPurpose),
                                (self.operation, Operation), (self.classification, InformationClass)):
            if value is not None and type(value) is not expected:
                raise ValueError("Invalid audit category.")
        kind = AuditEventType
        lifecycle = self.kind in (kind.BUILD, kind.REPLAY, kind.REBUILD, kind.VERIFY,
                                  kind.ACTIVATE, kind.WITHDRAW, kind.RECONCILE)
        if ((lifecycle and any(v is not None for v in (self.request_id, self.conversation_id, self.purpose)))
                or (self.publication_id is not None and self.kind in (kind.OPEN, kind.IDENTITY, kind.RESET, kind.CLOSE))
                or (self.previous_id is not None and self.kind is not kind.REBUILD)
                or (self.operation is not None and self.kind is not kind.RETRIEVAL)
                or (self.classification is not None and self.kind not in (kind.RETRIEVAL, kind.DISCLOSURE))
                or ((self.expected_revision is not None or self.revision is not None)
                    and self.kind not in (kind.ACTIVATE, kind.WITHDRAW, kind.RECONCILE))):
            raise ValueError("Inapplicable audit field.")


class _Journal(Protocol):
    def _reserve(self, event: AuditEvent, protective: bool) -> bool: ...
    def _commit(self, event: AuditEvent) -> None: ...


class InMemoryAuditJournal:
    """Append in completion order. Access to this object requires explicit OPS approval."""

    def __init__(self, capacity: int):
        if type(capacity) is not int or capacity <= 0:
            raise ValueError("Invalid audit capacity.")
        self._capacity = capacity
        self._lock = Lock()
        self._claimed = self._lost = 0
        self._completed: SimpleQueue[AuditEvent] = SimpleQueue()
        self._events: list[AuditEvent] = []

    def snapshot(self) -> tuple[AuditEvent, ...]:
        with self._lock:
            while True:
                try:
                    self._events.append(self._completed.get_nowait())
                except Empty:
                    return tuple(self._events)

    @property
    def lost(self) -> int:
        with self._lock:
            return self._lost

    def _reserve(self, event: AuditEvent, protective: bool) -> bool:
        with self._lock:
            if self._claimed >= self._capacity:
                self._lost += 1
                if protective:
                    return False
                raise AuditUnavailable()
            self._claimed += 1
            return True

    def _commit(self, event: AuditEvent) -> None:
        # Every slot was permanently claimed before the operation. Completion cannot
        # wait behind a large snapshot between the final freshness check and release.
        self._completed.put(event)


class _Reservation:
    __slots__ = ("_event",)

    def __init__(self, event: AuditEvent):
        self._event = event

    @property
    def event(self) -> AuditEvent:
        return self._event

    def finish(self, outcome: AuditOutcome, reason: AuditReason | None = None, **correlation) -> None:
        if correlation.keys() - {"request_id", "publication_id", "revision", "classification"}:
            raise ValueError("Invalid audit completion.")
        self._event = replace(self.event, outcome=outcome, reason=reason, **correlation)


@dataclass(frozen=True, slots=True, repr=False)
class AuditRecorder:
    """Write capability pinned to one trusted configuration for its lifetime."""

    _journal: _Journal
    reference: ConfigurationReference

    def __post_init__(self):
        if type(self.reference) is not ConfigurationReference:
            raise ValueError("Invalid audit configuration.")
        if type(self._journal) is not InMemoryAuditJournal:
            # Keep the optional persistence stack out of ordinary CLI and offline imports.
            try:
                from .persistence.activity import PostgresAuditJournal
            except ImportError:
                raise ValueError("Invalid audit configuration.") from None
            if type(self._journal) is not PostgresAuditJournal:
                raise ValueError("Invalid audit configuration.")

    @contextmanager
    def record(self, kind: AuditEventType, **fields) -> Iterator[_Reservation]:
        if fields.keys() - {"request_id", "conversation_id", "publication_id", "previous_id",
                            "expected_revision", "purpose", "operation", "classification"}:
            raise ValueError("Invalid audit field.")
        ticket = _Reservation(AuditEvent(kind, self.reference, AuditOutcome.UNKNOWN, **fields))
        protective = kind in (AuditEventType.WITHDRAW, AuditEventType.CLOSE, AuditEventType.RESET,
                              AuditEventType.RECONCILE, AuditEventType.RELEASE_BLOCKED)
        reserved = self._journal._reserve(ticket.event, protective)
        try:
            yield ticket
        except AuditUnavailable:
            ticket.finish(AuditOutcome.DENIED, AuditReason.CAPACITY)
            raise
        except Exception:
            if ticket.event.outcome is AuditOutcome.UNKNOWN and ticket.event.reason is None:
                ticket.finish(AuditOutcome.FAILED)
            raise
        finally:
            if reserved:
                self._journal._commit(ticket.event)
