from dataclasses import FrozenInstanceError
from unittest.mock import Mock

import pytest
from neo4j.exceptions import ServiceUnavailable

from graphrag import graph_retriever as retrieval
from graphrag.retrieval_models import (
    DataIssue,
    EmployeeSummary,
    EntityCandidate,
    EntityIdentity,
    EntityMatchBasis,
    EntityResolutionStatus,
    EntitySuggestionsStatus,
    IssueCode,
    ProjectSummary,
)
from graphrag.synthetic_data.schema import ProjectStatus


def _session(rows):
    tx = Mock()
    tx.run.side_effect = lambda *args, **kwargs: iter({"node": row} for row in rows)
    session = Mock()
    session.execute_read.side_effect = lambda callback: callback(tx)
    return session, tx


@pytest.mark.parametrize(
    ("entity_type", "identifier", "match_by"),
    [
        ("Department", "id-1", "id"),
        ("employee", "id-1", "id"),
        (None, "id-1", "id"),
        ("Employee", "id-1", "guess"),
        ("Employee", "id-1", None),
        ("Employee", 42, "id"),
        ("Project", "", "id"),
        ("Project", "\ud800", "id"),
        ("Project", "\u00e9" * 3841, "id"),
    ],
)
def test_invalid_exact_id_request_never_opens_transaction(entity_type, identifier, match_by):
    session = Mock()
    with pytest.raises(ValueError):
        retrieval.resolve_entity(session, entity_type, identifier, match_by=match_by)
    session.execute_read.assert_not_called()


@pytest.mark.parametrize("identifier", [" e\u0301  ' ", " ", "\u00e9" * 3840, "Ada\x1c\x1d\x1e\x1fNg"])
def test_missing_exact_id_preserves_input_and_uses_managed_read(identifier):
    session, tx = _session([])

    result = retrieval.resolve_entity(session, "Project", identifier, match_by="id")

    assert result.status == EntityResolutionStatus.NOT_FOUND
    assert result.candidates == result.issues == ()
    assert result.truncated is False
    callback = session.execute_read.call_args.args[0]
    assert callback.timeout == 5.0
    tx.run.assert_called_once_with(retrieval._PROJECT_ANCHOR, id=identifier)
    session.close.assert_not_called()


@pytest.mark.parametrize(
    ("entity_type", "query", "row", "summary", "display_name"),
    [
        (
            "Employee", retrieval._EMPLOYEE_ANCHOR,
            {"id": "key", "first_name": "Ada", "last_name": "Ng", "job_title": "Engineer"},
            EmployeeSummary("key", "Ada", "Ng", "Engineer"), "Ada Ng",
        ),
        (
            "Project", retrieval._PROJECT_ANCHOR, {"id": "key", "name": "Payroll", "status": "cancelled"},
            ProjectSummary("key", "Payroll", ProjectStatus.CANCELLED), "Payroll",
        ),
    ],
)
def test_exact_id_returns_safe_immutable_candidate_and_is_retry_safe(entity_type, query, row, summary, display_name):
    session, tx = _session([{**row, "labels": [entity_type], "token": "internal-only"}])

    result = retrieval.resolve_entity(session, entity_type, "key", match_by="id")

    assert result.status == EntityResolutionStatus.FOUND
    assert result.candidates == (EntityCandidate(EntityIdentity(entity_type, "key"), summary, EntityMatchBasis.EXACT_ID),)
    assert result.candidates[0].display_name == display_name
    assert result.issues == ()
    assert result.truncated is False
    assert "internal-only" not in repr(result)
    tx.run.assert_called_once_with(query, id="key")
    assert session.execute_read.call_args.args[0](tx) == result
    with pytest.raises(FrozenInstanceError):
        result.status = EntityResolutionStatus.NOT_FOUND
    with pytest.raises(FrozenInstanceError):
        result.candidates[0].match_basis = EntityMatchBasis.EXACT_ID


