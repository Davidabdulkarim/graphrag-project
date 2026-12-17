"""Authorization boundaries for upward reporting paths and their disclosed evidence."""

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from graphrag import graph_retriever as g
from graphrag.authorization import AccessDenied
from graphrag.qa_evidence import prepare_evidence
from graphrag.retrieval_models import EntityIdentity
from integration.publication_fixture import fixture_reader
from test_authorization import COLLAB, D, E, H, HR, NOW, PERSONNEL, graph_session, setup_authority
from test_graph_retriever import _employee


@pytest.fixture(params=[(D, PERSONNEL), (H, HR)], ids=["team", "hr"])
def scope(request):
    role, purpose = request.param

    def build(*, inside=(), published=(), restricted=(), employee=True):
        context, facts = setup_authority("Clara", (E, role) if employee else (role,), purpose)
        population = frozenset({"Alice", *inside})
        return context, replace(
            facts, directory=frozenset({"Alice", *published}),
            supervised=frozenset(("Engineering", key) for key in population) if role == D else frozenset(),
            hr_population=population if role == H else frozenset(),
            restricted=frozenset(EntityIdentity("Employee", key) for key in restricted),
        )

    return build


def reporting_reader(authority, links, *, clock=lambda: NOW):
    """Resolve each outgoing edge by token so unexpected traversal is observable."""
    context, facts = authority
    session, tx = graph_session()
    api = fixture_reader(session, clock=clock, context=context, purpose=facts.purpose,
                         source=SimpleNamespace(snapshot=lambda *_: facts))
    tx.run.reset_mock()
    visited = []

    def run(query, **params):
        if query == g._EMPLOYEE_ANCHOR:
            return [{"node": _employee(params["id"])}]
        assert query == g._REPORTS_TO
        employee = params["token"].removeprefix("token-")
        visited.append(employee)
        managers = links.get(employee, ())
        if isinstance(managers, str):
            managers = (managers,)
        return [{"node": _employee(key)} for key in managers]

    tx.run.side_effect = run
    return api, session, tx, visited


def check_path(authority, links, expected, queries, *, truncated=False):
    api, _, tx, visited = reporting_reader(authority, links)
    return assert_path(api, tx, visited, expected, queries, truncated)


def assert_path(api, tx, visited, expected, queries, truncated=False):
    tx.run.reset_mock()
    visited.clear()
    response = api.get_management_chain("Alice")
    assert tuple(hop.manager.employee_id for hop in response.value.hops) == expected
    assert tuple((hop.evidence.source.business_id, hop.evidence.target.business_id)
                 for hop in response.value.hops) == tuple(zip(("Alice", *expected), expected))
    assert tuple(visited) == queries
    assert tx.run.call_count == 1 + len(queries)
    assert response.value.truncated is truncated
    payload = prepare_evidence(response).payload
    assert "termination" not in payload
    assert payload["source_truncated"]["hops"] is truncated
    return response, payload


@pytest.mark.parametrize("inside,published,restricted,expected,queries", [
    pytest.param(("Erik", "Bob"), (), (), ("Erik", "Bob"), ("Alice", "Erik", "Bob"), id="internal"),
    pytest.param(("Erik",), ("Bob",), (), ("Erik", "Bob"), ("Alice", "Erik"), id="external-after-prefix"),
    pytest.param(("Bob",), ("Erik",), (), ("Erik",), ("Alice",), id="no-reentry"),
    pytest.param(("Bob",), (), (), (), ("Alice",), id="hidden-intermediate"),
    pytest.param((), ("Erik",), ("Erik",), (), ("Alice",), id="restricted-directory"),
    pytest.param(("Erik",), ("Erik",), ("Erik",), (), ("Alice",), id="restricted-population"),
])
def test_population_boundary(scope, inside, published, restricted, expected, queries):
    authority = scope(inside=inside, published=published, restricted=restricted)
    check_path(authority, {"Alice": "Erik", "Erik": "Bob"}, expected, queries)


@pytest.mark.parametrize("inside,published,expected,queries", [
    ((), (), (), ("Alice",)),
    ((), ("Clara",), ("Clara",), ("Alice",)),
    (("Clara",), (), ("Clara", "David"), ("Alice", "Clara")),
])
def test_caller_as_manager_has_no_implicit_self_grant(scope, inside, published, expected, queries):
    authority = scope(inside=inside, published=(*published, "David"))
    check_path(authority, {"Alice": "Clara", "Clara": "David"}, expected, queries)


def test_external_relationships_cannot_affect_visible_evidence(scope):
    authority = scope(published=("Bob", "David"))
    links = {"Alice": "Bob"}
    api, _, tx, visited = reporting_reader(authority, links)
    baseline = assert_path(api, tx, visited, ("Bob",), ("Alice",))
    for targets in ("David", "Alice", "Unknown", "Bob", ("David", "Unknown"), ("David", "David")):
        links["Bob"] = targets
        assert assert_path(api, tx, visited, ("Bob",), ("Alice",)) == baseline


def test_directory_does_not_authorize_anchor(scope):
    api, _, tx, _ = reporting_reader(scope(published=("Bob",)), {"Bob": "David"})
    with pytest.raises(AccessDenied):
        api.get_management_chain("Bob")
    tx.run.assert_not_called()


