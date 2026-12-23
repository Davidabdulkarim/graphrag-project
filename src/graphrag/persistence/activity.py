"""Write-only database capability for synthetic conversations and governed reads."""

from threading import Lock

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from graphrag.audit import AuditEvent, AuditEventType as Kind, AuditUnavailable
from .lifecycle import _LIFECYCLE


class PostgresAuditJournal:
    """A shared capacity with lifecycle events, but no selector or inspection privileges."""

    def __init__(self, engine: Engine):
        self._engine = engine
        self._lock = Lock()
        self._unconfirmed = 0

    @property
    def unconfirmed(self) -> int:
        """Local warning counter for storage outages, including lost acknowledgements."""
        with self._lock:
            return self._unconfirmed

    def _storage_failure(self, protective: bool) -> None:
        with self._lock:
            self._unconfirmed += 1
        if not protective:
            raise AuditUnavailable() from None

    def _reserve(self, event: AuditEvent, protective: bool) -> bool:
        if event.kind in _LIFECYCLE:
            raise ValueError("Publication changes require transactional lifecycle recording.")
        try:
            with self._engine.begin() as conn:
                admitted = conn.execute(text("""
                    SELECT audit.admit(:id,:started,:config,:policy,:kind,:req,:conversation,:pub,:purpose,:op)
                """), dict(id=event.event_id, started=event.started_at,
                           config=event.reference.configuration_version, policy=event.reference.policy_version,
                           kind=event.kind.value, req=event.request_id, conversation=event.conversation_id,
                           pub=event.publication_id, purpose=event.purpose.value if event.purpose else None,
                           op=event.operation.value if event.operation else None)).scalar_one()
        except SQLAlchemyError:
            self._storage_failure(protective)
            return False
        # The loss increment must commit even when admission is refused.
        if not admitted and not protective:
            raise AuditUnavailable()
        return admitted

    def _commit(self, event: AuditEvent) -> None:
        protective = event.kind in (Kind.RESET, Kind.CLOSE, Kind.RELEASE_BLOCKED)
        try:
            with self._engine.begin() as conn:
                done = conn.execute(text("""
                    SELECT audit.finish(:id,:req,:pub,:outcome,:reason,:classification)
                """), dict(id=event.event_id, req=event.request_id, pub=event.publication_id,
                           outcome=event.outcome.value, reason=event.reason.value if event.reason else None,
                           classification=event.classification.value if event.classification else None)).scalar_one()
        except SQLAlchemyError:
            self._storage_failure(protective)
            return
        if not done:
            raise AuditUnavailable()
