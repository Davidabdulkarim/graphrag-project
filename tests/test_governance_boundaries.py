"""Regression coverage for absolute grant deadlines and exact approved identities."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone, tzinfo

import pytest

from graphrag.authorization.contracts import ApprovedSummary, HistoricalSummary, InformationClass, Product
from graphrag.governance import (
    DisclosureDecision, DisclosureRequest, ProviderApproval, ProviderDestination, evaluate_disclosure,
)
from graphrag.llm.contracts import ToolCall
from graphrag.qa_evidence import EvidenceLedger, prepare_evidence
from graphrag.synthetic_data.schema import ProjectStatus
from test_authorization import COLLAB, D, E, Op, PERSONNEL, decide, reader, setup_authority


class RepeatedHour(tzinfo):
    """Model the repeated Stockholm 02:00 hour without requiring a system timezone database."""

    def utcoffset(self, dt):
        return timedelta(hours=2 - dt.fold)


ZONE = RepeatedHour()
FIRST = datetime(2026, 10, 25, 2, 15, tzinfo=ZONE)
DEADLINE = FIRST.replace(minute=45)
SECOND = FIRST.replace(fold=1)
DEST = ProviderDestination("example", "synthetic", "isolated")
LEVEL = InformationClass.INTERNAL


def grants():
    context, facts = setup_authority()
    start = datetime(2026, 10, 25, tzinfo=UTC)
    principal = replace(context.principal, valid_from=start, valid_until=start + timedelta(hours=3))
    context = replace(context, principal=principal, created_at=start)
    facts = replace(facts, valid_from=FIRST, valid_until=DEADLINE, business_date=FIRST.date())
    approval = ProviderApproval(DEST, COLLAB, frozenset({LEVEL}), FIRST, DEADLINE)
    return context, facts, approval


@pytest.mark.parametrize("now,allowed", [(FIRST, True), (DEADLINE, False), (SECOND, False)])
def test_authority_uses_absolute_instants(now, allowed):
    context, facts, _ = grants()
    assert decide((context, facts), Op.PROJECTS, "Alice", now=now).allowed is allowed


@pytest.mark.parametrize("now,allowed", [(FIRST, True), (DEADLINE, False), (SECOND, False)])
def test_approval_uses_absolute_instants(now, allowed):
    context, _, approval = grants()
    request = DisclosureRequest(DEST, COLLAB, (LEVEL,))
    expected = DisclosureDecision.ALLOW if allowed else DisclosureDecision.NO_APPROVAL
    assert evaluate_disclosure(context, request, approval, now=now) is expected


@pytest.mark.parametrize("index", [1, 2], ids=["authority", "approval"])
def test_validate_interval_after_converting_both_bounds(index):
    grant = grants()[index]
    crossing = replace(grant, valid_from=DEADLINE, valid_until=SECOND)
    assert crossing.valid_from.tzinfo is crossing.valid_until.tzinfo is UTC
    assert crossing.valid_until - crossing.valid_from == timedelta(minutes=30)
    for start, end in (
        (SECOND, DEADLINE), (FIRST, FIRST.astimezone(UTC)), (FIRST.replace(tzinfo=None), DEADLINE),
        (FIRST, DEADLINE.replace(tzinfo=None)),
        (datetime.min.replace(tzinfo=timezone(timedelta(hours=1))), DEADLINE),
    ):
        with pytest.raises(ValueError):
            replace(grant, valid_from=start, valid_until=end)


def summaries(product, identifiers):
    if product is Product.HISTORY:
        context, facts = setup_authority()
        anchor = "Alice"
        items = [ApprovedSummary(product, anchor, HistoricalSummary(key, "Archive", ProjectStatus.COMPLETED))
                 for key in identifiers]
    else:
        context, facts = setup_authority("Clara", (E, D), PERSONNEL)
        anchor = "Engineering"
        facts = replace(facts, skills=frozenset(identifiers))
        items = [ApprovedSummary(product, anchor, 1, skill_id=key) for key in identifiers]
    facts = replace(facts, products=frozenset({(product, anchor)}), summaries=frozenset(items))
    api, _, _ = reader((context, facts))
    result = (api.get_employee_projects(anchor) if product is Product.HISTORY
              else api.get_department_organization(anchor))
    assert len(result.summaries) == len(items)
    return result


@pytest.mark.parametrize("product,field", [(Product.HISTORY, "project_id"), (Product.SKILL_DISTRIBUTION, "skill_id")])
@pytest.mark.parametrize("prefix", ["a" * 256, "å" * 128], ids=["ascii", "multibyte"])
def test_summary_ids_never_collapse_to_a_shared_prefix(product, field, prefix):
    result = summaries(product, [prefix, prefix + "1", prefix + "2"])
    prepared = prepare_evidence(result)
    ledger = EvidenceLedger()
    staged = ledger.stage_result(ToolCall("read", result.provenance.request.operation.value, {}),
                                 prepared, collections=frozenset({"summaries"}))
    for payload in (prepared.payload, staged.result.payload):
        rows = [r for r in payload["records"] if r["collection"] == "summaries"]
        assert [r["fact"][field] for r in rows] == [prefix]
        assert not rows[0]["text_clipped"]
        assert payload["application_truncated"]["summaries"]
        assert not payload["source_truncated"]["summaries"]
    ledger.mark_submitted(staged)
    ledger.mark_delivered(staged)
    excerpts = ledger.cited_excerpts((rows[0]["evidence_ref"],))
    assert prefix in excerpts[0][1] and "display omissions: summaries" in excerpts[0][1]


def test_long_historical_name_can_still_be_clipped_without_changing_id():
    result = summaries(Product.HISTORY, ["p" * 256])
    summary, = result.summaries
    summary = replace(summary, value=replace(summary.value, name="å" * 129))
    payload = prepare_evidence(replace(result, summaries=(summary,))).payload
    row, = [r for r in payload["records"] if r["collection"] == "summaries"]
    assert row["text_clipped"] and row["fact"]["name"] == "å" * 128
    assert row["fact"]["project_id"] == "p" * 256
    assert not payload["application_truncated"]["summaries"]


@pytest.mark.parametrize("product", [Product.HISTORY, Product.SKILL_DISTRIBUTION])
def test_unrepresentable_summary_ids_do_not_imply_absence(product):
    prepared = prepare_evidence(summaries(product, ["a" * 255 + "å", "\ud800"]))
    assert all(r["collection"] != "summaries" for r in prepared.payload["records"])
    assert prepared.payload["application_truncated"]["summaries"]
    assert not prepared._empty_collections
