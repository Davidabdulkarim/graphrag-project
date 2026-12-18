"""Enterprise admission and visibility under high fan-out."""

from dataclasses import replace
from unittest.mock import Mock

import pytest

from graphrag.audit import AuditEventType as Kind, AuditOutcome, AuditReason
from graphrag.authorization import AccessDenied, AuthorizedGraphRetriever
from integration.publication_fixture import TestSource
from test_authorization import (
    COLLAB, NOW, _assignment, data, g, graph_session, reader, setup_authority,
)


@pytest.mark.parametrize("schema, attempts", [(True, 4), (False, 4), (False, 3)])
def test_retry_limit_is_per_logical_read(schema, attempts):
    session, tx = graph_session()
    publisher = TestSource(session, NOW)
    context, facts = setup_authority()
    authority = Mock()
    authority.snapshot.return_value = facts

    def retry(callback):
        for _ in range(attempts):
            result = callback(tx)
        return result

    def run():
        with publisher.graph.bind(clock=lambda: NOW).session() as bound:
            if schema or attempts == 3:
                session.execute_read.side_effect = retry
            api = AuthorizedGraphRetriever(bound, context=context, source=authority, purpose=COLLAB)
            session.execute_read.side_effect = retry
            api.get_employee_skills("Alice")
            api.get_employee_skills("Alice")

    if attempts == 4:
        with pytest.raises(AccessDenied, match="Requested information is unavailable"):
            run()
    else:
        run()
    events = publisher.journal.snapshot()
    reads = [e for e in events if e.kind == Kind.RETRIEVAL]
    assert len(reads) == (0 if schema else 1 if attempts == 4 else 2)
    assert authority.snapshot.call_count == len(reads) * 3
    assert tx.run.call_count == (3 if schema or attempts == 3 else 1) + 6 * len(reads)
    if attempts == 4:
        event = events[-1] if schema else reads[0]
        assert event.outcome == AuditOutcome.DENIED and event.reason == AuditReason.RESOURCE_LIMIT
    else:
        assert all(e.outcome == AuditOutcome.SUCCESS for e in reads)


@pytest.mark.parametrize("count", [99, 100, 101, 501])
def test_hidden_rows_do_not_consume_staffing_budget(count):
    context, facts = setup_authority()
    keys = [f"V{i:04}" for i in range(count)]
    facts = replace(facts, directory=facts.directory | set(keys))
    rows = data()
    rows[g._ASSIGNMENTS] = [_assignment(k) for k in reversed(keys)]

    def staffing():
        api, _, _ = reader((context, facts), rows)
        return api.get_project_staffing("Atlas").value

    expected = staffing()
    rows[g._ASSIGNMENTS][:0] = [_assignment(f"A{i}") for i in range(500)]
    assert staffing() == expected
    assert [a.employee.employee_id for a in expected.assignments] == keys[:100]
    assert expected.truncated == (count > 100)
