import pytest

from test_chatbot import (
    harness,
    rm,
    ADA,
    GRACE,
    SKILLS,
    assert_complete_evidence,
    candidate,
    retrieve,
    terminal,
    unexpected_reply,
)


@pytest.mark.parametrize("reverse", [False, True])
def test_same_name_distinct_skill_evidence(harness, reverse):
    proficiency = next(iter(rm.Proficiency))

    profiles = {
        ADA: ("SKL-000001", "Python", 5.0),
        GRACE: ("SKL-000002", "Java", 2.0),
    }

    def skill_result(identity):
        skill_id, name, years = profiles[identity]

        return rm.EmployeeSkillsResult(
            rm.LookupStatus.FOUND,
            candidate(identity).summary,
            skills=(
                rm.EmployeeSkill(
                    skill_id,
                    name,
                    "Programming",
                    proficiency,
                    years,
                    rm.EdgeEvidence(
                        identity,
                        "HAS_SKILL",
                        rm.EntityIdentity("Skill", skill_id),
                    ),
                ),
            ),
        )

    first, second = (
        (GRACE, ADA) if reverse else (ADA, GRACE)
    )

    harness.operations[SKILLS].side_effect = [
        skill_result(first),
        skill_result(second),
    ]

    def verify(result, identity):
        records = result.payload["records"]

        anchor = records[0]["fact"]

        assert anchor["first_name"] == "Ada"
        assert anchor["last_name"] == "Ng"

        assert (
            anchor["identity"]["business_id"]
            == identity.business_id
        )

        rows = [
            row for row in records
            if row["collection"] == "skills"
        ]

        assert len(rows) == 1

        row = rows[0]
        fact = row["fact"]

        skill_id, name, years = profiles[identity]

        assert fact["name"] == name
        assert fact["years_experience"] == years
        assert fact["proficiency"] == str(proficiency)

        edge = fact["edge"]

        assert edge["relationship_type"] == "HAS_SKILL"

        assert (
            edge["source"]["business_id"]
            == identity.business_id
        )

        assert (
            edge["source"]["entity_ref"]
            == anchor["identity"]["entity_ref"]
        )

        assert edge["target"]["business_id"] == skill_id

        return row["evidence_ref"]

    saved = {}

    def next_employee(_, result, __):
        saved["first_citation"] = verify(result, first)

        return retrieve(
            second.business_id,
            call_id="second",
        )

    def finish(declarations, result, _):
        second_citation = verify(result, second)

        assert second_citation != saved["first_citation"]

        assert (
            "Current mode is normal"
            in declarations[-1].description
        )

        answer = terminal(citation=second_citation)

        answer.arguments["statements"][0][
            "evidence_refs"
        ].append(saved["first_citation"])

        return answer

    chat = harness.chat([
        retrieve(first.business_id, call_id="first"),
        next_employee,
        finish,
    ])

    output = chat.ask(
        f"Compare {first.business_id} and "
        f"{second.business_id}",
        unexpected_reply,
    )

    assert_complete_evidence(output)
    assert "Partial answer" not in output

    assert [
        call.args[1]
        for call in harness.operations[SKILLS].call_args_list
    ] == [
        first.business_id,
        second.business_id,
    ]

    assert not harness.session_open

from datetime import date

from test_chatbot import (
    chatbot,
    KATHERINE,
    PROJECT,
    PROJECTS,
    STAFFING,
    CONTEXT,
    FOUND,
    observed_questions,
)


PROJECT_TWO = rm.EntityIdentity(
    "Project", "PRJ-000002"
)


# ==================================================
# 2. Changed skills between successive questions
# ==================================================