@pytest.mark.parametrize(
    ("entity_type", "rows", "issue"),
    [
        ("Project", [{"labels": ["Project", "Extra"]}], IssueCode.MALFORMED_ENDPOINT),
        (
            "Project", [{"labels": ["Project"], "id": "key", "name": "Payroll", "status": "unknown"}],
            IssueCode.MALFORMED_PROPERTIES,
        ),
        (
            "Employee", [{"labels": ["Employee"], "id": "key", "first_name": "Ada", "last_name": "Ng", "job_title": None}],
            IssueCode.MALFORMED_PROPERTIES,
        ),
        (
            "Project", [{"labels": ["Project"]}, {"labels": ["Project", "Extra"]}],
            IssueCode.AMBIGUOUS_IDENTITY,
        ),
    ],
)
def test_unusable_exact_id_is_indeterminate(entity_type, rows, issue):
    session, tx = _session(rows)

    result = retrieval.resolve_entity(session, entity_type, "key", match_by="id")

    assert result.status == EntityResolutionStatus.INDETERMINATE
    assert result.candidates == ()
    assert result.issues == (DataIssue(issue, 1),)
    assert result.truncated is False
    assert tx.run.call_count == 1


def test_exact_id_database_error_is_sanitized():
    session, tx = _session([])
    tx.run.side_effect = ServiceUnavailable("private server value")

    with pytest.raises(retrieval.RetrievalError, match=r"^Entity resolution failed \(database\)$") as raised:
        retrieval.resolve_entity(session, "Project", "private id", match_by="id")

    assert raised.value.__context__ is None
    session.close.assert_not_called()


def _named_employee(identifier, first_name="Ada", last_name="Ng", **overrides):
    return {
        "id": identifier, "labels_ok": True, "first_name": first_name,
        "last_name": last_name, "job_title": "Engineer", "name_overflow": False,
        "title_overflow": False, **overrides,
    }


def _named_project(identifier, name="Horizon Data Initiative 003", **overrides):
    return {
        "id": identifier, "labels_ok": True, "name": name, "status": "planned",
        "name_overflow": False, **overrides,
    }


def _search_names(session, entity_type, text, *, partial):
    if partial:
        return retrieval.suggest_entities(session, entity_type, text)
    return retrieval.resolve_entity(session, entity_type, text, match_by="full_name")


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("text", [
    None, 42, "", " \t\u00a0", "\ud800", "a\x00b", "a\x7fb", "\u00e9" * 256 + " ",
    "Ada\x1cNg", "Ada\x1dNg", "Ada\x1eNg", "Ada\x1fNg",
])
def test_invalid_name_request_does_not_open_transaction(text, partial):
    session = Mock()
    with pytest.raises(ValueError):
        _search_names(session, "Employee", text, partial=partial)
    session.execute_read.assert_not_called()


@pytest.mark.parametrize("partial", [False, True])
def test_overlong_name_is_rejected_before_encoding(partial):
    class OverlongName(str):
        def __len__(self):
            return 0

    session = Mock()
    with pytest.raises(ValueError, match="512-byte"):
        # Encoding first would fail on the surrogate instead of the length check.
        _search_names(session, "Employee", OverlongName("x" * 512 + "\ud800"), partial=partial)
    session.execute_read.assert_not_called()


@pytest.mark.parametrize("partial", [False, True])
def test_name_matching_accepts_unicode_white_space(partial):
    spaces = "".join(map(chr, [
        *range(0x0009, 0x000E), 0x0020, 0x0085, 0x00A0, 0x1680,
        *range(0x2000, 0x200B), 0x2028, 0x2029, 0x202F, 0x205F, 0x3000,
    ]))
    for char in spaces:
        stored = f"Ada{char}Ng"
        session, _ = _session([_named_project("stored", stored), _named_project("query", "Ada Ng")])
        result = _search_names(session, "Project", stored, partial=partial)
        assert [candidate.display_name for candidate in result.candidates] == ["Ada Ng", stored]


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("char", ["\x1c", "\x1d", "\x1e", "\x1f"])
def test_non_whitespace_controls_in_stored_names_are_literal(char, partial):
    session, _ = _session([
        _named_employee("inside", f"Ada{char}Ng", "Other"),
        _named_employee("first", char, "Ada Ng"),
    ])
    result = _search_names(session, "Employee", "Ada Ng", partial=partial)
    if partial:
        assert [candidate.identity.business_id for candidate in result.candidates] == ["first"]
    else:
        assert result.status == EntityResolutionStatus.NOT_FOUND
    assert result.issues == ()


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("entity_type", ["Department", "employee", None])
def test_name_lookups_reject_unsupported_entity_type(entity_type, partial):
    session = Mock()
    with pytest.raises(ValueError, match="unsupported entity type"):
        _search_names(session, entity_type, "Ada Ng", partial=partial)
    session.execute_read.assert_not_called()