def test_directory_access_requires_employee_role(scope):
    check_path(scope(published=("Bob",), employee=False), {"Alice": "Bob"}, (), ("Alice",))


@pytest.mark.parametrize("restricted,expected", [
    ((), ("Bob", "David")), (("Bob",), ()), (("David",), ("Bob",)),
])
def test_self_chain_stops_before_restricted_manager(restricted, expected):
    context, facts = setup_authority("Alice", (E,), COLLAB)
    facts = replace(facts, directory=frozenset({"Alice", "Bob", "David"}),
                    restricted=frozenset(EntityIdentity("Employee", key) for key in restricted))
    check_path((context, facts), {"Alice": "Bob", "Bob": "David"}, expected, ("Alice", *expected))


@pytest.mark.parametrize("purpose,expected,queries", [
    (PERSONNEL, ("Erik", "Bob"), ("Alice", "Erik")), (HR, ("Erik",), ("Alice",)),
])
def test_combined_roles_preserve_purpose_boundaries(purpose, expected, queries):
    context, facts = setup_authority("Clara", (E, D, H), purpose)
    facts = replace(facts, supervised=frozenset({("Engineering", "Alice"), ("Engineering", "Erik")}),
                    hr_population=frozenset({"Alice", "Bob", "David"}),
                    directory=frozenset({"Alice", "Erik", "Bob", "David"}))
    check_path((context, facts), {"Alice": "Erik", "Erik": "Bob", "Bob": "David"}, expected, queries)


@pytest.mark.parametrize("links,expected", [
    pytest.param({"Alice": "Alice"}, (), id="self-loop"),
    pytest.param({"Alice": "Erik", "Erik": "Alice"}, ("Erik",), id="back-to-anchor"),
    pytest.param({"Alice": "Erik", "Erik": "Bob", "Bob": "Erik"}, ("Erik", "Bob"), id="cycle-after-prefix"),
])
def test_cycles_preserve_only_unambiguous_prefix(scope, links, expected):
    check_path(scope(inside=("Erik", "Bob")), links, expected, ("Alice", *expected))


def test_ambiguous_managers_are_indistinguishable_from_missing_manager(scope):
    authority = scope(inside=("Erik", "Bob"))
    links = {}
    api, _, tx, visited = reporting_reader(authority, links)
    baseline = assert_path(api, tx, visited, (), ("Alice",))
    for managers in (("Erik", "Bob"), ("Erik", "Hidden"), ("Erik", "Erik"), ("Hidden", "Private")):
        links["Alice"] = managers
        assert assert_path(api, tx, visited, (), ("Alice",)) == baseline


def depth_chain(extra):
    managers = tuple(f"Manager-{i}" for i in range(1, 17))
    links = dict(zip(("Alice", *managers[:-1]), managers))
    if extra != "absent":
        links[managers[-1]] = "Alice" if extra == "cycle" else "Next"
    return managers, links


@pytest.mark.parametrize("extra", ["published", "hidden", "absent", "cycle"])
def test_self_depth_limit_requires_visible_continuation(extra):
    context, facts = setup_authority()
    managers, links = depth_chain(extra)
    visible = managers + ("Next",) if extra == "published" else managers
    facts = replace(facts, directory=facts.directory.union(visible))
    check_path((context, facts), links, managers, ("Alice", *managers), truncated=extra == "published")


@pytest.mark.parametrize("extra", ["absent", "inside", "published", "hidden", "restricted", "cycle", "boundary"])
def test_depth_limit_discloses_only_visible_continuation(scope, extra):
    managers, links = depth_chain(extra)
    inside = managers + ("Next",) if extra == "inside" else managers
    published = ("Next",) if extra in ("published", "restricted") else ()
    queries = ("Alice", *managers)
    if extra == "boundary":
        inside, published, queries = managers[:-1], managers[-1:], queries[:-1]
    authority = scope(inside=inside, published=published, restricted=("Next",) if extra == "restricted" else ())
    check_path(authority, links, managers, queries, truncated=extra in ("inside", "published"))


@pytest.mark.parametrize("expires", ["grant", "identity"])
@pytest.mark.parametrize("phase", ["traversal", "transaction"])
def test_expiry_blocks_chain_release(expires, phase):
    context, facts = setup_authority("Clara", (E, D), PERSONNEL)
    now = NOW
    expiry = NOW + timedelta(minutes=1)
    if expires == "grant":
        facts = replace(facts, valid_until=expiry)
    else:
        context = replace(context, principal=replace(context.principal, valid_until=expiry))
    api, session, tx, visited = reporting_reader((context, facts), {"Alice": "Erik"}, clock=lambda: now)
    run = tx.run.side_effect

    def traverse(query, **params):
        nonlocal now
        result = run(query, **params)
        if phase == "traversal" and query == g._REPORTS_TO:
            now = expiry
        return result

    def finish(callback):
        nonlocal now
        result = callback(tx)
        assert phase == "transaction", "Expired evidence escaped the transaction callback"
        now = expiry
        return result

    tx.run.side_effect = traverse
    session.execute_read.side_effect = finish
    with pytest.raises(AccessDenied):
        api.get_management_chain("Alice")
    assert now == expiry and visited
