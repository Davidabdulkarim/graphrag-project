"""Durable publication admission. This capability never exposes journal reads."""

from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

from graphrag.audit import (
    AuditEvent, AuditEventType as Kind, AuditOutcome as Outcome, AuditReason as Reason,
    AuditUnavailable, ConfigurationReference, _Reservation,
)

_LIFECYCLE = {Kind.BUILD, Kind.REBUILD, Kind.REPLAY, Kind.VERIFY, Kind.ACTIVATE,
              Kind.WITHDRAW, Kind.RECONCILE}


class Ticket(_Reservation):
    def __init__(self, event: AuditEvent, reserved: bool):
        super().__init__(event)
        self.pending = reserved
        self.standalone = True

    def require_transaction(self) -> None:
        """Only explicit completion may close this admission, even on interruption."""
        self.standalone = False

    def complete_in(self, connection: Connection) -> None:
        """Transfer completion to the caller's transaction, including uncertain commit."""
        if not self.pending:
            return
        self.pending = False
        event = self.event
        try:
            done = connection.execute(text("""
                SELECT publication.finish_event(:id,:kind,:pub,:result,:reason,:revision)
            """), dict(id=event.event_id, kind=event.kind.value, pub=event.publication_id,
                       result=event.outcome.value, reason=event.reason.value if event.reason else None,
                       revision=event.revision)).scalar_one()
        except SQLAlchemyError:
            raise AuditUnavailable() from None
        if not done:
            raise AuditUnavailable()


@dataclass(frozen=True, slots=True, repr=False)
class LifecycleJournal:
    engine: Engine
    reference: ConfigurationReference

    @contextmanager
    def record(self, kind: Kind, *, attempt_id: UUID | None = None, **fields) -> Iterator[Ticket]:
        if type(kind) is not Kind or kind not in _LIFECYCLE or fields.keys() - {
            "publication_id", "previous_id", "expected_revision",
        }:
            raise ValueError("Invalid publication event.")
        if attempt_id is not None:
            if kind is not Kind.ACTIVATE:
                raise ValueError("Invalid publication event.")
            fields["event_id"] = attempt_id
        event = AuditEvent(kind, self.reference, Outcome.UNKNOWN, **fields)
        try:
            with self.engine.begin() as conn:
                reserved = conn.execute(text("""
                    SELECT publication.reserve_event(:id,:started,:config,:policy,:kind,:pub,:prior,:expected)
                """), dict(id=event.event_id, started=event.started_at,
                           config=self.reference.configuration_version, policy=self.reference.policy_version,
                           kind=kind.value, pub=event.publication_id, prior=event.previous_id,
                           expected=event.expected_revision)).scalar_one()
        except SQLAlchemyError:
            raise AuditUnavailable() from None
        if not reserved and kind not in (Kind.WITHDRAW, Kind.RECONCILE):
            raise AuditUnavailable()
        ticket = Ticket(event, reserved)
        try:
            yield ticket
        except AuditUnavailable:
            ticket.finish(Outcome.DENIED, Reason.CAPACITY)
            raise
        except BaseException as exc:
            if ticket.pending and ticket.event.outcome is Outcome.SUCCESS:
                # Never independently confirm a success staged for a rolled-back transaction.
                ticket.finish(Outcome.UNKNOWN, Reason.PUBLICATION, revision=None)
            elif (isinstance(exc, Exception) and ticket.event.outcome is Outcome.UNKNOWN
                  and ticket.event.reason is None):
                ticket.finish(Outcome.FAILED)
            raise
        finally:
            if ticket.pending and ticket.standalone:
                try:
                    with self.engine.begin() as conn:
                        ticket.complete_in(conn)
                except SQLAlchemyError:
                    raise AuditUnavailable() from None