@pytest.mark.parametrize("partial", [False, True])
def test_name_input_accepts_512_bytes_and_uses_one_fixed_bounded_read(partial):
    name = "\u00e9" * 256
    session, tx = _session([_named_project("key", name)])
    result = _search_names(session, "Project", name, partial=partial)

    assert result.status == (EntitySuggestionsStatus.SUGGESTIONS if partial else EntityResolutionStatus.FOUND)
    assert result.candidates[0].display_name == name
    tx.run.assert_called_once_with(retrieval._NAME_SCAN_QUERIES["Project"], row_limit=1001)
    callback = session.execute_read.call_args.args[0]
    assert callback.timeout == 5.0
    assert callback(tx) == result
    session.close.assert_not_called()


def test_one_character_full_name_is_valid_but_one_character_suggestion_is_not():
    session, _ = _session([_named_project("key", "\u00c5")])
    assert retrieval.resolve_entity(session, "Project", " \u00e5", match_by="full_name").status == "found"

    session = Mock()
    with pytest.raises(ValueError, match="at least two"):
        retrieval.suggest_entities(session, "Project", " \u00e5")
    session.execute_read.assert_not_called()


def test_full_name_matches_canonical_spelling_case_and_whitespace_without_rewriting_display():
    session, _ = _session([_named_employee("exact-id", "Jos\u00e9", "Van\u00a0Ng")])
    result = retrieval.resolve_entity(session, "Employee", "  JOSE\u0301\tvan   NG ", match_by="full_name")

    assert result.status == EntityResolutionStatus.FOUND
    assert result.candidates == (EntityCandidate(
        EntityIdentity("Employee", "exact-id"),
        EmployeeSummary("exact-id", "Jos\u00e9", "Van\u00a0Ng", "Engineer"),
        EntityMatchBasis.NORMALIZED_FULL_NAME,
    ),)
    assert result.candidates[0].display_name == "Jos\u00e9 Van\u00a0Ng"


@pytest.mark.parametrize(
    ("name", "query"),
    [("Jos\u00e9 Ng", "Jose Ng"), ("Anne-Marie Ng", "Anne Marie Ng"), ("Ada Ng", "Ada"),
     ("Ada Ng", "Ng Ada"), ("C++", "C"), ("A\u200bB", "AB")],
)
def test_full_name_requires_complete_normalized_equality(name, query):
    session, tx = _session([_named_project("key", name)])
    result = retrieval.resolve_entity(session, "Project", query, match_by="full_name")

    assert result.status == EntityResolutionStatus.NOT_FOUND
    assert result.candidates == result.issues == ()
    assert tx.run.call_count == 1


def test_full_name_does_not_prefer_literal_spelling_over_casefold_collision():
    session, _ = _session([_named_project("z", "Stra\u00dfe"), _named_project("a", "STRASSE")])
    result = retrieval.resolve_entity(session, "Project", "Stra\u00dfe", match_by="full_name")

    assert result.status == EntityResolutionStatus.AMBIGUOUS
    assert [candidate.identity.business_id for candidate in result.candidates] == ["a", "z"]
    assert result.issues == ()
    assert not result.truncated


@pytest.mark.parametrize(
    ("text", "basis"),
    [("Ng", EntityMatchBasis.TOKEN_PREFIX), ("Ada N", EntityMatchBasis.TOKEN_PREFIX),
     (" ADA\u00a0nG ", EntityMatchBasis.NORMALIZED_FULL_NAME), ("da", None), ("Ng Ada", None),
     ("Ad Ng", None), ("Ada Ng Extra", None)],
)
def test_partial_employee_name_matches_contiguous_tokens(text, basis):
    session, _ = _session([_named_employee("key")])
    result = retrieval.suggest_entities(session, "Employee", text)

    if basis is None:
        assert result.status == EntitySuggestionsStatus.NOT_FOUND
        assert result.candidates == ()
    else:
        assert result.status == EntitySuggestionsStatus.SUGGESTIONS
        assert len(result.candidates) == 1
        assert result.candidates[0].match_basis == basis
        with pytest.raises(FrozenInstanceError):
            result.status = EntitySuggestionsStatus.NOT_FOUND