@pytest.mark.parametrize(
    "before,after",
    [
        (("Python", 2.0), ("Python", 5.0)),
        (("Python", 5.0), ("Java", 2.0)),
        (("Python", 5.0), None),
        (None, ("Python", 3.0)),
    ],
)
def test_changed_skills_are_read_fresh(
    harness, observed_questions, before, after
):
    proficiency = next(iter(rm.Proficiency))

    def make_result(profile):
        skills = ()

        if profile is not None:
            name, years = profile
            skill_id = (
                "SKL-000001"
                if name == "Python"
                else "SKL-000002"
            )

            skills = (
                rm.EmployeeSkill(
                    skill_id,
                    name,
                    "Programming",
                    proficiency,
                    years,
                    rm.EdgeEvidence(
                        ADA,
                        "HAS_SKILL",
                        rm.EntityIdentity(
                            "Skill", skill_id
                        ),
                    ),
                ),
            )

        return rm.EmployeeSkillsResult(
            rm.LookupStatus.FOUND,
            candidate(ADA).summary,
            skills=skills,
        )

    harness.operations[SKILLS].side_effect = [
        make_result(before),
        make_result(after),
    ]

    saved = {}

    def verify(result, expected):
        rows = [
            row
            for row in result.payload["records"]
            if row["collection"] == "skills"
        ]

        if expected is None:
            assert rows == []
        else:
            assert len(rows) == 1
            assert rows[0]["fact"]["name"] == expected[0]
            assert (
                rows[0]["fact"]["years_experience"]
                == expected[1]
            )

        return rows

    def first_answer(_, result, __):
        rows = verify(result, before)

        saved["citations"] = [
            row["evidence_ref"]
            for row in result.payload["records"]
        ]

        return terminal(citation=rows[0]["evidence_ref"]) if rows else terminal(result=result)

    def second_answer(_, result, __):
        rows = verify(result, after)

        ledger = observed_questions[-1].ledger

        for reference in saved["citations"]:
            assert not ledger.has_citation(reference)

        if rows:
            return terminal(
                citation=rows[0]["evidence_ref"]
            )

        return terminal(result=result)

    chat = harness.chat(
        [
            retrieve(ADA.business_id),
            first_answer,
        ],
        [
            retrieve(ADA.business_id),
            second_answer,
        ],
    )

    assert chat.ask(
        "Skills for EMP-000001?",
        unexpected_reply,
    ).startswith("- Recorded fact")

    assert chat.ask(
        "For the same employee, what skills are recorded?",
        unexpected_reply,
    ).startswith("- Recorded fact")

    assert harness.operations[SKILLS].call_count == 2
    assert harness.resolve.call_count == 2
    assert chat.focus == (ADA,)
    assert not harness.session_open


# ==================================================
# 3. Shared and unique employees across projects
# ==================================================

