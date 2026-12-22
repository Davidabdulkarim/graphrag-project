"""Offline failure injection for the optional PostgreSQL journal."""

from unittest.mock import Mock
from uuid import uuid4

import pytest

pytest.importorskip("sqlalchemy")
from sqlalchemy.exc import OperationalError

from graphrag.audit import (
    AuditEventType as Kind, AuditOutcome as Outcome, AuditRecorder, AuditUnavailable,
    ConfigurationReference,
)
from graphrag.persistence.activity import PostgresAuditJournal
from graphrag.persistence.delivery import AuditMetrics, DeliveryError, deliver_one


def test_aggregate_alarm_signals_distinguish_new_loss_from_history():
    baseline = AuditMetrics(256, 204, 0, 1, 2, 0, 0)
    warning = AuditMetrics(256, 205, 0, 0, 1, 0, 0)
    full = AuditMetrics(256, 256, 1, 0, 2, 1, 3)
    assert not baseline.alarms(None, unconfirmed=0)
    assert warning.alarms(baseline, unconfirmed=0) == {"capacity_warning"}
    assert full.alarms(warning, unconfirmed=1) == {
        "saturated", "admission_loss", "storage_unconfirmed", "lease_expired",
        "delivery_failure", "backlog_not_falling",
    }
    assert full.alarms(full, unconfirmed=0) == {"saturated", "lease_expired", "backlog_not_falling"}


def failing_engine():
    engine = Mock()
    engine.begin.side_effect = OperationalError(None, None, Exception("private"))
    return engine


def test_disconnected_admission_and_protective_operations():
    journal = PostgresAuditJournal(failing_engine())
    audit = AuditRecorder(journal, ConfigurationReference(1, 2))
    with pytest.raises(AuditUnavailable) as failure, audit.record(Kind.QUESTION):
        pytest.fail("unavailable store admitted sensitive work")
    assert "private" not in str(failure.value)
    for kind in (Kind.RESET, Kind.CLOSE, Kind.RELEASE_BLOCKED):
        with audit.record(kind) as ticket:
            ticket.finish(Outcome.SUCCESS)
    assert journal.unconfirmed == 4


def test_disconnected_completion_preserves_cleanup(monkeypatch):
    journal = PostgresAuditJournal(failing_engine())
    audit = AuditRecorder(journal, ConfigurationReference(1, 2))
    monkeypatch.setattr(journal, "_reserve", lambda *_: True)
    with pytest.raises(AuditUnavailable), audit.record(Kind.RETRIEVAL) as event:
        event.finish(Outcome.SUCCESS)
    with audit.record(Kind.CLOSE) as event:
        event.finish(Outcome.SUCCESS)
    assert journal.unconfirmed == 2


def test_lifecycle_and_diagnostics_are_rejected_before_io():
    engine = failing_engine()
    audit = AuditRecorder(PostgresAuditJournal(engine), ConfigurationReference(1, 2))
    for kind, fields in ((Kind.ACTIVATE, {}), (Kind.QUESTION, {"raw": "private"})):
        with pytest.raises(ValueError), audit.record(kind, **fields):
            pytest.fail("invalid event accepted")
    engine.begin.assert_not_called()


@pytest.mark.parametrize("extra", [{"prompt": "private"}, {"schema_version": 2},
                                    {"kind": "other"}, {"event_id": None}])
def test_unrecognized_payload_never_reaches_receiver(extra):
    from unittest.mock import MagicMock

    engine, sink = MagicMock(), Mock()
    claim = Mock()
    engine.begin.return_value.__enter__.return_value.execute.return_value.one_or_none.return_value = claim
    claim.payload = dict(schema_version=1, configuration_version=1, policy_version=1, kind="open",
                         event_id=str(uuid4()), outcome="success", started_at="2026-01-01T00:00:00Z")
    claim.payload.update(extra)
    with pytest.raises(DeliveryError):
        deliver_one(engine, sink)
    sink.accept.assert_not_called()
