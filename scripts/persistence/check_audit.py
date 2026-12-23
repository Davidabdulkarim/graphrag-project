"""Disposable PostgreSQL checks. Receiver files contain synthetic C3 fixtures only."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict
import json
import os
from time import monotonic, sleep
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from test_authorization import Op
from test_enterprise_conversation import APPROVAL, DEST, PROJECT, environment, script, unexpected
from graphrag.audit import (
    AuditEventType as Kind, AuditOutcome as Outcome, AuditRecorder, AuditUnavailable,
    ConfigurationReference,
)
from graphrag.persistence.activity import PostgresAuditJournal
from graphrag.persistence.database import Role, local_pool
from graphrag.persistence.delivery import DeliveryError, deliver_one, metrics


@pytest.fixture
def accounts():
    with ExitStack() as stack:
        def pool(role):
            return stack.enter_context(local_pool(role, os.environ[role.name + "_PASSWORD"]))
        writer = pool(Role.AUDIT_WRITER)
        audit = AuditRecorder(PostgresAuditJournal(writer), ConfigurationReference(7, 5))
        yield audit, writer, pool(Role.AUDIT_READER), pool(Role.DELIVERY)


def check_login_events():
    """Run only after the isolated browser scenario, outside the login client."""
    with local_pool(Role.AUDIT_READER, os.environ["AUDIT_READER_PASSWORD"]) as reader, reader.connect() as conn:
        rows = conn.exec_driver_sql("""
            SELECT kind, outcome, reason, completed, conversation_id
            FROM audit.activity WHERE configuration_version=7 AND policy_version=6
        """).all()
    assert all(r.completed for r in rows)
    assert len({r.conversation_id for r in rows if r.conversation_id}) == 1
    assert sum(r.kind == "identity" and r.outcome == "success" and not r.conversation_id for r in rows) == 2
    assert sorted(r.kind for r in rows if r.outcome == "denied" and r.reason == "identity") == [
        "close", "question", "reset", "reset",
    ]
    assert sum(r.kind == "reset" and r.outcome == "success" for r in rows) == 2
    assert not any(r.kind in ("bind", "retrieval", "disclosure", "offline_step") for r in rows)


def check_enterprise_events():
    """Observe the client from a different process and restricted SQL account."""
    with local_pool(Role.AUDIT_READER, os.environ["AUDIT_READER_PASSWORD"]) as reader, reader.connect() as conn:
        rows = conn.exec_driver_sql("""
            SELECT * FROM audit.activity WHERE configuration_version=7 AND policy_version=7
            AND conversation_id IS NOT NULL
        """).all()
        first, second = conn.exec_driver_sql("""
            SELECT publication_id FROM audit.lifecycle WHERE configuration_version=7 AND policy_version=7
            AND kind='activate' AND completed AND outcome='success' ORDER BY revision
        """).scalars()
    assert len({r.conversation_id for r in rows}) == 1 and all(r.completed for r in rows)
    assert sum(r.kind == "close" and r.outcome == "success" for r in rows) == 1
    questions = [r for r in rows if r.kind == "question"]
    # One additional attempt failed at admission during the writer outage.
    assert len(questions) == len({q.request_id for q in questions}) == 7
    prepared = []
    denials = []
    for q in questions:
        events = [r for r in rows if r.request_id == q.request_id]
        assert q.request_id and any(r.kind == "identity" and r.outcome == "success" for r in events)
        assert all(r.publication_id in (None, q.publication_id) for r in events)
        if q.outcome == "denied":
            assert not any(r.kind == "retrieval" and r.outcome == "success" for r in events)
            failure, = [r for r in events if r.kind in ("bind", "retrieval", "disclosure") and r.outcome == "denied"]
            denials.append(failure.kind)
            if failure.kind == "disclosure":
                assert failure.reason == "no_approval"
                assert not any(r.kind == "offline_step" and r.outcome == "success" for r in events)
            continue
        assert q.outcome in ("success", "partial")
        reads = {r.operation for r in events if r.kind == "retrieval" and r.outcome == "success"}
        assert reads == {"resolve_entity", "get_employee_skills"}
        for kind in ("disclosure", "offline_step"):
            assert sum(r.kind == kind and r.outcome == "success" for r in events) == 2
        blocked = [r for r in events if r.kind == "release_blocked"]
        assert len(blocked) <= 1 and all(r.outcome == "denied" and r.reason for r in blocked)
        prepared.append((q.publication_id, blocked[0].reason if blocked else None))
    assert len(prepared) == 4 and set(prepared) == {
        (first, None), (first, "resource_limit"), (first, "publication"), (second, None),
    }
    assert sorted(denials) == ["bind", "disclosure", "retrieval"]


@pytest.mark.parametrize("limit", ["pool", "lock"])
def test_admission_pressure_and_recovery(accounts, limit):
    audit, writer, reader, _ = accounts
    before = metrics(reader)
    assert writer.pool.size() == 2 and writer.pool.timeout() == 3
    with ExitStack() as held:
        blocker = held.enter_context(writer.connect())
        if limit == "pool":
            held.enter_context(writer.connect())
            assert writer.pool.checkedout() == 2
        else:
            assert blocker.exec_driver_sql("SHOW lock_timeout").scalar_one() == "2s"
            # An uncommitted admission holds the shared capacity row until
            # the blocker closes. Use the same restricted writer capability.
            assert blocker.exec_driver_sql("""
                SELECT audit.admit(gen_random_uuid(),clock_timestamp(),7,8,
                                   'open',NULL,NULL,NULL,NULL,NULL)
            """).scalar_one()
        with pytest.raises(AuditUnavailable), audit.record(Kind.QUESTION):
            pytest.fail("work started while admission was unavailable")
        assert audit._journal.unconfirmed == 1
        assert "storage_unconfirmed" in metrics(reader).alarms(before, unconfirmed=1)
    assert writer.pool.checkedout() == 0
    assert metrics(reader) == before
    with audit.record(Kind.OPEN) as ticket:
        ticket.finish(Outcome.SUCCESS)
    after = metrics(reader)
    assert after.claimed == before.claimed + 1 and after.backlog == before.backlog + 1
    assert after.unfinished == before.unfinished and after.lost == before.lost


def test_closed_activity(accounts):
    audit, writer, reader, delivery = accounts
    for engine, sql in (
        (writer, "SELECT * FROM audit.activity"),
        (writer, "SELECT * FROM audit.claim()"),
        (reader, "UPDATE audit.activity SET completed=true"),
        (reader, "SELECT * FROM audit.claim()"),
        (delivery, "SELECT * FROM audit.activity"),
        (delivery, "DELETE FROM audit.outbox"),
    ):
        with pytest.raises(ProgrammingError) as error, engine.begin() as conn:
            conn.exec_driver_sql(sql)
        assert error.value.orig.sqlstate == "42501"
    before = metrics(reader)
    with audit.record(Kind.OPEN) as ticket:
        pending = metrics(reader)
        assert pending.unfinished == before.unfinished + 1 and pending.backlog == before.backlog
        ticket.finish(Outcome.SUCCESS)
    assert metrics(reader).backlog == before.backlog + 1
    with pytest.raises(AuditUnavailable):
        audit._journal._commit(ticket.event)
    assert metrics(reader).backlog == before.backlog + 1


def test_conversation(accounts):
    audit, _, reader, _ = accounts
    chat, *_ = environment(audit=audit, approval=lambda *_: APPROVAL)
    result = chat.ask(f"Context of {PROJECT}?", unexpected, script=script(Op.CONTEXT, PROJECT, DEST))
    assert "Delivery" in result
    chat.reset()
    chat.close()
    with reader.connect() as conn:
        rows = conn.execute(text("SELECT * FROM audit.activity WHERE conversation_id=:id"),
                            {"id": chat.conversation_id}).mappings().all()
    assert all(r["completed"] and r["policy_version"] == 5 for r in rows)
    question, = [r for r in rows if r["kind"] == Kind.QUESTION]
    assert question["outcome"] == Outcome.PARTIAL
    reads = [r for r in rows if r["kind"] == Kind.RETRIEVAL]
    assert {r["operation"] for r in reads} == {Op.RESOLVE, Op.CONTEXT}
    assert all(r["request_id"] == question["request_id"] and r["classification"] for r in reads)
    assert {Kind.RESET, Kind.CLOSE, Kind.DISCLOSURE, Kind.PROVIDER_STEP} <= {r["kind"] for r in rows}
    assert all(marker not in repr(rows) for marker in (PROJECT, "Delivery", "issuer", "example", "Context of"))


def test_abandon_claim_before_restart(accounts):
    # Simulate the worker exiting before acknowledgement. No transaction remains open.
    _, _, reader, delivery = accounts
    assert metrics(reader).backlog >= 2
    with delivery.begin() as conn:
        conn.exec_driver_sql("SELECT * FROM audit.claim()").one()


class Receiver:
    """Separate idempotent file receiver. Never overwrite an earlier receipt."""

    def __init__(self, path):
        self.path = path

    def accept(self, event):
        payload = json.dumps(asdict(event), default=str, sort_keys=True).encode()
        receipt = self.path / str(event.event_id)
        try:
            with receipt.open("xb") as file:
                file.write(payload)
                file.flush()
                os.fsync(file.fileno())
        except FileExistsError:
            if receipt.read_bytes() != payload:
                raise ValueError("Conflicting duplicate.")
        return event.event_id


def test_delivery_after_restart(accounts, tmp_path):
    audit, _, reader, delivery = accounts
    before = metrics(reader)
    assert before.unfinished > 0 and before.failures == 0
    with reader.connect() as conn:
        completed = set(conn.exec_driver_sql("""
            SELECT event_id FROM audit.activity WHERE completed
            UNION ALL SELECT event_id FROM audit.lifecycle WHERE completed
        """).scalars())
    assert before.backlog == len(completed)
    with pytest.raises(AuditUnavailable), audit.record(Kind.QUESTION):
        pytest.fail("admitted a question after saturation")
    for kind in (Kind.RESET, Kind.CLOSE, Kind.RELEASE_BLOCKED):
        with audit.record(kind) as ticket:
            ticket.finish(Outcome.SUCCESS)
    assert metrics(reader).lost == before.lost + 4
    assert {"saturated", "admission_loss"} <= metrics(reader).alarms(before, unconfirmed=0)

    receiver = Receiver(tmp_path)

    class LostAck:
        def accept(self, event):
            self.checkedout = delivery.pool.checkedout()
            receiver.accept(event)
            raise TimeoutError("private receiver diagnostic")

    class WrongAck:
        def accept(self, event):
            return uuid4()

    lost_ack = LostAck()
    for failed in (lost_ack, WrongAck()):
        with pytest.raises(DeliveryError, match="unconfirmed"):
            deliver_one(delivery, failed)
    assert lost_ack.checkedout == 0
    assert len(list(tmp_path.iterdir())) == 1
    assert metrics(reader).failures == 2

    deadline = monotonic() + 35
    while not metrics(reader).expired_claims and monotonic() < deadline:
        sleep(0.25)
    assert metrics(reader).expired_claims == 1
    assert {"delivery_failure", "lease_expired"} <= metrics(reader).alarms(before, unconfirmed=0)
    with delivery.begin() as conn:
        claim = conn.exec_driver_sql("SELECT * FROM audit.claim()").one()
        assert not conn.execute(text("SELECT audit.settle(:id,:token,true)"),
                                dict(id=claim.payload["event_id"], token=uuid4())).scalar_one()
        assert conn.execute(text("SELECT audit.settle(:id,:token,false)"),
                            dict(id=claim.payload["event_id"], token=claim.claim_id)).scalar_one()
    sleep(1.1)  # The failed sends have a separate one-second retry delay.
    with ThreadPoolExecutor(2) as workers:
        assert all(workers.map(lambda _: deliver_one(delivery, receiver), range(2)))
    for _ in range(len(completed) - 2):
        assert deliver_one(delivery, receiver)
    assert not deliver_one(delivery, receiver)
    assert {p.name for p in tmp_path.iterdir()} == {str(key) for key in completed}
    after = metrics(reader)
    assert after.backlog == 0 and after.unfinished == before.unfinished
    assert after.claimed == before.claimed and after.failures == 3