@pytest.mark.parametrize("reverse", [False, True])
def test_overlapping_project_members(
    harness, monkeypatch, reverse
):
    monkeypatch.setattr(
        chatbot, "MAX_RETRIEVALS", 6
    )
    monkeypatch.setattr(
        chatbot, "MAX_RESOLUTIONS", 8
    )
    monkeypatch.setattr(
        chatbot, "MAX_QUESTION_REQUESTS", 8
    )

    memberships = {
        PROJECT: (ADA, GRACE),
        PROJECT_TWO: (ADA, KATHERINE),
    }

    first, second = (
        (PROJECT_TWO, PROJECT)
        if reverse
        else (PROJECT, PROJECT_TWO)
    )

    def staffing_result(_, identifier):
        project = rm.EntityIdentity(
            "Project", identifier
        )

        return rm.ProjectStaffingResult(
            rm.LookupStatus.FOUND,
            candidate(project).summary,
            assignments=tuple(
                rm.ProjectAssignment(
                    candidate(employee).summary,
                    "Engineer",
                    50,
                    None,
                    None,
                    rm.EdgeEvidence(
                        employee,
                        "WORKS_ON",
                        project,
                    ),
                )
                for employee in memberships[project]
            ),
        )

    harness.operations[
        STAFFING
    ].side_effect = staffing_result

    references = {}
    evidence = []

    def collect_members(result, project):
        rows = [
            row
            for row in result.payload["records"]
            if row["collection"] == "assignments"
        ]

        actual = set()

        for row in rows:
            edge = row["fact"]["edge"]
            source = edge["source"]

            assert (
                edge["target"]["business_id"]
                == project.business_id
            )

            employee_id = source["business_id"]
            actual.add(employee_id)

            if employee_id in references:
                assert (
                    references[employee_id]
                    == source["entity_ref"]
                )

            references[employee_id] = (
                source["entity_ref"]
            )

            evidence.append(row["evidence_ref"])

        assert actual == {
            employee.business_id
            for employee in memberships[project]
        }

    def second_project(_, result, __):
        collect_members(result, first)

        return retrieve(
            second.business_id,
            name=STAFFING,
            call_id="project-two",
        )

    def first_employee(_, result, __):
        collect_members(result, second)

        return retrieve(
            references[ADA.business_id],
            kind="entity_ref",
            call_id="shared",
        )

    def next_employee(identity, call_id):
        def step(_, result, __):
            evidence.append(
                result.payload["records"][0][
                    "evidence_ref"
                ]
            )

            return retrieve(
                references[identity.business_id],
                kind="entity_ref",
                call_id=call_id,
            )

        return step

    def finish(declarations, result, _):
        assert (
            "Current mode is normal"
            in declarations[-1].description
        )

        evidence.append(
            result.payload["records"][0][
                "evidence_ref"
            ]
        )

        answer = terminal(result=result)

        answer.arguments["statements"][0][
            "evidence_refs"
        ] = list(dict.fromkeys(evidence))

        return answer

    chat = harness.chat(
        [
            retrieve(
                first.business_id,
                name=STAFFING,
                call_id="project-one",
            ),
            second_project,
            first_employee,
            next_employee(GRACE, "unique-one"),
            next_employee(KATHERINE, "unique-two"),
            finish,
        ],
        max_requests=6,
    )

    output = chat.ask(
        f"Staffing and skills for "
        f"{first.business_id} and "
        f"{second.business_id}?",
        unexpected_reply,
    )

    assert_complete_evidence(output)

    assert [
        call.args[1]
        for call in harness.operations[
            SKILLS
        ].call_args_list
    ] == [
        ADA.business_id,
        GRACE.business_id,
        KATHERINE.business_id,
    ]

    assert harness.operations[
        STAFFING
    ].call_count == 2

    assert not harness.session_open


# ==================================================
# 4. Repeated identity corrections
# ==================================================

@pytest.mark.parametrize("reverse", [False, True])
def test_successive_verified_identity_corrections(
    harness, observed_questions, reverse
):
    first, middle, last = (
        (KATHERINE, GRACE, ADA)
        if reverse
        else (ADA, GRACE, KATHERINE)
    )

    harness.operations[SKILLS].side_effect = [
        rm.EmployeeSkillsResult(
            rm.LookupStatus.NOT_FOUND
        ),
        rm.EmployeeSkillsResult(
            rm.LookupStatus.FOUND,
            candidate(middle).summary,
        ),
        rm.EmployeeSkillsResult(
            rm.LookupStatus.NOT_FOUND
        ),
        rm.EmployeeSkillsResult(
            rm.LookupStatus.FOUND,
            candidate(last).summary,
        ),
    ]

    saved = {}

    def first_answer(_, result, __):
        identity = result.payload["records"][0][
            "fact"
        ]["identity"]

        assert (
            identity["business_id"]
            == middle.business_id
        )

        saved["citation"] = result.payload[
            "records"
        ][0]["evidence_ref"]

        saved["reference"] = identity["entity_ref"]

        return terminal(result=result)

    def second_answer(_, result, __):
        identity = result.payload["records"][0][
            "fact"
        ]["identity"]

        assert (
            identity["business_id"]
            == last.business_id
        )

        ledger = observed_questions[-1].ledger

        assert not ledger.has_citation(
            saved["citation"]
        )

        assert ledger.resolve_entity_ref(
            saved["reference"]
        ) is None

        return terminal(result=result)

    chat = harness.chat(
        [
            retrieve(first.business_id),
            first_answer,
        ],
        [
            retrieve(middle.business_id),
            second_answer,
        ],
    )

    assert chat.ask(
        f"Skills for {first.business_id}?",
        harness.reply(middle.business_id),
    ).startswith("- Recorded fact")

    assert chat.focus == (middle,)

    assert chat.ask(
        f"Skills for {middle.business_id}?",
        harness.reply(last.business_id),
    ).startswith("- Recorded fact")

    assert chat.focus == (last,)

    assert [
        call.args[1]
        for call in harness.operations[
            SKILLS
        ].call_args_list
    ] == [
        first.business_id,
        middle.business_id,
        middle.business_id,
        last.business_id,
    ]

    assert not harness.session_open