def test_partial_employee_name_preserves_punctuation_inside_tokens():
    session, _ = _session([_named_employee("key", "Anne-Marie")])
    assert retrieval.suggest_entities(session, "Employee", "Anne M").status == EntitySuggestionsStatus.NOT_FOUND
    assert retrieval.suggest_entities(session, "Employee", "Anne-M").status == EntitySuggestionsStatus.SUGGESTIONS


@pytest.mark.parametrize(
    ("text", "matches"),
    [("Horizon Data", True), ("Data Ini", True), ("003", True), ("Horizon 003", False), ("orizon Da", False)],
)
def test_partial_project_name_does_not_skip_or_start_inside_tokens(text, matches):
    session, _ = _session([_named_project("key")])
    result = retrieval.suggest_entities(session, "Project", text)

    assert result.status == (EntitySuggestionsStatus.SUGGESTIONS if matches else EntitySuggestionsStatus.NOT_FOUND)
    assert len(result.candidates) == int(matches)


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("count", [10, 11])
def test_name_candidate_cap_counts_only_usable_matches_and_reports_late_issues(partial, count):
    rows = [_named_project(f"key-{index:02}", "Payroll") for index in reversed(range(count))]
    rows.extend([
        _named_project("zz-invalid", "Payroll", status=None),
        _named_project("zz-duplicate", "Payroll"),
        _named_project("zz-duplicate", None, labels_ok=False),
    ])
    session, _ = _session(rows)
    result = _search_names(session, "Project", "Payroll", partial=partial)

    assert result.status == (EntitySuggestionsStatus.SUGGESTIONS if partial else EntityResolutionStatus.AMBIGUOUS)
    assert [candidate.identity.business_id for candidate in result.candidates] == [f"key-{i:02}" for i in range(10)]
    assert result.truncated == (count == 11)
    assert result.issues == (DataIssue(IssueCode.AMBIGUOUS_IDENTITY, 1), DataIssue(IssueCode.MALFORMED_PROPERTIES, 1))


def test_suggestions_order_full_matches_before_prefix_matches_regardless_of_read_order():
    rows = [
        _named_project("b-prefix", "Northstar Analytics"), _named_project("z-full", "Northstar"),
        _named_project("a-prefix", "Initiative Northstar"), _named_project("y-full", "NORTHSTAR"),
    ]
    for read_order in (rows, list(reversed(rows))):
        session, _ = _session(read_order)
        result = retrieval.suggest_entities(session, "Project", "northstar")
        assert result.status == EntitySuggestionsStatus.SUGGESTIONS
        assert [candidate.identity.business_id for candidate in result.candidates] == [
            "y-full", "z-full", "a-prefix", "b-prefix",
        ]


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("count", [1000, 1001])
def test_name_search_checks_physical_row_limit_before_assessing_matches(partial, count):
    rows = [_named_project("a", "Payroll"), _named_project("bad", "Other", status=None)]
    rows.extend(_named_project(f"other-{i}", None) for i in range(count - len(rows)))
    session, tx = _session(rows)
    result = _search_names(session, "Project", "Payroll", partial=partial)

    if count == 1001:
        assert result.status == "search_limit"
        assert result.candidates == result.issues == ()
    else:
        assert result.status == (EntitySuggestionsStatus.SUGGESTIONS if partial else EntityResolutionStatus.FOUND)
        assert result.candidates[0].identity.business_id == "a"
    assert not result.truncated
    tx.run.assert_called_once_with(retrieval._NAME_SCAN_QUERIES["Project"], row_limit=1001)


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("safe_candidate", [False, True])
def test_name_match_diagnostics_distinguish_usable_and_unusable_evidence(partial, safe_candidate):
    rows = [
        _named_employee("duplicate"), _named_employee("duplicate", labels_ok=False, job_title=None),
        _named_employee("duplicate", first_name=None), _named_employee(None),
        _named_employee("wrong-label", labels_ok=False), _named_employee("no-title", job_title=None),
        _named_employee("blank-first", " ", "Ada Ng"), _named_employee("unrelated", "Other", "Person", job_title=None),
    ]
    if safe_candidate:
        rows.append(_named_employee("safe"))
    session, _ = _session(rows)
    result = _search_names(session, "Employee", "Ada Ng", partial=partial)

    assert result.status == ("suggestions" if partial and safe_candidate else "indeterminate")
    assert [candidate.identity.business_id for candidate in result.candidates] == (["safe"] if safe_candidate else [])
    assert result.issues == (
        DataIssue(IssueCode.AMBIGUOUS_IDENTITY, 1), DataIssue(IssueCode.MALFORMED_ENDPOINT, 2),
        DataIssue(IssueCode.MALFORMED_PROPERTIES, 2),
    )


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("identifier, labels_ok", [("possible", True), ("possible", False), (None, True)])
def test_unresolved_name_overflow_prevents_a_unique_result(partial, identifier, labels_ok):
    session, _ = _session([
        _named_project("safe", "Stra\u00dfe"),
        _named_project(identifier, None, name_overflow=True, labels_ok=labels_ok, status=None),
    ])
    result = _search_names(session, "Project", "STRASSE", partial=partial)
    assert result.status == "search_limit"
    assert result.candidates == result.issues == ()
    assert not result.truncated


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("confirmed", [False, True])
def test_name_overflow_can_only_be_ignored_for_an_already_diagnosed_duplicate(partial, confirmed):
    session, _ = _session([
        _named_employee("duplicate", None, name_overflow=True),
        _named_employee("safe"),
        _named_employee("duplicate", "Ada" if confirmed else "Grace"),
    ])
    result = _search_names(session, "Employee", "Ada Ng", partial=partial)
    if confirmed:
        assert result.status == ("suggestions" if partial else "indeterminate")
        assert [candidate.identity.business_id for candidate in result.candidates] == ["safe"]
        assert result.issues == (DataIssue(IssueCode.AMBIGUOUS_IDENTITY, 1),)
    else:
        assert result.status == "search_limit"
        assert result.candidates == result.issues == ()
    assert not result.truncated


