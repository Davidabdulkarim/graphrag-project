from dataclasses import FrozenInstanceError, replace
from datetime import UTC, date, datetime, timedelta, timezone
from uuid import UUID

import pytest

from graphrag.publication import Publication, PublicationError, PublicationState, require_publication


START = datetime(2026, 12, 1, 10, tzinfo=UTC)
END = START + timedelta(hours=1)
ACTIVE = Publication(
    publication_id=UUID(int=1), namespace="synthetic.1", target_id="graph-a",
    schema_version="1.0", input_sha256="ab" * 32, reference_date=date(2026, 11, 26),
    observed_at=START - timedelta(days=1), verified_at=START - timedelta(minutes=1),
    published_at=START, valid_until=END, state=PublicationState.PUBLISHED,
)


class Source:
    def __init__(self, value):
        self.value = value

    def current(self):
        return self.value


def select(value, *, now=START, pinned=None):
    return require_publication(
        Source(value), namespace="synthetic.1", schema_version="1.0", clock=lambda: now, pinned=pinned,
    )


def test_immutable_publication_normalizes_instants_and_preserves_business_date():
    local = timezone(timedelta(hours=2))
    equivalent = replace(ACTIVE, published_at=START.astimezone(local), valid_until=END.astimezone(local))
    selected = select(equivalent, now=START.astimezone(local), pinned=ACTIVE)
    assert selected == ACTIVE
    assert selected.published_at.tzinfo is selected.valid_until.tzinfo is UTC
    assert selected.reference_date == date(2026, 11, 26)
    assert select(ACTIVE, now=END - timedelta(microseconds=1)) == ACTIVE
    with pytest.raises(FrozenInstanceError):
        selected.target_id = "graph-b"


@pytest.mark.parametrize("changes", [
    {"publication_id": UUID(int=0)}, {"publication_id": "1"}, {"namespace": ""},
    {"namespace": "scope\n"}, {"target_id": "bolt://user:secret@host"}, {"target_id": None},
    {"schema_version": 1}, {"input_sha256": "a" * 63}, {"input_sha256": "G" * 64},
    {"input_sha256": "AB" * 32}, {"reference_date": START}, {"state": "published"},
    {"observed_at": START.replace(tzinfo=None)}, {"observed_at": END},
    {"verified_at": None}, {"verified_at": START - timedelta(days=2)},
    {"verified_at": START + timedelta(seconds=1)}, {"published_at": None},
    {"published_at": END}, {"valid_until": START}, {"valid_until": None},
    {"state": PublicationState.BUILDING}, {"state": PublicationState.VERIFIED},
    {"state": PublicationState.FAILED, "published_at": None},
    {"observed_at": datetime.min.replace(tzinfo=timezone(timedelta(hours=1)))},
])
def test_rejects_malformed_metadata(changes):
    with pytest.raises(PublicationError, match="^No eligible graph publication[.]$"):
        replace(ACTIVE, **changes)


@pytest.mark.parametrize("state", [
    PublicationState.BUILDING, PublicationState.VERIFYING, PublicationState.VERIFIED,
    PublicationState.FAILED, PublicationState.RETIRED,
])
def test_only_published_is_eligible(state):
    snapshot = replace(
        ACTIVE, state=state,
        verified_at=ACTIVE.verified_at if state in (PublicationState.VERIFIED, PublicationState.RETIRED) else None,
        published_at=START if state is PublicationState.RETIRED else None,
    )
    with pytest.raises(PublicationError):
        select(snapshot)


@pytest.mark.parametrize("value", [
    None, {}, "published", replace(ACTIVE, namespace="Synthetic.1"), replace(ACTIVE, schema_version="2"),
])
def test_missing_or_incompatible_publication(value):
    with pytest.raises(PublicationError):
        select(value)


def test_revalidate_restored_metadata_and_keep_pin_independent():
    restored = replace(ACTIVE)
    pin = select(restored)
    # Simulate an adapter that restores fields without invoking the constructor.
    object.__setattr__(restored, "target_id", "graph-b")
    assert pin.target_id == "graph-a"
    with pytest.raises(PublicationError):
        select(restored, pinned=pin)
    object.__setattr__(restored, "verified_at", None)
    with pytest.raises(PublicationError):
        select(restored)


@pytest.mark.parametrize("now", [START - timedelta(microseconds=1), END, END + timedelta(days=1),
                                 START.replace(tzinfo=None), None])
def test_invalid_or_outside_publication_window(now):
    with pytest.raises(PublicationError):
        select(ACTIVE, now=now)


@pytest.mark.parametrize("changes", [
    {"publication_id": UUID(int=2)}, {"target_id": "graph-b"}, {"input_sha256": "01" * 32},
    {"reference_date": date(2026, 11, 27)}, {"valid_until": END + timedelta(hours=1)},
])
def test_pin_rejects_replacement_and_same_id_changes(changes):
    with pytest.raises(PublicationError):
        select(replace(ACTIVE, **changes), pinned=ACTIVE)


def test_incomplete_restored_pin_fails_closed():
    with pytest.raises(PublicationError):
        select(ACTIVE, pinned=object.__new__(Publication))


def test_recheck_reads_source_before_sampling_time():
    events = []

    class SlowSource:
        def current(self):
            events.append("lookup")
            return ACTIVE

    def clock():
        return END if events else START

    with pytest.raises(PublicationError):
        require_publication(SlowSource(), namespace="synthetic.1", schema_version="1.0",
                            clock=clock, pinned=ACTIVE)
    assert events == ["lookup"]


@pytest.mark.parametrize("fail_source", [True, False])
def test_dependency_failure_does_not_expose_details(fail_source):
    def fail():
        raise RuntimeError("secret")

    class Unavailable:
        def current(self):
            return fail() if fail_source else ACTIVE

    with pytest.raises(PublicationError) as error:
        require_publication(Unavailable(), namespace="synthetic.1", schema_version="1.0", clock=fail)
    assert error.value.__context__ is None
    assert "secret" not in repr(error.value)