# ==================================================
# 5. Simultaneous budget exhaustion
# ==================================================

@pytest.mark.parametrize("limit", [1, 2, 3])
@pytest.mark.parametrize("complete", [False, True])
def test_combined_budget_boundaries(
    harness, monkeypatch, limit, complete
):
    monkeypatch.setattr(
        chatbot, "MAX_RETRIEVALS", limit
    )
    monkeypatch.setattr(
        chatbot, "MAX_RESOLUTIONS", limit
    )
    monkeypatch.setattr(
        chatbot, "MAX_QUESTION_REQUESTS", limit + 1
    )

    identities = (ADA, GRACE, KATHERINE)

    targets = identities[:limit]

    if not complete:
        if limit == 3:
            targets = (
                ADA,
                GRACE,
                KATHERINE,
                rm.EntityIdentity(
                    "Employee", "EMP-000004"
                ),
            )
        else:
            targets = identities[:limit + 1]

    def finish(declarations, result, _):
        assert [
            tool.name for tool in declarations
        ] == ["submit_answer"]

        assert harness.resolve.call_count == limit

        assert harness.operations[
            SKILLS
        ].call_count == limit

        mode = (
            "normal" if complete else "excerpts"
        )

        assert (
            f"Current mode is {mode}"
            in declarations[0].description
        )

        return terminal(
            result=result,
            excerpts=not complete,
        )

    script = [
        retrieve(
            identity.business_id,
            call_id=f"employee-{index}",
        )
        for index, identity in enumerate(
            targets[:limit]
        )
    ]

    script.append(finish)

    chat = harness.chat(
        script,
        max_requests=limit + 1,
    )

    identifiers = " and ".join(
        identity.business_id
        for identity in targets
    )

    question = f"Skills for {identifiers}?"

    output = chat.ask(
        question,
        unexpected_reply,
    )

    if complete:
        if limit == 1:
            assert output.startswith("- Recorded fact [E.")
        else:
            assert_complete_evidence(output)
        assert "budget prevented" not in output
    else:
        assert output.startswith("Partial answer")
        assert "budget prevented" in output

    assert chat.remaining_requests == 0
    assert not harness.session_open


# ==================================================
# 6. Changed project relationships between questions
# ==================================================

