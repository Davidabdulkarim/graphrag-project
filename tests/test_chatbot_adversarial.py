from itertools import permutations

import pytest

from test_chatbot import (
    harness,
    chatbot,
    rm,
    ADA,
    KATHERINE,
    PROJECT,
    FOUND,
    SKILLS,
    candidate,
    install_reports,
    retrieve,
    terminal,
)


@pytest.mark.parametrize("failure", [
    "wrong_identity",
    "multiple_candidates",
    "empty_candidates",
    "ambiguous",
    "indeterminate",
    "search_limit",
    "duplicate_identity",
    "reversed_candidates",
    "ambiguous_empty",
    "indeterminate_empty",
    "search_limit_empty",
])
def test_fresh_resolution_validation(harness, monkeypatch, failure):
    reports = install_reports(harness, monkeypatch)

    monkeypatch.setattr(chatbot, "MAX_RESOLUTIONS", 2)

    status = rm.EntityResolutionStatus

    failures = {
        "wrong_identity": (
            FOUND, (candidate(KATHERINE),)
        ),
        "multiple_candidates": (
            FOUND, (candidate(ADA), candidate(KATHERINE))
        ),
        "empty_candidates": (
            FOUND, ()
        ),
        "ambiguous": (
            status.AMBIGUOUS, (candidate(ADA),)
        ),
        "indeterminate": (
            status.INDETERMINATE, (candidate(ADA),)
        ),
        "search_limit": (
            status.SEARCH_LIMIT, (candidate(ADA),)
        ),
        "duplicate_identity": (
            FOUND, (candidate(ADA), candidate(ADA))
        ),
        "reversed_candidates": (
            FOUND, (candidate(KATHERINE), candidate(ADA))
        ),
        "ambiguous_empty": (
            status.AMBIGUOUS, ()
        ),
        "indeterminate_empty": (
            status.INDETERMINATE, ()
        ),
        "search_limit_empty": (
            status.SEARCH_LIMIT, ()
        ),
    }

    harness.resolve.side_effect = [
        rm.EntityResolutionResult(
            FOUND, (candidate(ADA),)
        ),
        rm.EntityResolutionResult(*failures[failure]),
    ]

    def proposed(_, result, __):
        member = (
            result.payload["records"][1]["fact"]
            ["edge"]["source"]["entity_ref"]
        )
        return retrieve(
            member,
            kind="entity_ref",
            call_id="skills",
        )

    chat = harness.chat([
        retrieve("Ada Ng", name=reports, kind="full_name"),
        proposed,
        lambda _, result, __: terminal(result=result),
    ])

    with pytest.raises(chatbot.ChatError):
        chat.ask(
            'Reports for employee "Ada Ng" (EMP-000001) and '
            'skills for employee "ADA NG" (EMP-000001)',
            harness.reply("2"),
        )

    harness.operations[SKILLS].assert_not_called()

    assert harness.resolve.call_count == 2
    assert harness.resolve.call_args.args[2] == ADA.business_id
    assert harness.resolve.call_args.kwargs["match_by"] == "id"


@pytest.mark.parametrize(
    "routes",
    list(permutations(("name", "id", "reference"))),
)
@pytest.mark.parametrize("alias", [
    "Ada Ng",
    "ADA NG",
    "ada ng",
    "Ada NG",
    "aDa nG",
])
def test_resolution_budget_consistency(
    harness, monkeypatch, routes, alias
):
    reports = install_reports(harness, monkeypatch)

    monkeypatch.setattr(chatbot, "MAX_QUESTION_REQUESTS", 6)

    harness.resolve.side_effect = [
        rm.EntityResolutionResult(FOUND, (candidate(entity),))
        for entity in (ADA, PROJECT, ADA)
    ]

    def proposed(_, result, __):
        member = (
            result.payload["records"][1]["fact"]
            ["edge"]["source"]["entity_ref"]
        )
        return retrieve(
            member,
            kind="entity_ref",
            call_id="select",
        )

    def choose(prompt):
        monkeypatch.setattr(
            chatbot,
            "MAX_RESOLUTIONS",
            harness.resolve.call_count,
        )
        return harness.reply("2")(prompt)

    def retry(route, index):
        def step(_, result, __):
            assert result.payload == {"status": "work_limit"}

            first = harness.exchanges[0].steps[1][1]
            reference = (
                first.payload["records"][0]["fact"]
                ["identity"]["entity_ref"]
            )

            targets = {
                "name": ("full_name", alias),
                "id": ("id", ADA.business_id),
                "reference": ("entity_ref", reference),
            }

            kind, value = targets[route]

            return retrieve(
                value,
                kind=kind,
                call_id=f"retry-{index}",
            )

        return step

    def finish(_, result, __):
        assert result.payload == {"status": "work_limit"}

        first = harness.exchanges[0].steps[1][1]

        return terminal(result=first, excerpts=True)

    chat = harness.chat([
        retrieve(ADA.business_id, name=reports),
        proposed,
        *(retry(route, i) for i, route in enumerate(routes)),
        finish,
    ], max_requests=6)

    output = chat.ask(
        'Reports for employee "Ada Ng" (EMP-000001) and '
        'skills for employee "ADA NG" (EMP-000001) and '
        'explain project "Platform" (PRJ-000001) and '
        'projects for DEP-000001',
        choose,
    )

    assert output.startswith("Partial answer\n")
    harness.operations[SKILLS].assert_not_called()
    assert harness.resolve.call_count == 3
    assert len(harness.notes) == 1
