"""At-least-once delivery of completed C3 events, one bounded claim at a time."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from graphrag.audit import (
    AuditEvent, AuditEventType, AuditOutcome, AuditReason, AuditUnavailable, ConfigurationReference,
)
from graphrag.authorization.contracts import AccessPurpose, InformationClass, Operation


class AuditReceiver(Protocol):
    def accept(self, event: AuditEvent) -> UUID:
        """Acknowledge this exact event only after durable, idempotent acceptance."""
        ...


class DeliveryError(RuntimeError):
    def __init__(self):
        super().__init__("Audit delivery unconfirmed.")


def _decode(payload: dict) -> AuditEvent:
    data = payload.copy()
    if data.pop("schema_version") != 1:
        raise ValueError("Unsupported audit schema.")
    reference = ConfigurationReference(data.pop("configuration_version"), data.pop("policy_version"))
    stamp = datetime.fromisoformat(data.pop("started_at"))
    if stamp.tzinfo is None:
        raise ValueError("Missing UTC offset.")
    for name, convert in (
        ("kind", AuditEventType), ("outcome", AuditOutcome), ("reason", AuditReason),
        ("purpose", AccessPurpose), ("classification", InformationClass), ("operation", Operation),
        ("event_id", UUID), ("publication_id", UUID), ("previous_id", UUID),
        ("request_id", UUID), ("conversation_id", UUID),
    ):
        if data.get(name) is not None:
            data[name] = convert(data[name])
    if not data.get("event_id"):
        raise ValueError("Missing event ID.")
    return AuditEvent(**data, reference=reference, started_at=stamp.astimezone(UTC))


def deliver_one(engine: Engine, receiver: AuditReceiver) -> bool:
    """False means nothing due. A lost acknowledgement permits a later retry."""
    try:
        with engine.begin() as conn:
            claim = conn.execute(text("SELECT * FROM audit.claim()")).one_or_none()
            if claim is None:
                return False
        # Commit the lease before decoding. A malformed record must not block
        # every later event, and must never be acknowledged by the receiver.
        event = _decode(claim.payload)
    except (SQLAlchemyError, ValueError, TypeError, KeyError, AttributeError):
        raise DeliveryError() from None

    # No database transaction, application lock or connection held during delivery.
    try:
        receipt = receiver.accept(event)
        accepted = type(receipt) is UUID and receipt == event.event_id
    except Exception:
        accepted = False
    try:
        with engine.begin() as conn:
            settled = conn.execute(text("SELECT audit.settle(:event,:claim,:accepted)"),
                                   dict(event=event.event_id, claim=claim.claim_id,
                                        accepted=accepted)).scalar_one()
    except SQLAlchemyError:
        raise DeliveryError() from None
    if not accepted or not settled:
        raise DeliveryError()
    return True


@dataclass(frozen=True, slots=True)
class AuditMetrics:
    slots: int
    claimed: int
    lost: int
    unfinished: int
    backlog: int
    expired_claims: int
    failures: int

    def alarms(self, previous: "AuditMetrics | None", *, unconfirmed: int) -> frozenset[str]:
        """Local inspection signals. Compare samples from the same store and writer."""
        signals = set()
        if self.claimed >= self.slots:
            signals.add("saturated")
        elif self.claimed * 5 >= self.slots * 4:
            signals.add("capacity_warning")
        if self.lost > (previous.lost if previous else 0):
            signals.add("admission_loss")
        if unconfirmed:
            signals.add("storage_unconfirmed")
        if self.expired_claims:
            signals.add("lease_expired")
        if self.failures > (previous.failures if previous else 0):
            signals.add("delivery_failure")
        if previous and self.backlog and self.backlog >= previous.backlog:
            signals.add("backlog_not_falling")
        return frozenset(signals)


def metrics(engine: Engine) -> AuditMetrics:
    """Aggregate counters only. Requires the restricted inspection role."""
    try:
        with engine.connect() as conn:
            row = conn.execute(text("SELECT * FROM audit.metrics")).mappings().one()
            return AuditMetrics(**{k: int(v) for k, v in row.items()})
    except SQLAlchemyError:
        raise AuditUnavailable() from None