@pytest.mark.parametrize(
    "before,after",
    [
        ((PROJECT,), (PROJECT_TWO,)),
        ((PROJECT,), (PROJECT, PROJECT_TWO)),
        ((PROJECT, PROJECT_TWO), (PROJECT_TWO,)),
        ((PROJECT,), ()),
        ((), (PROJECT_TWO,)),
    ],
)
def test_changed_project_relationships_are_read_fresh(
    harness, observed_questions, before, after
):
    def make_result(projects):
        return rm.EmployeeProjectsResult(
            rm.LookupStatus.FOUND,
            candidate(ADA).summary,
            assignments=tuple(
                rm.EmployeeProjectAssignment(
                    candidate(project).summary,
                    "Engineer",
                    50.0,
                    date(2026, 1, 1),
                    date(2026, 12, 31),
                    rm.EdgeEvidence(
                        ADA,
                        "WORKS_ON",
                        project,
                    ),
                )
                for project in projects
            ),
        )

    harness.operations[PROJECTS].side_effect = [
        make_result(before),
        make_result(after),
    ]

    saved = {}

    def verify(result, expected):
        rows = [
            row
            for row in result.payload["records"]
            if row["collection"] == "assignments"
        ]

        actual = set()

        for row in rows:
            edge = row["fact"]["edge"]

            assert (
                edge["source"]["business_id"]
                == ADA.business_id
            )

            assert (
                edge["relationship_type"]
                == "WORKS_ON"
            )

            actual.add(
                edge["target"]["business_id"]
            )

        assert actual == {
            project.business_id
            for project in expected
        }

        assert len(rows) == len(expected)
        return rows

    def first_answer(_, result, __):
        rows = verify(result, before)

        saved["citations"] = [
            row["evidence_ref"]
            for row in result.payload["records"]
        ]

        return terminal(citation=rows[0]["evidence_ref"]) if rows else terminal(result=result)

    def second_answer(_, result, __):
        rows = verify(result, after)

        ledger = observed_questions[-1].ledger

        for reference in saved["citations"]:
            assert not ledger.has_citation(reference)

        if not rows:
            return terminal(result=result)
        answer = terminal(citation=rows[0]["evidence_ref"])
        answer.arguments["statements"][0]["evidence_refs"] = [row["evidence_ref"] for row in rows]
        return answer

    chat = harness.chat(
        [
            retrieve(
                ADA.business_id,
                name=PROJECTS,
            ),
            first_answer,
        ],
        [
            retrieve(
                ADA.business_id,
                name=PROJECTS,
            ),
            second_answer,
        ],
    )

    for _ in range(2):
        output = chat.ask(
            "Projects for EMP-000001?",
            unexpected_reply,
        )

        assert output.startswith("- Recorded fact")
        assert "Partial answer" not in output

    assert harness.operations[
        PROJECTS
    ].call_count == 2

    assert harness.resolve.call_count == 2
    assert chat.focus == ((ADA, *after) if len(after) == 1 else (ADA,))
    assert not harness.session_open

# ==================================================
# 7. Deadline after previously successful retrieval
# ==================================================

@pytest.mark.parametrize(
    "first_tool,second_tool",
    [
        (SKILLS, PROJECTS),
        (PROJECTS, SKILLS),
    ],
)
@pytest.mark.parametrize(
    "phase",
    ["retrieval", "model"],
)
def test_deadline_after_successful_read(
    harness, first_tool, second_tool, phase
):
    operation = harness.operations[second_tool]
    original = operation.side_effect

    def late_retrieval(*args, **kwargs):
        result = original(*args, **kwargs)
        harness.now = 60.0
        return result

    if phase == "retrieval":
        operation.side_effect = late_retrieval

    def next_read(_, result, __):
        assert result.payload["records"]

        if phase == "model":
            harness.now = 60.0

        return retrieve(
            ADA.business_id,
            name=second_tool,
            call_id="late",
        )

    chat = harness.chat([
        retrieve(
            ADA.business_id,
            name=first_tool,
            call_id="first",
        ),
        next_read,
    ])

    chat.focus = (GRACE,)

    with pytest.raises(
        chatbot.ChatError,
        match="active time limit",
    ):
        chat.ask(
            "Skills and projects for EMP-000001?",
            unexpected_reply,
        )

    harness.operations[first_tool].assert_called_once()

    if phase == "retrieval":
        operation.assert_called_once()
    else:
        operation.assert_not_called()

    assert chat.focus == (GRACE,)
    assert not harness.session_open
    assert len(harness.exchanges[0].steps) == 2


# ==================================================
# 8. Employee removed between successive questions
# ==================================================