@pytest.mark.parametrize("partial", [False, True])
def test_employee_name_overflow_is_unresolved_with_one_readable_name_part(partial):
    session, _ = _session([
        _named_employee("safe"),
        _named_employee("overflow", None, "Hopper", name_overflow=True),
    ])
    result = _search_names(session, "Employee", "Ada Ng", partial=partial)
    assert result.status == "search_limit"
    assert result.candidates == result.issues == ()
    assert not result.truncated


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("rank", [10, 11])
def test_title_overflow_matters_only_in_returned_usable_candidates(partial, rank):
    rows = [_named_employee(f"{i:02}") for i in reversed(range(1, 12)) if i != rank]
    rows.extend([
        _named_employee(f"{rank:02}", job_title=None, title_overflow=True),
        _named_employee("unrelated", "Grace", job_title=None, title_overflow=True),
        _named_employee("bad-label", labels_ok=False, job_title=None, title_overflow=True),
        _named_employee("blank-name", " ", "Ada Ng", job_title=None, title_overflow=True),
    ])
    session, _ = _session(rows)
    result = _search_names(session, "Employee", "Ada Ng", partial=partial)
    if rank == 10:
        assert result.status == "search_limit"
        assert result.candidates == result.issues == ()
        assert not result.truncated
    else:
        assert result.status == ("suggestions" if partial else "ambiguous")
        assert [candidate.identity.business_id for candidate in result.candidates] == [
            f"{i:02}" for i in range(1, 11)
        ]
        assert result.issues == (
            DataIssue(IssueCode.MALFORMED_ENDPOINT, 1), DataIssue(IssueCode.MALFORMED_PROPERTIES, 1),
        )
        assert result.truncated


@pytest.mark.parametrize("partial", [False, True])
def test_name_database_error_discards_partial_read_and_sanitizes_failure(partial):
    session, tx = _session([])

    def broken_records():
        yield {"node": _named_project("key", "Payroll")}
        raise ServiceUnavailable("private server value")

    tx.run.side_effect = lambda *args, **kwargs: broken_records()
    with pytest.raises(retrieval.RetrievalError, match=r"^Entity (resolution|suggestions) failed \(database\)$") as raised:
        _search_names(session, "Project", "Payroll", partial=partial)
    assert raised.value.__context__ is None
    session.close.assert_not_called()