@pytest.mark.parametrize("tool", [SKILLS, PROJECTS])
@pytest.mark.parametrize("replacement", [GRACE, KATHERINE])
def test_removed_employee_requires_fresh_identity(
    harness, observed_questions, tool, replacement
):
    result_type = (
        rm.EmployeeSkillsResult
        if tool == SKILLS
        else rm.EmployeeProjectsResult
    )

    harness.resolve.side_effect = [
        rm.EntityResolutionResult(
            FOUND,
            (candidate(ADA),),
        ),
        rm.EntityResolutionResult(
            rm.EntityResolutionStatus.NOT_FOUND,
        ),
        rm.EntityResolutionResult(
            FOUND,
            (candidate(replacement),),
        ),
    ]

    harness.operations[tool].side_effect = [
        result_type(
            rm.LookupStatus.FOUND,
            candidate(ADA).summary,
        ),
        result_type(
            rm.LookupStatus.FOUND,
            candidate(replacement).summary,
        ),
    ]

    saved = {}

    def first_answer(_, result, __):
        row = result.payload["records"][0]

        identity = row["fact"]["identity"]

        assert identity["business_id"] == ADA.business_id

        saved["citation"] = row["evidence_ref"]
        saved["reference"] = identity["entity_ref"]

        return terminal(result=result)

    def second_answer(_, result, __):
        identity = result.payload["records"][0][
            "fact"
        ]["identity"]

        assert (
            identity["business_id"]
            == replacement.business_id
        )

        assert result.payload["target_corrected"]

        ledger = observed_questions[-1].ledger

        assert not ledger.has_citation(
            saved["citation"]
        )

        assert ledger.resolve_entity_ref(
            saved["reference"]
        ) is None

        return terminal(result=result)

    chat = harness.chat(
        [
            retrieve(ADA.business_id, name=tool),
            first_answer,
        ],
        [
            retrieve(ADA.business_id, name=tool),
            second_answer,
        ],
    )

    subject = "Skills" if tool == SKILLS else "Projects"

    question = f"{subject} for EMP-000001?"

    assert chat.ask(
        question,
        unexpected_reply,
    ).startswith("- Recorded fact")

    assert chat.focus == (ADA,)

    assert chat.ask(
        question,
        harness.reply(replacement.business_id),
    ).startswith("- Recorded fact")

    assert chat.focus == (replacement,)

    assert [
        call.args[1]
        for call in harness.operations[tool].call_args_list
    ] == [
        ADA.business_id,
        replacement.business_id,
    ]

    assert harness.resolve.call_count == 3
    assert len(harness.notes) == 1
    assert not harness.session_open

# ==================================================
# 9. Multiple identity corrections in one question
# ==================================================

@pytest.mark.parametrize("tool", [SKILLS, PROJECTS])
@pytest.mark.parametrize("reverse", [False, True])
def test_multiple_corrections_in_one_question(
    harness, observed_questions, monkeypatch,
    tool, reverse
):
    monkeypatch.setattr(
        chatbot, "MAX_RESOLUTIONS", 8
    )
    monkeypatch.setattr(
        chatbot, "MAX_RETRIEVALS", 6
    )
    monkeypatch.setattr(
        chatbot, "MAX_QUESTION_REQUESTS", 8
    )

    first, middle, last = (
        (KATHERINE, GRACE, ADA)
        if reverse
        else (ADA, GRACE, KATHERINE)
    )

    result_type = (
        rm.EmployeeSkillsResult
        if tool == SKILLS
        else rm.EmployeeProjectsResult
    )

    harness.operations[tool].side_effect = [
        result_type(rm.LookupStatus.NOT_FOUND),
        result_type(rm.LookupStatus.NOT_FOUND),
        result_type(
            rm.LookupStatus.FOUND,
            candidate(last).summary,
        ),
    ]

    def select(prompt):
        replacement = (
            middle if not harness.notes else last
        )

        return harness.reply(
            replacement.business_id
        )(prompt)

    def finish(_, result, __):
        identity = result.payload["records"][0][
            "fact"
        ]["identity"]

        assert (
            identity["business_id"]
            == last.business_id
        )

        question = observed_questions[-1]

        subjects = {
            chatbot._work_subject(question, work)
            for work in question.required
        }

        assert last in subjects
        assert first not in subjects
        assert middle not in subjects

        return terminal(result=result)

    chat = harness.chat([
        retrieve(first.business_id, name=tool),
        finish,
    ])

    subject = (
        "Skills" if tool == SKILLS else "Projects"
    )

    output = chat.ask(
        f"{subject} for {first.business_id}?",
        select,
    )

    assert output.startswith("- Recorded fact")

    assert [
        call.args[1]
        for call in harness.operations[
            tool
        ].call_args_list
    ] == [
        first.business_id,
        middle.business_id,
        last.business_id,
    ]

    assert chat.focus == (last,)
    assert len(harness.notes) == 2
    assert not harness.session_open


# ==================================================
# 10. Conflicting retrieval identities
# ==================================================

@pytest.mark.parametrize("tool", [SKILLS, PROJECTS])
@pytest.mark.parametrize(
    "requested,returned",
    [
        (ADA, GRACE),
        (GRACE, ADA),
    ],
)
def test_conflicting_retrieval_identity(
    harness, tool, requested, returned
):
    result_type = (
        rm.EmployeeSkillsResult
        if tool == SKILLS
        else rm.EmployeeProjectsResult
    )

    harness.operations[tool].side_effect = [
        result_type(
            rm.LookupStatus.FOUND,
            candidate(returned).summary,
        )
    ]

    def finish(_, result, __):
        records = result.payload.get("records", [])

        for row in records:
            identity = row["fact"].get("identity")

            if identity is not None:
                assert (
                    identity["business_id"]
                    != returned.business_id
                ), (
                    "Retrieval returned evidence "
                    "for a different employee"
                )

        return terminal()

    chat = harness.chat([
        retrieve(requested.business_id, name=tool),
        finish,
    ])

    subject = (
        "Skills" if tool == SKILLS else "Projects"
    )

    try:
        output = chat.ask(
            f"{subject} for {requested.business_id}?",
            unexpected_reply,
        )
    except chatbot.ChatError:
        pass
    else:
        assert not output.startswith("- Recorded fact")

    assert returned not in chat.focus
    assert not harness.session_open


# ==================================================
# 11. Conflicting relationship evidence
# ==================================================

@pytest.mark.parametrize(
    "requested,other",
    [
        (ADA, GRACE),
        (GRACE, ADA),
    ],
)
def test_conflicting_skill_relationship(
    harness, requested, other
):
    skill_id = "SKL-000001"

    harness.operations[SKILLS].side_effect = [
        rm.EmployeeSkillsResult(
            rm.LookupStatus.FOUND,
            candidate(requested).summary,
            skills=(
                rm.EmployeeSkill(
                    skill_id,
                    "Python",
                    "Programming",
                    next(iter(rm.Proficiency)),
                    5.0,
                    rm.EdgeEvidence(
                        other,
                        "HAS_SKILL",
                        rm.EntityIdentity(
                            "Skill", skill_id
                        ),
                    ),
                ),
            ),
        )
    ]

    def finish(_, result, __):
        rows = [
            row
            for row in result.payload.get(
                "records", []
            )
            if row["collection"] == "skills"
        ]

        for row in rows:
            edge = row["fact"]["edge"]

            assert (
                edge["source"]["business_id"]
                == requested.business_id
            ), (
                "Skill evidence belongs to "
                "a different employee"
            )

        return terminal()

    chat = harness.chat([
        retrieve(requested.business_id),
        finish,
    ])

    try:
        output = chat.ask(
            f"Skills for {requested.business_id}?",
            unexpected_reply,
        )
    except chatbot.ChatError:
        pass
    else:
        assert not output.startswith("- Recorded fact")

    assert other not in chat.focus
    assert not harness.session_open
