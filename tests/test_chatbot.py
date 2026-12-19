from contextlib import contextmanager
from dataclasses import replace
from datetime import date
import json
from unittest.mock import Mock

import pytest

from graphrag.identity import local_context
from graphrag import chatbot, qa_evidence, retrieval_models as rm
from graphrag.llm.contracts import Exchange, ModelStep, ProviderError, ToolCall, validate_tool_arguments


ADA = rm.EntityIdentity("Employee", "EMP-000001")
GRACE = rm.EntityIdentity("Employee", "EMP-000002")
KATHERINE = rm.EntityIdentity("Employee", "EMP-000003")
PROJECT = rm.EntityIdentity("Project", "PRJ-000001")
SKILLS = "get_employee_skills"
PROJECTS = "get_employee_projects"
CONTEXT = "get_project_context"
STAFFING = "get_project_staffing"
FOUND = rm.EntityResolutionStatus.FOUND
MIXED_QUESTION = "For the same employee, show skills and explain PRJ-000001."


def retrieve(identifier, *, name=SKILLS, kind="id", call_id="read"):
    return ToolCall(call_id, name, {"reference_kind": kind, "reference": identifier})


def terminal(*, result=None, excerpts=False, citation=None):
    if result:
        citation = result.payload["records"][0]["evidence_ref"]
    return ToolCall("terminal", "submit_answer", {
        "status": "answered" if citation else "insufficient_evidence",
        "statements": [{"text": "Recorded fact", "evidence_refs": [citation]}] if citation and not excerpts else [],
        "excerpt_refs": [citation] if excerpts else [],
    })


def assert_complete_evidence(output):
    assert not output.startswith("Partial answer")
    assert any(line.startswith("- ") and "[E." in line for line in output.splitlines())
    assert "Recorded fact" not in output


def candidate(identity):
    if identity.label == "Project":
        summary = rm.ProjectSummary(identity.business_id, "Platform", "active")
    else:
        summary = rm.EmployeeSummary(identity.business_id, "Ada", "Ng", "Engineer")
    return rm.EntityCandidate(identity, summary, rm.EntityMatchBasis.EXACT_ID)


def complete_staffing(project, *employees):
    department = rm.EntityIdentity("Department", "DEP-000001")
    manager = employees[0]
    return rm.ProjectStaffingResult(
        rm.LookupStatus.FOUND, candidate(project).summary,
        owner=rm.ProjectOwnership(
            rm.DepartmentSummary(department.business_id, "Operations"), rm.EdgeEvidence(department, "OWNS", project),
        ),
        manager=rm.ProjectManagement(candidate(manager).summary, rm.EdgeEvidence(manager, "MANAGES", project)),
        assignments=tuple(rm.ProjectAssignment(
            candidate(employee).summary, "Engineer", 50, None, None, rm.EdgeEvidence(employee, "WORKS_ON", project),
        ) for employee in employees),
    )


def staff_project(harness, *identities):
    harness.operations[STAFFING].side_effect = None
    harness.operations[STAFFING].return_value = rm.ProjectStaffingResult(
        rm.LookupStatus.FOUND, candidate(PROJECT).summary,
        assignments=tuple(rm.ProjectAssignment(
            candidate(identity).summary, "Engineer", 50, None, None,
            rm.EdgeEvidence(identity, "WORKS_ON", PROJECT),
        ) for identity in identities),
    )


class ScriptedExchange(Exchange):
    def __init__(self, script, harness):
        super().__init__()
        self.script = list(script)
        self.harness = harness
        self.steps = []

    def _request(self, tools, result, timeout):
        assert not self.harness.session_open
        self.steps.append((tools, result, timeout))
        assert self.script, "Unexpected additional request"
        action = self.script.pop(0)
        if isinstance(action, Exception):
            raise action
        response = action(tools, result, timeout) if callable(action) else action
        validate_tool_arguments(response.name, response.arguments, tools)
        return ModelStep(response)


class Harness:
    def __init__(self, monkeypatch):
        self.session_open = False
        self.now = 0.0
        self.contexts = []
        self.exchanges = []
        self.scripts = []
        self.notes = []
        self.resolve = Mock(side_effect=self.resolve_literal)
        self.suggest = Mock()
        self.operations = {}
        monkeypatch.setattr(chatbot.graph, "resolve_entity", self.resolve)
        monkeypatch.setattr(chatbot.graph, "suggest_entities", self.suggest)
        for name, result in (
            (SKILLS, rm.EmployeeSkillsResult), (PROJECTS, rm.EmployeeProjectsResult),
            (CONTEXT, rm.ProjectContextResult), (STAFFING, rm.ProjectStaffingResult),
        ):
            label, _, description = chatbot.tools._RETRIEVAL[name]
            operation = Mock(side_effect=lambda _, identifier, label=label, result=result: result(
                rm.LookupStatus.FOUND, candidate(rm.EntityIdentity(label, identifier)).summary,
            ))
            self.operations[name] = operation
            monkeypatch.setitem(chatbot.tools._RETRIEVAL, name, (label, operation, description))

    def resolve_literal(self, session, label, reference, *, match_by):
        assert self.session_open
        identity = rm.EntityIdentity(label, reference) if match_by == "id" else ADA
        return rm.EntityResolutionResult(FOUND, (candidate(identity),))

    @contextmanager
    def session(self):
        assert not self.session_open
        self.session_open = True
        try:
            yield self
        finally:
            self.session_open = False

    def open_exchange(self, instructions, context):
        assert not self.session_open and self.scripts
        self.contexts.append(context)
        exchange = ScriptedExchange(self.scripts.pop(0), self)
        self.exchanges.append(exchange)
        return exchange

    def chat(self, *scripts, max_requests=20, context_factory=local_context):
        self.scripts.extend(scripts)
        return chatbot.Chat(
            self, self.session, context_factory=context_factory, clock=lambda: self.now, max_requests=max_requests,
        )

    def reply(self, answer, *, elapsed=0):
        def read(prompt):
            assert not self.session_open
            self.notes.append(prompt)
            self.now += elapsed
            return answer
        return read


@pytest.fixture
def harness(monkeypatch):
    return Harness(monkeypatch)


def unexpected_reply(_):
    pytest.fail("Unexpected clarification")


@pytest.fixture
def observed_questions(monkeypatch):
    questions = []
    exchange = chatbot.Chat._exchange

    def observe(chat, question, revision, reply):
        questions.append(question)
        return exchange(chat, question, revision, reply)

    monkeypatch.setattr(chatbot.Chat, "_exchange", observe)
    return questions


def test_terminal_only_delivers_first_rows_and_follow_up_reads_fresh(harness):
    def finish(declarations, result, timeout):
        assert [item.name for item in declarations] == ["submit_answer"]
        assert (result.call_id, result.name, timeout) == ("read", SKILLS, 15)
        return terminal(result=result)

    chat = harness.chat([retrieve(ADA.business_id), finish], max_requests=2)
    assert_complete_evidence(chat.ask("Skills of EMP-000001?", unexpected_reply))
    assert chat.focus == (ADA,)
    with pytest.raises(chatbot.ChatError, match="insufficient request budget"):
        chat.ask("More about their skills?", unexpected_reply)

    chat = harness.chat([retrieve(ADA.business_id), finish], max_requests=2)
    chat.focus = (ADA,)
    assert_complete_evidence(chat.ask("For the same employee, what skills are recorded?", unexpected_reply))
    assert harness.resolve.call_count == harness.operations[SKILLS].call_count == 2
    assert harness.exchanges[0].steps[1][1].payload != harness.exchanges[1].steps[1][1].payload


@pytest.mark.parametrize("question", [
    "List skills for EMP-000001",
    "LIST EMP-000001's skills",
    "EMP-000001's skills",
    "For the same employee, list skills.",
    "For the same employee, what skills are recorded?",
    "Skills for EMP-000001 and list skills for EMP-000001",
    "Show skills for EMP-000001",
    "What skills does EMP-000001 have?",
])
@pytest.mark.parametrize("truncated", [False, True])
def test_skill_collection_renders_all_delivered_rows(harness, question, truncated):
    skills = tuple(
        rm.EmployeeSkill(
            skill_id, name, "Technical", "expert", 3.0,
            rm.EdgeEvidence(ADA, "HAS_SKILL", rm.EntityIdentity("Skill", skill_id)),
        )
        for skill_id, name in (("S-1", "Python"), ("S-2", "SQL"))
    )
    operation = harness.operations[SKILLS]
    operation.side_effect = None
    operation.return_value = rm.EmployeeSkillsResult(
        rm.LookupStatus.FOUND, candidate(ADA).summary, skills, truncated=truncated,
    )
    refs = {}

    def finish(declarations, result, _):
        mode = "excerpts" if truncated else "normal"
        assert f"Current mode is {mode}." in declarations[-1].description
        refs.update(
            (row["fact"]["name"], row["evidence_ref"])
            for row in result.payload["records"] if row["collection"] == "skills"
        )
        assert set(refs) == {"Python", "SQL"}
        return terminal(citation=refs["Python"], excerpts=truncated)

    chat = harness.chat([retrieve(ADA.business_id), finish], max_requests=2)
    chat.focus = (ADA,)
    output = chat.ask(question, unexpected_reply)
    assert [tool.name for tool in harness.exchanges[0].steps[0][0]] == [SKILLS, "submit_answer"]
    assert output.startswith("Partial answer\n") == truncated
    for name, ref in refs.items():
        assert output.count(f"- [{ref}] skills: name: {name};") == 1
    assert "Recorded fact" not in output
    operation.assert_called_once_with(harness, ADA.business_id)


@pytest.mark.parametrize(("variation", "question", "partial"), [
    ("profile_clip", "Show skills for EMP-000001", False),
    ("profile_clip", "Explain EMP-000001", True),
    ("skill_clip", "Show skills for EMP-000001", True),
    ("skill_rejected", "Show skills for EMP-000001", True),
    ("skill_truncated", "Show skills for EMP-000001", True),
])
def test_skill_read_completeness_uses_requested_collections(harness, variation, question, partial):
    summary = candidate(ADA).summary
    overlong = "X" * (qa_evidence.MAX_TEXT_BYTES + 1)
    if variation == "profile_clip":
        summary = replace(summary, job_title=overlong)
    skill = rm.EmployeeSkill(
        "S-1", "SQL", overlong if variation == "skill_clip" else "Technical", "expert", 3.0,
        rm.EdgeEvidence(ADA, "HAS_SKILL", rm.EntityIdentity("Skill", "S-1")),
    )
    operation = harness.operations[SKILLS]
    operation.side_effect = None
    operation.return_value = rm.EmployeeSkillsResult(
        rm.LookupStatus.FOUND, summary, (skill,), truncated=variation == "skill_truncated",
        rejected_collections=frozenset({"skills"}) if variation == "skill_rejected" else frozenset(),
    )

    def finish(declarations, result, _):
        mode = "excerpts" if partial else "normal"
        assert f"Current mode is {mode}." in declarations[-1].description
        anchor, row = result.payload["records"]
        assert anchor["collection"] == "anchor" and row["collection"] == "skills"
        assert anchor["text_clipped"] == (variation == "profile_clip")
        assert row["text_clipped"] == (variation == "skill_clip")
        return terminal(citation=row["evidence_ref"], excerpts=partial)

    chat = harness.chat([retrieve(ADA.business_id), finish])
    output = chat.ask(question, unexpected_reply)
    assert output.startswith("Partial answer\n") == partial
    assert (overlong[:qa_evidence.MAX_TEXT_BYTES] in output) == (variation == "skill_clip")
    operation.assert_called_once_with(harness, ADA.business_id)


@pytest.mark.parametrize("omission", [None, "rejected", "truncated"])
def test_project_coverage_comparison_renders_only_confirmed_empty_shortlists(harness, monkeypatch, omission):
    tool = "get_recorded_skill_coverage"
    other_project = rm.EntityIdentity("Project", "PRJ-000002")
    results = {}
    anchor_refs = {}
    for project in (PROJECT, other_project):
        requirement = rm.SkillRequirement(
            "S-1", "SQL", "advanced",
            rm.EdgeEvidence(project, "REQUIRES_SKILL", rm.EntityIdentity("Skill", "S-1")),
        )
        results[project.business_id] = rm.RecordedSkillCoverageResult(
            rm.LookupStatus.FOUND, candidate(project).summary, rm.CoverageAssessment.ASSESSED, (requirement,),
            issues=(rm.DataIssue(rm.IssueCode.MALFORMED_PROPERTIES, 1),),
            truncated=project == PROJECT and omission == "truncated",
            rejected_collections=(
                frozenset({"candidates"}) if project == PROJECT and omission == "rejected" else frozenset()
            ),
        )
    operation = Mock(side_effect=lambda _, identifier: results[identifier])
    label, _, description = chatbot.tools._RETRIEVAL[tool]
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, tool, (label, operation, description))

    def remember_anchor(result):
        anchor = next(row for row in result.payload["records"] if row["collection"] == "anchor")
        anchor_refs[anchor["fact"]["identity"]["business_id"]] = anchor["evidence_ref"]

    def read_second(_, result, __):
        remember_anchor(result)
        return retrieve(other_project.business_id, name=tool, call_id="second")

    def finish(declarations, result, _):
        remember_anchor(result)
        mode = "normal" if omission is None else "excerpts"
        assert f"Current mode is {mode}." in declarations[-1].description
        requirement = next(row for row in result.payload["records"] if row["collection"] == "requirements")
        return terminal(citation=requirement["evidence_ref"], excerpts=omission is not None)

    chat = harness.chat([retrieve(PROJECT.business_id, name=tool), read_second, finish])
    output = chat.ask("Recorded skill coverage for PRJ-000001 and PRJ-000002", unexpected_reply)
    assert output.startswith("Partial answer\n") == (omission is not None)
    assert output.count("requirements: skill name: SQL") == 2
    shortlist_lines = [line for line in output.splitlines() if "No active employees qualified" in line]
    assert len(shortlist_lines) == (2 if omission is None else 1)
    assert any(f"[{anchor_refs[other_project.business_id]}]" in line for line in shortlist_lines)
    assert any(f"[{anchor_refs[PROJECT.business_id]}]" in line for line in shortlist_lines) == (omission is None)

@pytest.mark.parametrize("typed", [False, True])
def test_name_confirmation_resumes_same_call(harness, typed):
    def finish(_, result, __):
        assert result.call_id == "read" and result.name == SKILLS
        assert result.payload.get("target_corrected", False) is not typed
        return terminal(result=result)

    chat = harness.chat([retrieve("Ada Ng", kind="full_name"), finish])
    question = 'Skills of employee "Ada Ng"?' if typed else "What skills does Ada Ng have?"
    assert chat.ask(question, unexpected_reply if typed else harness.reply("1", elapsed=299))
    assert len(harness.exchanges) == 1
    assert [entry.kwargs["match_by"] for entry in harness.resolve.call_args_list] == (
        ["full_name"] if typed else ["full_name", "id"]
    )
    assert harness.operations[SKILLS].call_args.args[1] == ADA.business_id


@pytest.mark.parametrize("elapsed", [300, 301])
def test_expired_choice_ends_question_without_reading(harness, elapsed):
    chat = harness.chat([retrieve("Ada Ng", kind="full_name")])
    with pytest.raises(chatbot.ChatError, match="expired"):
        chat.ask("Skills for Ada Ng?", harness.reply("1", elapsed=elapsed))
    harness.operations[SKILLS].assert_not_called()
    assert chat.remaining_requests == 19


def test_singleton_suggestion_and_recheck(harness):
    harness.resolve.side_effect = [rm.EntityResolutionResult(rm.EntityResolutionStatus.NOT_FOUND),
                                   rm.EntityResolutionResult(FOUND, (candidate(ADA),))]
    harness.suggest.return_value = rm.EntitySuggestionsResult(
        rm.EntitySuggestionsStatus.SUGGESTIONS, (candidate(ADA),),
    )
    chat = harness.chat([retrieve("Ada", kind="full_name"), lambda _, result, __: terminal(result=result)])
    assert chat.ask("What skills does Ada have?", harness.reply("1"))
    assert len(harness.notes) == 1
    harness.suggest.assert_called_once_with(harness, "Employee", "Ada")
    assert harness.resolve.call_args.kwargs == {"match_by": "id"}


@pytest.mark.parametrize("kind,identifier", [("id", GRACE.business_id), ("full_name", "Fabricated Name"),
                                             ("entity_ref", "N.stale.0001")])
def test_unauthorized_literals_open_no_reads(harness, kind, identifier):
    chat = harness.chat([retrieve(identifier, kind=kind)])
    with pytest.raises(chatbot.ChatError, match="not authorized"):
        chat.ask("Skills of EMP-000001?", unexpected_reply)
    harness.resolve.assert_not_called()
    harness.operations[SKILLS].assert_not_called()


def test_wrong_type_delivered_reference_is_rejected_without_prompt_or_read(harness):
    def wrong_type(_, result, __):
        reference = result.payload["records"][0]["fact"]["identity"]["entity_ref"]
        return retrieve(reference, kind="entity_ref", call_id="wrong")

    chat = harness.chat([retrieve(PROJECT.business_id, name=CONTEXT), wrong_type])
    with pytest.raises(chatbot.ChatError, match="invalid tool exchange"):
        chat.ask("Context of PRJ-000001?", unexpected_reply)
    harness.resolve.assert_called_once()
    harness.operations[SKILLS].assert_not_called()


def test_explicit_target_wins_and_successful_resolution_is_cached(harness):
    chat = harness.chat([
        retrieve(ADA.business_id), retrieve(ADA.business_id, name=PROJECTS, call_id="second"),
        lambda _, result, __: terminal(result=result),
    ])
    chat.focus = (GRACE,)
    assert chat.ask("Projects and skills of EMP-000001?", unexpected_reply)
    assert chat.focus == (ADA,)
    harness.resolve.assert_called_once_with(harness, "Employee", ADA.business_id, match_by="id")


def test_explicit_id_keeps_independent_authorization_when_a_name_is_cached(harness):
    question = chatbot._Question(60, local_context())
    named = chatbot._Target("Employee", "full_name", "Ada Ng")
    exact = chatbot._Target("Employee", "id", ADA.business_id)
    question.cache[named] = rm.EntityResolutionResult(FOUND, (candidate(ADA),))
    intent = chatbot.tools.retrieval_target(retrieve(ADA.business_id))
    authorization = harness.chat()._authorize(question, intent, (named, exact), 'employee "Ada Ng" and EMP-000001')
    assert authorization.root == exact


def test_typed_focus_back_reference_survives_another_labels_explicit_target(harness):
    chat = harness.chat([
        retrieve(PROJECT.business_id, name=CONTEXT), retrieve(ADA.business_id, call_id="employee"),
        lambda _, result, __: terminal(result=result),
    ])
    chat.focus = (ADA,)
    assert chat.ask("For the same employee, show skills and explain PRJ-000001.", unexpected_reply)
    harness.operations[CONTEXT].assert_called_once_with(harness, PROJECT.business_id)
    harness.operations[SKILLS].assert_called_once_with(harness, ADA.business_id)


@pytest.mark.parametrize("text", ["What skills do they have?", 'Explain "For the same employee, show skills".'])
def test_unestablished_scope_does_not_authorize_focus_or_open_an_exchange(harness, text):
    chat = harness.chat([retrieve(ADA.business_id), lambda _, result, __: terminal(result=result)])
    chat.focus = (ADA,)

    def restate(prompt):
        assert "Restate the full request" in prompt
        assert not harness.session_open
        harness.resolve.assert_not_called()
        harness.operations[SKILLS].assert_not_called()
        return text

    with pytest.raises(chatbot.ChatError, match="clarify the intended target"):
        chat.ask(text, restate)
    assert harness.exchanges == [] and chat.focus == (ADA,)


@pytest.mark.parametrize("text", [
    "Compare Ada Ng and Grace Hopper vs Katherine Johnson?",
    "Compare Ada Ng and",
    "Show skills for EMP-000001 and Grace Hopper about staffing",
    "Show skills for EMP-000001, and",
    "Explain PRJ-000001 and that other project",
    'Explain "For the same employee, show skills".',
])
def test_scope_does_not_accept_a_recognized_prefix(harness, text):
    chat = harness.chat()
    with pytest.raises(chatbot.ChatError, match="clarify the intended target"):
        chat.ask(text, harness.reply("Grace Hopper"))
    assert len(harness.notes) == 1
    assert chat.remaining_requests == 20 and not harness.exchanges
    harness.resolve.assert_not_called()


@pytest.mark.parametrize("elapsed", [0, 300])
def test_scope_restatement_checks_input_size_and_expiry(harness, elapsed):
    chat = harness.chat()
    error = "clarification expired" if elapsed else "clarify the intended target"
    with pytest.raises(chatbot.ChatError, match=error):
        chat.ask("Explain PRJ-000001 and that other project", harness.reply("a" * 2049, elapsed=elapsed))
    assert not harness.exchanges and chat.remaining_requests == 20
    harness.resolve.assert_not_called()


def test_scope_restatement_runs_as_the_same_question_without_spending_provider_budget(harness, observed_questions):
    def finish(declarations, result, timeout):
        assert timeout == 15
        assert "Current mode is normal" in declarations[0].description
        return terminal(result=result)

    context = local_context()
    factory = Mock(return_value=context)
    chat = harness.chat([retrieve(ADA.business_id), finish], max_requests=2, context_factory=factory)
    assert chat.ask("What skills do they have?", harness.reply("Skills of EMP-000001?", elapsed=299))
    factory.assert_called_once_with()
    assert observed_questions[0].context is context
    assert str(context.request_id) not in repr((harness.contexts, harness.exchanges[0].steps))
    assert len(harness.exchanges) == 1 and chat.remaining_requests == 0
    assert "Skills of EMP-000001?" in harness.contexts[0]
    harness.resolve.assert_called_once()


@pytest.mark.parametrize(("text", "expected"), [
    ('Compare employee "Research and Development" and Grace Hopper', 2),
    ("Compare Ada Ng, Grace Hopper, and Katherine Johnson", 3),
    ("How do Ada Ng and Grace Hopper compare?", 2),
    ("Show skills for Ada Ng and Grace Hopper and explain PRJ-000001", 3),
    ('Skills of employee "Ada Ng" (employee "ADA NG", EMP-000001)?', 1),
    ("Who works on PRJ-000001, and what skills are recorded?", 1),
])
def test_scope_recognizes_entire_operand_groups_and_clauses(text, expected):
    scope = chatbot._requested_scope(text)
    assert scope is not None and len(scope.work) == expected


@pytest.mark.parametrize(("text", "expected"), [
    ("Show skills and projects for EMP-000001", {(SKILLS, False), (PROJECTS, False)}),
    ("List EMP-000001's projects and skills", {(SKILLS, False), (PROJECTS, False)}),
    ("What projects and skills does Ada Ng have?", {(SKILLS, False), (PROJECTS, False)}),
    ("Show staffing and skills for PRJ-000001", {(STAFFING, True)}),
    ("Who works on PRJ-000001, and what skills are recorded?", {(STAFFING, True)}),
    ("Who reports to EMP-000001, and what skills do they have?", {("get_direct_reports", True)}),
    ("Show the management chain for EMP-000001", {("get_management_chain", False)}),
    ("List EMP-000001's management chain and direct reports", {
        ("get_management_chain", False), ("get_direct_reports", False),
    }),
    ("What management chain does Ada Ng have?", {("get_management_chain", False)}),
    ("Show management chain for PRJ-000001", None),
    ("Show context and technologies for PRJ-000001", {(CONTEXT, False)}),
    ("Show skill requirements for PRJ-000001", {(CONTEXT, False)}),
    ("Show recorded skill coverage for PRJ-000001", {("get_recorded_skill_coverage", False)}),
    ("Show projects for DEP-000001", {("get_department_organization", False)}),
    ("Projects for Ada Ng", None),
    ("Projects for Operations (DEP-000001)", None),
    ("Explain Operations (DEP-000001)", None),
    ("Show skills for PRJ-000001", None),
    ("Show reports for PRJ-000001", None),
    ("Show skills for EMP-000001 and dependencies", None),
    ("Show skills for EMP-000001 and skill requirements", None),
    ("Show skills for EMP-000001 (EMP-000002)", None),
    ("Show skills for EMP-000001 (PRJ-000001)", None),
])
def test_scope_keeps_semantic_obligations(text, expected):
    scope = chatbot._requested_scope(text)
    if expected is None:
        assert scope is None
    else:
        assert {(work.tool, work.group_skills) for work in scope.work} == expected


@pytest.mark.parametrize("later", [
    "projects and technologies for EMP-000002",
    "list projects and technologies of EMP-000002",
    "what projects and technologies does EMP-000002 have",
    "what projects and technologies are recorded for EMP-000002",
    "EMP-000002's projects and technologies",
])
def test_scope_preserves_coordinated_topics_in_any_clause(later):
    first = "Show skills for EMP-000001"
    expected = {(ADA.business_id, SKILLS), (GRACE.business_id, PROJECTS),
                (GRACE.business_id, "get_employee_technologies")}
    for text in (f"{first} and {later}", f"{later}, and {first}"):
        scope = chatbot._requested_scope(text)
        assert scope is not None
        assert {(item.operand.literal, item.tool) for item in scope.work} == expected
        assert scope.list_requested == later.startswith("list ")


@pytest.mark.parametrize("text,project_target", [
    ("EMP-000001's skills, and projects and technologies for EMP-000002", GRACE),
    ("EMP-000001's skills and projects, and technologies for EMP-000002", ADA),
])
def test_coordinated_possessive_scope_respects_comma(text, project_target):
    scope = chatbot._requested_scope(text)
    assert scope is not None
    assert {(item.operand.literal, item.tool) for item in scope.work} == {
        (ADA.business_id, SKILLS), (project_target.business_id, PROJECTS),
        (GRACE.business_id, "get_employee_technologies"),
    }


def test_coordinated_operand_list_ends_before_possessive_clause():
    scope = chatbot._requested_scope("Skills for Ada Ng and Grace Hopper, and EMP-000002's projects")
    assert scope is not None
    assert [item.operand for item in scope.work if item.tool == SKILLS] == ["Ada Ng", "Grace Hopper"]
    project, = [item for item in scope.work if item.tool == PROJECTS]
    assert project.operand.literal == GRACE.business_id


def test_coordinated_scope_does_not_split_at_an_oxford_comma():
    first = "Show skills for EMP-000001, EMP-000002, and EMP-000003"
    last = "EMP-000002's projects"
    assert chatbot._requested_scope(f"{first} and {last}") is None
    scope = chatbot._requested_scope(f"{first}, and {last}")
    assert scope is not None
    assert scope.work == chatbot._requested_scope(first).work + chatbot._requested_scope(last).work


@pytest.mark.parametrize("text", [
    "Skills for EMP-000001 and who reports to EMP-000002 and what skills do they have?",
    "Who reports to EMP-000002 and what skills do they have and skills for EMP-000001?",
])
def test_coordinated_scope_binds_follow_up_to_its_group(text):
    scope = chatbot._requested_scope(text)
    assert scope is not None
    assert {(item.operand.literal, item.tool, item.group_skills) for item in scope.work} == {
        (ADA.business_id, SKILLS, False), (GRACE.business_id, "get_direct_reports", True),
    }


def test_coordinated_clauses_preserve_lists_quoted_names_and_annotations():
    scope = chatbot._requested_scope(
        'Show skills for EMP-000001 and EMP-000002, list staffing and skills for project "Research and Development" '
        '(PRJ-000001) and organization and projects for DEP-000001'
    )
    assert scope is not None and scope.list_requested
    assert [(item.operand.literal, item.tool, item.group_skills) for item in scope.work] == [
        (ADA.business_id, SKILLS, False), (GRACE.business_id, SKILLS, False),
        ("Research and Development", STAFFING, True),
        ("DEP-000001", "get_department_organization", False),
        ("DEP-000001", "get_department_organization", False),
    ]
    assert scope.assertions[0][1].literal == PROJECT.business_id
    assert {item.collections for item in scope.work[-2:]} == {None, frozenset({"projects"})}


@pytest.mark.parametrize("relation, name, parent, anchor", [
    ("reports to", "Ada Ng", "get_direct_reports", ADA),
    ("works on", "Platform", STAFFING, PROJECT),
])
@pytest.mark.parametrize("suffix", ["what skills do they have", "what skills are recorded"])
def test_bare_group_name_requires_confirmation_before_membership_read(
    harness, monkeypatch, relation, name, parent, anchor, suffix,
):
    if anchor == PROJECT:
        staff_project(harness, GRACE)
        operation = harness.operations[STAFFING]
    else:
        label, _, description = chatbot.tools._RETRIEVAL[parent]
        operation = Mock(return_value=rm.DirectReportsResult(
            rm.LookupStatus.FOUND, candidate(ADA).summary,
            (rm.DirectReport(candidate(GRACE).summary, rm.EdgeEvidence(GRACE, "REPORTS_TO", ADA)),),
        ))
        monkeypatch.setitem(chatbot.tools._RETRIEVAL, parent, (label, operation, description))
    harness.resolve.side_effect = [
        rm.EntityResolutionResult(FOUND, (candidate(identity),)) for identity in (anchor, anchor, GRACE)
    ]

    def confirm(prompt):
        assert not harness.session_open
        if operation.called:
            assert anchor == ADA and GRACE.business_id in prompt and ADA.business_id not in prompt
            harness.operations[SKILLS].assert_not_called()
        else:
            assert anchor.business_id in prompt and "Restate" not in prompt
        return "1"

    def follow(_, result, __):
        member = result.payload["records"][1]["fact"]["edge"]["source"]["entity_ref"]
        return retrieve(member, kind="entity_ref", call_id="member")

    chat = harness.chat([
        retrieve(name, kind="full_name", name=parent), follow, lambda _, result, __: terminal(result=result),
    ])
    output = chat.ask(f"Who {relation} {name}, and {suffix}?", confirm)
    assert_complete_evidence(output)
    assert "No skills recorded" in output and GRACE.business_id in output
    assert [call.kwargs["match_by"] for call in harness.resolve.call_args_list] == ["full_name", "id", "id"]
    operation.assert_called_once_with(harness, anchor.business_id)
    harness.operations[SKILLS].assert_called_once_with(harness, GRACE.business_id)


@pytest.mark.parametrize("text", [
    "Who reports to PRJ-000001 and what skills do they have?",
    "Who works on employee \"Ada Ng\" and what skills are recorded?",
    "Who works on Platform (EMP-000001) and what skills are recorded?",
    "Where does Platform (PRJ-000001) work?",
    "Who reports to Ada Ng and Grace Hopper, and what skills do they have?",
    "EMP-000001's skills and projects and technologies for EMP-000002",
    "Show skills for EMP-000001 and projects and technologies for EMP-000002 and unsupported topic here",
    "Show skills for EMP-000001 and projects and technologies for PRJ-000001",
])
def test_invalid_coordinated_scope_is_rejected_as_a_whole(text):
    assert chatbot._requested_scope(text) is None


@pytest.mark.parametrize("text,tool,group", [
    ("Where does Ada Ng (EMP-000001) work?", "get_employee_organization", False),
    ("Who reports to Ada Ng (EMP-000001) and what skills do they have?", "get_direct_reports", True),
    ("Who works on Platform (PRJ-000001), and what skills are recorded?", STAFFING, True),
])
def test_relation_scope_preserves_name_assertions(text, tool, group):
    scope = chatbot._requested_scope(text)
    work, = scope.work
    assert work.tool == tool and work.group_skills == group
    assert scope.assertions[0][0].literal == work.operand
    assert scope.assertions[0][1].label == work.label


def test_coordinated_focus_topics_keep_explicit_project_separate(harness):
    chat = harness.chat([
        retrieve(ADA.business_id), retrieve(ADA.business_id, name=PROJECTS, call_id="projects"),
        retrieve(PROJECT.business_id, name=CONTEXT, call_id="context"), lambda _, data, __: terminal(result=data),
    ])
    chat.focus = (ADA,)
    output = chat.ask("For the same employee, show skills and projects and explain PRJ-000001", unexpected_reply)
    assert_complete_evidence(output)
    assert "No skills recorded" in output and "No assignments recorded" in output and "Platform" in output


def test_coordinated_later_clause_reads_each_topic_for_correct_employee(harness, monkeypatch):
    tool = "get_employee_technologies"
    label, _, description = chatbot.tools._RETRIEVAL[tool]
    operation = Mock(return_value=rm.EmployeeTechnologiesResult(rm.LookupStatus.FOUND, candidate(GRACE).summary))
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, tool, (label, operation, description))
    chat = harness.chat([
        retrieve(ADA.business_id), retrieve(GRACE.business_id, name=PROJECTS, call_id="projects"),
        retrieve(GRACE.business_id, name=tool, call_id="technologies"), lambda _, data, __: terminal(result=data),
    ])
    output = chat.ask("Show skills for EMP-000001 and projects and technologies for EMP-000002", unexpected_reply)
    assert_complete_evidence(output)
    harness.operations[SKILLS].assert_called_once_with(harness, ADA.business_id)
    harness.operations[PROJECTS].assert_called_once_with(harness, GRACE.business_id)
    operation.assert_called_once_with(harness, GRACE.business_id)


@pytest.mark.parametrize(("topic", "tool", "collection"), [
    ("projects", PROJECTS, "assignments"),
    ("technologies", "get_employee_technologies", "technologies"),
    ("direct reports", "get_direct_reports", "reports"),
    ("management chain", "get_management_chain", "hops"),
])
def test_single_collection_preserves_both_citations(harness, monkeypatch, topic, tool, collection):
    employee = candidate(ADA).summary
    if tool == PROJECTS:
        result = rm.EmployeeProjectsResult(rm.LookupStatus.FOUND, employee, tuple(
            rm.EmployeeProjectAssignment(
                candidate(project).summary, "Engineer", 25, None, None, rm.EdgeEvidence(ADA, "WORKS_ON", project),
            ) for project in (PROJECT, rm.EntityIdentity("Project", "PRJ-000002"))
        ))
    elif collection == "technologies":
        result = rm.EmployeeTechnologiesResult(rm.LookupStatus.FOUND, employee, tuple(
            rm.EmployeeTechnology(
                identifier, name, "Languages", 2,
                rm.EdgeEvidence(ADA, "HAS_EXPERIENCE_WITH", rm.EntityIdentity("Technology", identifier)),
            ) for identifier, name in (("T-1", "Python"), ("T-2", "SQL"))
        ))
    elif collection == "reports":
        result = rm.DirectReportsResult(rm.LookupStatus.FOUND, employee, tuple(
            rm.DirectReport(candidate(person).summary, rm.EdgeEvidence(person, "REPORTS_TO", ADA))
            for person in (GRACE, KATHERINE)
        ))
    else:
        result = rm.ManagementChainResult(rm.LookupStatus.FOUND, employee, (
            rm.ManagementHop(candidate(GRACE).summary, rm.EdgeEvidence(ADA, "REPORTS_TO", GRACE)),
            rm.ManagementHop(replace(candidate(KATHERINE).summary, job_title="CEO"),
                             rm.EdgeEvidence(GRACE, "REPORTS_TO", KATHERINE)),
        ), rm.ChainTermination.REACHED_CEO)
    label, _, description = chatbot.tools._RETRIEVAL[tool]
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, tool, (label, Mock(return_value=result), description))
    refs = []

    def finish(_, result, __):
        refs.extend(row["evidence_ref"] for row in result.payload["records"] if row["collection"] == collection)
        assert len(refs) == 2
        return terminal(citation=refs[0])

    chat = harness.chat([retrieve(ADA.business_id, name=tool), finish], max_requests=2)
    output = chat.ask(f"Show {topic} for EMP-000001", unexpected_reply)
    assert_complete_evidence(output)
    assert all(output.count(f"[{ref}]") == 1 for ref in refs)


@pytest.mark.parametrize("partial", [False, True])
def test_chat_accepts_explicit_management_chain_request(harness, monkeypatch, partial):
    name = "get_management_chain"
    manager = replace(candidate(GRACE).summary, job_title="CEO")
    result = rm.ManagementChainResult(
        rm.LookupStatus.FOUND, candidate(ADA).summary,
        (rm.ManagementHop(manager, rm.EdgeEvidence(ADA, "REPORTS_TO", GRACE)),),
        rm.ChainTermination.CYCLE if partial else rm.ChainTermination.REACHED_CEO,
        rejected_collections=frozenset({"hops"}) if partial else frozenset(),
    )
    operation = Mock(return_value=result)
    label, _, description = chatbot.tools._RETRIEVAL[name]
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, name, (label, operation, description))

    def finish(declarations, result, _):
        mode = "excerpts" if partial else "normal"
        assert f"Current mode is {mode}" in declarations[0].description
        refs = {row["collection"]: row["evidence_ref"] for row in result.payload["records"]}
        answer = terminal(citation=refs["hops"], excerpts=partial)
        if not partial:
            answer.arguments["statements"][0]["evidence_refs"].append(refs["anchor"])
        return answer

    chat = harness.chat([retrieve(ADA.business_id, name=name), finish], max_requests=2)
    output = chat.ask("Show the management chain for EMP-000001", unexpected_reply)
    if partial:
        assert output.startswith("Partial answer\n")
        assert "source termination: cycle" in output
    else:
        assert_complete_evidence(output)
    operation.assert_called_once_with(harness, ADA.business_id)


def test_empty_management_chain_preserves_termination(harness, monkeypatch):
    tool = "get_management_chain"
    label, _, description = chatbot.tools._RETRIEVAL[tool]
    result = rm.ManagementChainResult(
        rm.LookupStatus.FOUND, replace(candidate(ADA).summary, job_title="CEO"),
        termination=rm.ChainTermination.REACHED_CEO,
    )
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, tool, (label, Mock(return_value=result), description))
    chat = harness.chat([retrieve(ADA.business_id, name=tool), lambda _, data, __: terminal(result=data)])
    output = chat.ask("Management chain for EMP-000001", unexpected_reply)
    assert_complete_evidence(output)
    assert "No hops recorded" in output and "source termination: reached_ceo" in output


@pytest.mark.parametrize("other_target", [False, True])
def test_unrequested_tool_or_target_is_rejected_before_resolution(harness, other_target):
    proposed = retrieve(GRACE.business_id) if other_target else retrieve(ADA.business_id, name=PROJECTS)
    chat = harness.chat([proposed], max_requests=2)
    chat.focus = (GRACE,)
    text = "Skills for EMP-000001 and projects for EMP-000002?" if other_target else "Skills for EMP-000001?"
    with pytest.raises(chatbot.ChatError, match="not authorized" if other_target else "invalid tool exchange"):
        chat.ask(text, unexpected_reply)
    harness.resolve.assert_not_called()
    harness.operations[PROJECTS].assert_not_called()
    harness.operations[SKILLS].assert_not_called()
    assert chat.focus == (GRACE,)


@pytest.fixture
def extra_evidence(monkeypatch):
    """Exercise downstream citation filtering with otherwise unreachable extra reads."""
    requested = chatbot._requested_operations

    def allow(operation, *employees):
        def expanded(question, available):
            yield from requested(question, available)
            for employee in employees:
                target = chatbot._Target("Employee", "id", employee.business_id)
                yield chatbot._Work(target, operation), operation

        monkeypatch.setattr(chatbot, "_requested_operations", expanded)

    return allow


@pytest.mark.parametrize("with_supported_statement", [False, True])
def test_normal_answer_drops_statements_citing_unrequested_tools(harness, with_supported_statement, extra_evidence):
    extra_evidence(PROJECTS, ADA)
    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[0].description
        unrelated = harness.exchanges[0].steps[1][1].payload["records"][0]["evidence_ref"]
        supported = result.payload["records"][0]["evidence_ref"]
        answer = terminal(citation=supported)
        statements = answer.arguments["statements"]
        if not with_supported_statement:
            statements.clear()
        statements.append({"text": "Unrelated project assertion", "evidence_refs": [supported, unrelated]})
        return answer

    chat = harness.chat([
        retrieve(ADA.business_id, name=PROJECTS), retrieve(ADA.business_id, call_id="skills"), finish,
    ], max_requests=3)
    output = chat.ask("Skills for EMP-000001?", unexpected_reply)
    if with_supported_statement:
        assert_complete_evidence(output)
        assert "Unrelated project assertion" not in output
    else:
        assert output == chatbot._INSUFFICIENT


@pytest.mark.parametrize("case", ["same_subject", "empty_topic", "different_subject", "anchors_only", "unrequested"])
def test_normal_answer_scopes_contextual_anchors_to_requested_subjects(harness, case, extra_evidence):
    if case == "unrequested":
        extra_evidence(SKILLS, ADA)
    employee = GRACE if case == "different_subject" else ADA
    assignments = () if case == "empty_topic" else (rm.EmployeeProjectAssignment(
        candidate(PROJECT).summary, "Engineer", 25, date(2026, 1, 1), date(2026, 12, 31),
        rm.EdgeEvidence(employee, "WORKS_ON", PROJECT),
    ),)
    skill = rm.EmployeeSkill(
        "S-1", "Recorded skill", "Technical", "expert", 3.0,
        rm.EdgeEvidence(ADA, "HAS_SKILL", rm.EntityIdentity("Skill", "S-1")),
    )
    harness.operations[SKILLS].side_effect = None
    harness.operations[SKILLS].return_value = rm.EmployeeSkillsResult(
        rm.LookupStatus.FOUND, candidate(ADA).summary, (skill,),
    )
    harness.operations[PROJECTS].side_effect = None
    harness.operations[PROJECTS].return_value = rm.EmployeeProjectsResult(
        rm.LookupStatus.FOUND, candidate(employee).summary, assignments,
    )
    refs = []

    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[0].description
        skills = harness.exchanges[0].steps[1][1]
        project = next(
            row for row in result.payload["records"]
            if row["collection"] == ("anchor" if case in ("anchors_only", "empty_topic") else "assignments")
        )
        refs.extend((skills.payload["records"][0]["evidence_ref"], project["evidence_ref"]))
        answer = terminal(citation=refs[0])
        answer.arguments["statements"][0]["evidence_refs"].append(refs[1])
        return answer

    chat = harness.chat([
        retrieve(ADA.business_id), retrieve(employee.business_id, name=PROJECTS, call_id="projects"), finish,
    ], max_requests=3)
    text = f"Skills for EMP-000001 and projects for {employee.business_id}?"
    if case == "unrequested":
        text = "Projects for EMP-000001?"
    output = chat.ask(text, unexpected_reply)
    if case in ("same_subject", "empty_topic"):
        assert_complete_evidence(output)
        assert "Recorded skill" in output and "Partial answer" not in output
    else:
        assert output == chatbot._INSUFFICIENT


@pytest.mark.parametrize("selection", ["all", "one", "truncated", "rejected"])
def test_terminal_citation_coverage_checks_each_employee(harness, selection):
    def skills(_, identifier):
        employee = rm.EntityIdentity("Employee", identifier)
        name = "First skill" if employee == ADA else "Second skill"
        skill_id = "S-1" if employee == ADA else "S-2"
        skill = rm.EmployeeSkill(
            skill_id, name, "Technical", "expert", 3.0,
            rm.EdgeEvidence(employee, "HAS_SKILL", rm.EntityIdentity("Skill", skill_id)),
        )
        return rm.EmployeeSkillsResult(
            rm.LookupStatus.FOUND, candidate(employee).summary,
            () if employee == GRACE and selection == "rejected" else (skill,),
            truncated=employee == GRACE and selection == "truncated",
            rejected_collections=frozenset({"skills"}) if employee == GRACE and selection == "rejected" else frozenset(),
        )

    harness.operations[SKILLS].side_effect = skills

    def finish(declarations, result, _):
        partial = selection in ("truncated", "rejected")
        assert f"Current mode is {'excerpts' if partial else 'normal'}" in declarations[-1].description
        first = harness.exchanges[0].steps[1][1]
        ref = next(row["evidence_ref"] for row in first.payload["records"] if row["collection"] == "skills")
        answer = terminal(citation=ref, excerpts=partial)
        if selection == "all":
            second = next(row["evidence_ref"] for row in result.payload["records"] if row["collection"] == "skills")
            answer.arguments["statements"][0]["evidence_refs"].append(second)
        return answer

    chat = harness.chat([retrieve(ADA.business_id), retrieve(GRACE.business_id, call_id="second"), finish])
    output = chat.ask("Skills for EMP-000001 and EMP-000002?", unexpected_reply)
    if selection in ("all", "one"):
        assert_complete_evidence(output)
        assert ADA.business_id in output and "First skill" in output
        assert GRACE.business_id in output and "Second skill" in output
    else:
        assert output.startswith("Partial answer\n")
        assert "First skill" in output
        assert ("Second skill" in output) == (selection == "truncated")


def test_citations_cannot_hide_an_employee_in_the_displayed_answer(harness):
    skills = {ADA: "Python", GRACE: "COBOL", KATHERINE: "Fortran"}

    def read_skills(_, identifier):
        employee = rm.EntityIdentity("Employee", identifier)
        name = skills[employee]
        skill = rm.EmployeeSkill(
            name, name, "Technical", "expert", 3.0,
            rm.EdgeEvidence(employee, "HAS_SKILL", rm.EntityIdentity("Skill", name)),
        )
        return rm.EmployeeSkillsResult(rm.LookupStatus.FOUND, candidate(employee).summary, (skill,))

    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[-1].description
        steps = harness.exchanges[0].steps
        refs = [
            next(row["evidence_ref"] for row in step[1].payload["records"] if row["collection"] == "skills")
            for step in steps[1:3]
        ]
        call = terminal(citation=refs[0])
        call.arguments["statements"][0].update(text="Only EMP-000001 has skills.", evidence_refs=refs)
        return call

    harness.operations[SKILLS].side_effect = read_skills
    script = [retrieve(employee.business_id, call_id=employee.business_id) for employee in skills]
    chat = harness.chat([*script, finish])
    output = chat.ask("Skills for EMP-000001, EMP-000002 and EMP-000003?", unexpected_reply)
    assert_complete_evidence(output)
    assert "Only EMP-000001" not in output
    for employee, skill in skills.items():
        section = next(section for section in output.split("\n\n") if employee.business_id in section)
        assert skill in section


@pytest.mark.parametrize("tool, anchor", [(STAFFING, PROJECT), (CONTEXT, rm.EntityIdentity("Project", "PRJ-000002"))])
def test_delivery_requires_matching_operation_and_subject(tool, anchor):
    target = chatbot._Target("Project", "id", PROJECT.business_id)
    work = chatbot._Work(target, CONTEXT, collections=frozenset({"technologies"}))
    question = chatbot._Question(deadline=60, context=local_context(), required=(work,))
    read = chatbot._CompletedRead(tool, anchor, chatbot._Authorization())
    with pytest.raises(chatbot.ChatError, match="not authorized"):
        chatbot._delivery_collections(question, read)


def test_technology_delivery_excludes_clients_before_budgeting(harness):
    technologies = tuple(rm.ProjectTechnology(
        str(i), "Tech", "Languages",
        rm.EdgeEvidence(PROJECT, "USES_TECHNOLOGY", rm.EntityIdentity("Technology", str(i))),
    ) for i in range(8))
    clients = tuple(rm.ProjectClient(
        str(i), "Client", "Software", "Sweden",
        rm.EdgeEvidence(PROJECT, "DELIVERED_FOR", rm.EntityIdentity("Client", str(i))),
    ) for i in range(8))
    harness.operations[CONTEXT].side_effect = None
    harness.operations[CONTEXT].return_value = rm.ProjectContextResult(
        rm.LookupStatus.FOUND, candidate(PROJECT).summary, clients=clients, technologies=technologies,
    )

    def finish(declarations, result, _):
        rows = result.payload["records"]
        assert [row["collection"] for row in rows] == ["anchor"] + ["technologies"] * 8
        assert "Current mode is normal" in declarations[-1].description
        return terminal(citation=rows[1]["evidence_ref"])

    chat = harness.chat([retrieve(PROJECT.business_id, name=CONTEXT), finish])
    output = chat.ask("Show technologies for PRJ-000001", unexpected_reply)
    assert_complete_evidence(output)
    assert output.count("USES_TECHNOLOGY") == 8


@pytest.mark.parametrize("case", ["prerequisites", "dependents", "empty", "both_empty", "truncated", "rejected", "unknown"])
def test_dependency_answer_covers_both_directions(harness, monkeypatch, case):
    tool = "get_project_dependencies"
    before = rm.EntityIdentity("Project", "PRJ-000002")
    after = rm.EntityIdentity("Project", "PRJ-000003")
    prerequisite = rm.ProjectDependency(candidate(before).summary, rm.EdgeEvidence(PROJECT, "DEPENDS_ON", before))
    dependent = rm.ProjectDependency(candidate(after).summary, rm.EdgeEvidence(after, "DEPENDS_ON", PROJECT))
    data = rm.ProjectDependenciesResult(
        rm.LookupStatus.FOUND, candidate(PROJECT).summary,
        prerequisites=() if case in ("both_empty", "unknown") else (prerequisite,),
        dependents=(dependent,) if case in ("prerequisites", "dependents") else (),
        dependents_truncated=case == "truncated",
        rejected_collections=frozenset({"dependents"}) if case == "rejected" else frozenset(),
        issues=(rm.DataIssue(rm.IssueCode.INVALID_DEPENDENCY_EDGE, 1),) if case == "unknown" else (),
    )
    label, _, description = chatbot.tools._RETRIEVAL[tool]
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, tool, (label, Mock(return_value=data), description))

    def finish(declarations, result, _):
        refs = {row["collection"]: row["evidence_ref"] for row in result.payload["records"]}
        topic = "dependents" if case == "dependents" else "prerequisites"
        return terminal(citation=refs.get(topic, refs["anchor"]), excerpts=case in ("truncated", "rejected", "unknown"))

    chat = harness.chat([retrieve(PROJECT.business_id, name=tool), finish], max_requests=2)
    output = chat.ask("Show dependencies for PRJ-000001", unexpected_reply)
    if case == "unknown":
        assert output == chatbot._INSUFFICIENT
        return
    assert output.startswith("Partial answer") == (case in ("truncated", "rejected"))
    assert ("No prerequisites recorded" in output) == (case == "both_empty")
    assert ("No dependents recorded" in output) == (case in ("empty", "both_empty"))
    assert (before.business_id in output) == (case != "both_empty")
    assert (after.business_id in output) == (case in ("prerequisites", "dependents"))


@pytest.mark.parametrize("question", ["Explain EMP-000001", "Summarize EMP-000001"])
def test_open_answer_renders_cited_facts_instead_of_model_claims(harness, question):
    def finish(_, result, __):
        answer = terminal(result=result)
        statement = answer.arguments["statements"][0]
        statement["text"] = "Ada is the CEO."
        answer.arguments["statements"].append({**statement, "text": "Ada manages all departments."})
        return answer

    chat = harness.chat([retrieve(ADA.business_id), finish])
    output = chat.ask(question, unexpected_reply)
    ref = harness.exchanges[0].steps[1][1].payload["records"][0]["evidence_ref"]
    assert "CEO" not in output and "manages" not in output
    assert "Engineer" in output and output.count(f"[{ref}] anchor:") == 1
    assert output.count(f"No skills recorded for Employee {ADA.business_id}. [{ref}]") == 1
    assert chat.focus == (ADA,)


@pytest.mark.parametrize("tool,result,collections", [
    (PROJECTS, rm.EmployeeProjectsResult(rm.LookupStatus.FOUND, candidate(ADA).summary), ("assignments",)),
    ("get_employee_technologies", rm.EmployeeTechnologiesResult(
        rm.LookupStatus.FOUND, candidate(ADA).summary,
    ), ("technologies",)),
    ("get_direct_reports", rm.DirectReportsResult(rm.LookupStatus.FOUND, candidate(ADA).summary), ("reports",)),
    ("get_management_chain", rm.ManagementChainResult(
        rm.LookupStatus.FOUND, replace(candidate(ADA).summary, job_title="CEO"),
        termination=rm.ChainTermination.REACHED_CEO,
    ), ("hops",)),
    (STAFFING, rm.ProjectStaffingResult(rm.LookupStatus.FOUND, candidate(PROJECT).summary), ("assignments",)),
    ("get_project_dependencies", rm.ProjectDependenciesResult(
        rm.LookupStatus.FOUND, candidate(PROJECT).summary,
    ), ("prerequisites", "dependents")),
    (CONTEXT, rm.ProjectContextResult(
        rm.LookupStatus.FOUND, candidate(PROJECT).summary,
        issues=(rm.DataIssue(rm.IssueCode.MISSING_REQUIREMENTS, 1),),
    ), ("clients", "technologies", "requirements")),
    ("get_department_organization", rm.DepartmentOrganizationResult(
        rm.LookupStatus.FOUND, rm.DepartmentSummary("DEP-000001", "Operations"),
    ), ("members", "offices", "projects")),
    ("get_recorded_skill_coverage", rm.RecordedSkillCoverageResult(
        rm.LookupStatus.FOUND, candidate(PROJECT).summary, rm.CoverageAssessment.ASSESSED,
        (rm.SkillRequirement("S-1", "SQL", "advanced",
                             rm.EdgeEvidence(PROJECT, "REQUIRES_SKILL", rm.EntityIdentity("Skill", "S-1"))),),
    ), ("candidates",)),
])
def test_summary_preserves_each_confirmed_absence_on_selected_anchor(harness, monkeypatch, tool, result, collections):
    label, _, description = chatbot.tools._RETRIEVAL[tool]
    identifier = {"Employee": ADA.business_id, "Project": PROJECT.business_id, "Department": "DEP-000001"}[label]
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, tool, (label, Mock(return_value=result), description))
    chat = harness.chat([retrieve(identifier, name=tool), lambda _, data, __: terminal(result=data)])
    output = chat.ask(f"Summarize {identifier}", unexpected_reply)
    ref = harness.exchanges[0].steps[1][1].payload["records"][0]["evidence_ref"]
    assert_complete_evidence(output)
    assert output.count(f"[{ref}] anchor:") == 1
    assert "missing_requirements" not in output
    for collection in collections:
        message = (f"No active employees qualified for {label} {identifier} based on recorded skills."
                   if collection == "candidates" else f"No {collection} recorded for {label} {identifier}.")
        assert output.count(f"{message} [{ref}]") == 1


def test_summary_identifies_rejected_collection_without_claiming_absence(harness):
    harness.operations[CONTEXT].side_effect = None
    harness.operations[CONTEXT].return_value = rm.ProjectContextResult(
        rm.LookupStatus.FOUND, candidate(PROJECT).summary,
        issues=(rm.DataIssue(rm.IssueCode.MALFORMED_PROPERTIES, 1),),
        rejected_collections=frozenset({"technologies"}),
    )
    chat = harness.chat([
        retrieve(PROJECT.business_id, name=CONTEXT), lambda _, data, __: terminal(result=data, excerpts=True),
    ])
    output = chat.ask("Summarize PRJ-000001", unexpected_reply)
    assert output.startswith("Partial answer")
    assert "source rejected records: technologies" in output
    assert "No technologies recorded" not in output
    assert "No requirements recorded" in output


@pytest.mark.parametrize("partial", [False, True])
def test_summary_keeps_absences_local_to_selected_read(harness, partial):
    harness.operations[SKILLS].side_effect = None
    harness.operations[SKILLS].return_value = rm.EmployeeSkillsResult(
        rm.LookupStatus.FOUND, candidate(ADA).summary, truncated=partial,
    )
    chat = harness.chat([
        retrieve(ADA.business_id), retrieve(ADA.business_id, name=PROJECTS, call_id="projects"),
        lambda _, data, __: terminal(result=data, excerpts=partial),
    ])
    output = chat.ask("Summarize EMP-000001", unexpected_reply)
    assert output.startswith("Partial answer") == partial
    assert "No assignments recorded" in output and "No skills recorded" not in output
    assert harness.exchanges[0].steps[1][1].payload["records"][0]["evidence_ref"] not in output


def test_summary_uses_only_selected_skill_and_preserves_its_evidence_ref(harness):
    skills = tuple(rm.EmployeeSkill(
        name, name, "Technical", "expert", 3.0,
        rm.EdgeEvidence(ADA, "HAS_SKILL", rm.EntityIdentity("Skill", name)),
    ) for name in ("SQL", "Python"))
    harness.operations[SKILLS].side_effect = None
    harness.operations[SKILLS].return_value = rm.EmployeeSkillsResult(rm.LookupStatus.FOUND, candidate(ADA).summary, skills)

    def finish(_, result, __):
        selected = result.payload["records"][-1]
        answer = terminal(citation=selected["evidence_ref"])
        answer.arguments["statements"][0]["text"] = "Ada has no experience with Python."
        return answer

    chat = harness.chat([retrieve(ADA.business_id), finish])
    output = chat.ask("Summarize EMP-000001", unexpected_reply)
    selected = harness.exchanges[0].steps[1][1].payload["records"][-1]
    assert f'[{selected["evidence_ref"]}]' in output
    assert "Python" in output and "expert" in output
    assert "SQL" not in output and "no experience" not in output


def test_summary_distinguishes_confirmed_and_incomplete_lists_on_same_anchor(harness):
    harness.operations[CONTEXT].side_effect = None
    harness.operations[CONTEXT].return_value = rm.ProjectContextResult(
        rm.LookupStatus.FOUND, candidate(PROJECT).summary, technologies_truncated=True,
        rejected_collections=frozenset({"clients"}),
    )
    chat = harness.chat([
        retrieve(PROJECT.business_id, name=CONTEXT), lambda _, data, __: terminal(result=data, excerpts=True),
    ])
    output = chat.ask("Summarize PRJ-000001", unexpected_reply)
    assert output.startswith("Partial answer\n")
    assert "No requirements recorded" in output
    assert "No clients recorded" not in output and "No technologies recorded" not in output


def test_summary_preserves_uncertainty_about_unconfirmed_empty_lists(harness):
    harness.operations[CONTEXT].side_effect = None
    harness.operations[CONTEXT].return_value = rm.ProjectContextResult(
        rm.LookupStatus.FOUND, candidate(PROJECT).summary,
        issues=(rm.DataIssue(rm.IssueCode.MALFORMED_PROPERTIES, 1),),
    )

    def finish(declarations, result, _):
        assert "Current mode is excerpts" in declarations[-1].description
        return terminal(result=result, excerpts=True)

    chat = harness.chat([retrieve(PROJECT.business_id, name=CONTEXT), finish])
    output = chat.ask("Summarize PRJ-000001", unexpected_reply)
    assert output.startswith("Partial answer\n")
    assert "Platform" in output and "No clients recorded" not in output


def test_every_retrieval_tool_has_answer_requirements():
    assert chatbot._ANSWER_COLLECTIONS.keys() == chatbot.tools._RETRIEVAL.keys()
    assert all(chatbot._ANSWER_COLLECTIONS.values())


@pytest.mark.parametrize("tool", chatbot.tools._RETRIEVAL)
def test_missing_topic_remains_required_even_when_missing_from_read(tool):
    label = chatbot.tools._RETRIEVAL[tool][0]
    identity = {"Project": PROJECT, "Employee": ADA, "Department": rm.EntityIdentity("Department", "DEP-000001")}[label]
    target = chatbot._Target(label, "id", identity.business_id)
    work = chatbot._Work(target, tool)
    question = chatbot._Question(deadline=60, context=local_context(), required=(work,), delivered={"read"})
    topics = chatbot._ANSWER_COLLECTIONS[tool]
    read = chatbot._CompletedRead(tool, identity, chatbot._Authorization(), covered_collections=topics)
    question.completed["read"] = read
    assert not chatbot._uncovered_work(question, question.delivered)
    for missing in topics:
        question.completed["read"] = replace(read, covered_collections=topics - {missing})
        assert chatbot._uncovered_work(question, question.delivered) == (work,)
        requirements = chatbot._answer_requirements(question)
        assert {item.collection for item in requirements} == topics


@pytest.mark.parametrize("topics", ["Skill requirements and technologies", "Context and skill requirements", "Context"])
def test_terminal_distinguishes_topics_from_the_same_read(harness, topics):
    requirement = rm.SkillRequirement(
        "S-1", "Required skill", "advanced",
        rm.EdgeEvidence(PROJECT, "REQUIRES_SKILL", rm.EntityIdentity("Skill", "S-1")),
    )
    technology = rm.ProjectTechnology(
        "T-1", "Recorded technology", "Languages",
        rm.EdgeEvidence(PROJECT, "USES_TECHNOLOGY", rm.EntityIdentity("Technology", "T-1")),
    )
    harness.operations[CONTEXT].side_effect = None
    harness.operations[CONTEXT].return_value = rm.ProjectContextResult(
        rm.LookupStatus.FOUND, candidate(PROJECT).summary, requirements=(requirement,), technologies=(technology,),
        details=rm.ProjectDetails("Project description", None, None, None),
        owner=rm.ProjectOwnership(
            rm.DepartmentSummary("DEP-000001", "Operations"),
            rm.EdgeEvidence(rm.EntityIdentity("Department", "DEP-000001"), "OWNS", PROJECT),
        ),
    )

    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[-1].description
        topic = "anchor" if topics == "Context" else "technologies"
        ref = next(row["evidence_ref"] for row in result.payload["records"] if row["collection"] == topic)
        return terminal(citation=ref)

    chat = harness.chat([retrieve(PROJECT.business_id, name=CONTEXT), finish])
    output = chat.ask(f"{topics} for PRJ-000001?", unexpected_reply)
    assert_complete_evidence(output)
    assert output.count("Required skill") == output.count("Recorded technology") == 1
    assert ("Project description" in output) == topics.startswith("Context")
    assert ("No clients recorded" in output) == topics.startswith("Context")
    assert output.count("name: Platform") == output.count("status: active") == int(topics.startswith("Context"))
    assert ("Operations" in output) == topics.startswith("Context")
    harness.operations[CONTEXT].assert_called_once()


def test_unrendered_profile_is_not_covered_by_empty_lists_sharing_its_reference(harness, monkeypatch):
    harness.operations[CONTEXT].side_effect = None
    harness.operations[CONTEXT].return_value = rm.ProjectContextResult(
        rm.LookupStatus.FOUND, candidate(PROJECT).summary,
        details=rm.ProjectDetails("Description", None, None, None),
        owner=complete_staffing(PROJECT, ADA).owner,
    )
    render = qa_evidence.EvidenceLedger.cited_excerpts

    def omit_profile(ledger, references, *, collections=None):
        if collections == {"anchor"}:
            return ()
        return render(ledger, references, collections=collections)

    monkeypatch.setattr(qa_evidence.EvidenceLedger, "cited_excerpts", omit_profile)
    chat = harness.chat([retrieve(PROJECT.business_id, name=CONTEXT), lambda _, data, __: terminal(result=data)])
    output = chat.ask("Context for PRJ-000001", unexpected_reply)
    assert output.startswith("Partial answer\n")
    assert "No clients recorded" in output and "Description" in output
    assert "Platform" not in output


@pytest.mark.parametrize("variation", ["clean", "rejected", "truncated", "not_rendered"])
def test_shared_anchor_renders_each_confirmed_empty_topic(harness, monkeypatch, variation):
    harness.operations[CONTEXT].side_effect = None
    harness.operations[CONTEXT].return_value = rm.ProjectContextResult(
        rm.LookupStatus.FOUND,
        candidate(PROJECT).summary,
        technologies_truncated=variation == "truncated",
        rejected_collections=frozenset({"technologies"}) if variation == "rejected" else frozenset(),
    )
    refs = []
    model_partial = variation in ("rejected", "truncated")
    if variation == "not_rendered":
        empty_excerpt = chatbot._empty_excerpt

        def omit_technologies(collection, reference, *, subject=None):
            return "" if collection == "technologies" else empty_excerpt(collection, reference, subject=subject)

        monkeypatch.setattr(chatbot, "_empty_excerpt", omit_technologies)

    def finish(declarations, result, _):
        assert f"Current mode is {'excerpts' if model_partial else 'normal'}" in declarations[-1].description
        ref = next(row["evidence_ref"] for row in result.payload["records"] if row["collection"] == "anchor")
        refs.append(ref)
        call = terminal(citation=ref, excerpts=model_partial)
        if not model_partial:
            call.arguments["statements"][0]["text"] = "No skill requirements are recorded."
        return call

    chat = harness.chat([retrieve(PROJECT.business_id, name=CONTEXT), finish])
    output = chat.ask("Skill requirements and technologies for PRJ-000001?", unexpected_reply)
    if variation == "clean":
        assert_complete_evidence(output)
        assert f"No requirements recorded. [{refs[0]}]" in output
        assert f"No technologies recorded. [{refs[0]}]" in output
    else:
        assert output.startswith("Partial answer\n")
        who = f" for Project {PROJECT.business_id}" if model_partial else ""
        assert f"No requirements recorded{who}. [{refs[0]}]" in output
        assert "No technologies recorded" not in output


@pytest.mark.parametrize("database_failure", [False, True])
def test_partial_empty_skills_excerpts_identify_their_subjects(harness, database_failure):
    if database_failure:
        harness.operations[SKILLS].side_effect = [
            rm.EmployeeSkillsResult(rm.LookupStatus.FOUND, candidate(ADA).summary),
            chatbot.graph.RetrievalError(
                "private database diagnostic", category=chatbot.graph.RetrievalErrorCategory.RECOVERABLE_READ,
            ),
        ]
    refs = []

    def finish(declarations, result, _):
        assert "Current mode is excerpts" in declarations[-1].description
        first = harness.exchanges[0].steps[1][1]
        refs.append(first.payload["records"][0]["evidence_ref"])
        if database_failure:
            assert result.payload == {"status": "retrieval_failed"}
        else:
            refs.append(result.payload["records"][0]["evidence_ref"])
        answer = terminal(citation=refs[0], excerpts=True)
        answer.arguments["excerpt_refs"] = refs
        return answer

    chat = harness.chat([retrieve(ADA.business_id), retrieve(GRACE.business_id, call_id="second"), finish], max_requests=3)
    text = "Skills for EMP-000001 and EMP-000002?"
    if not database_failure:
        text = "Skills for EMP-000001 and EMP-000002, and projects for EMP-000002?"
    output = chat.ask(text, unexpected_reply)
    assert output.startswith(f"Partial answer\n- No skills recorded for Employee EMP-000001. [{refs[0]}]")
    if database_failure:
        assert "EMP-000002" not in output
        assert output.endswith(chatbot._DATABASE_OMISSION)
    else:
        assert f"No skills recorded for Employee EMP-000002. [{refs[1]}]" in output


def test_partial_skills_answer_requires_more_than_the_profile_when_skills_were_lost(harness):
    harness.operations[SKILLS].side_effect = None
    harness.operations[SKILLS].return_value = rm.EmployeeSkillsResult(
        rm.LookupStatus.FOUND, candidate(ADA).summary, rejected_collections=frozenset({"skills"}),
    )
    chat = harness.chat([
        retrieve(ADA.business_id), lambda _, result, __: terminal(result=result, excerpts=True),
    ], max_requests=2)
    assert chat.ask("Skills for EMP-000001?", unexpected_reply) == chatbot._INSUFFICIENT


@pytest.mark.parametrize("choose_relevant", [True, False])
def test_partial_answer_filters_collections_and_unrelated_diagnostics(harness, choose_relevant):
    requirement = rm.SkillRequirement(
        "S-1", "Required skill", "advanced",
        rm.EdgeEvidence(PROJECT, "REQUIRES_SKILL", rm.EntityIdentity("Skill", "S-1")),
    )
    technology = rm.ProjectTechnology(
        "T-1", "Unrequested technology", "Languages",
        rm.EdgeEvidence(PROJECT, "USES_TECHNOLOGY", rm.EntityIdentity("Technology", "T-1")),
    )
    harness.operations[CONTEXT].side_effect = None
    harness.operations[CONTEXT].return_value = rm.ProjectContextResult(
        rm.LookupStatus.FOUND, candidate(PROJECT).summary,
        requirements=(requirement,), technologies=(technology,), technologies_truncated=True,
        requirements_truncated=True,
    )

    def finish(_, result, __):
        refs = {row["collection"]: row["evidence_ref"] for row in result.payload["records"]}
        assert set(refs) == {"anchor", "requirements"}
        assert "technologies" not in result.payload["source_truncated"]
        answer = terminal(citation=refs["anchor"], excerpts=True)
        if choose_relevant:
            answer.arguments["excerpt_refs"].append(refs["requirements"])
        return answer

    chat = harness.chat([retrieve(PROJECT.business_id, name=CONTEXT), finish], max_requests=2)
    output = chat.ask("Skill requirements for PRJ-000001?", unexpected_reply)
    assert output.startswith("Partial answer\n")
    assert "Required skill" in output
    assert "Unrequested technology" not in output
    assert "omissions: technologies" not in output
    assert "omissions: requirements" in output


def test_unrequested_truncation_does_not_change_normal_answer_mode(harness):
    requirement = rm.SkillRequirement(
        "S-1", "Required skill", "advanced",
        rm.EdgeEvidence(PROJECT, "REQUIRES_SKILL", rm.EntityIdentity("Skill", "S-1")),
    )
    harness.operations[CONTEXT].side_effect = None
    harness.operations[CONTEXT].return_value = rm.ProjectContextResult(
        rm.LookupStatus.FOUND, candidate(PROJECT).summary,
        requirements=(requirement,), technologies_truncated=True,
    )

    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[0].description
        ref = next(row["evidence_ref"] for row in result.payload["records"] if row["collection"] == "requirements")
        return terminal(citation=ref)

    chat = harness.chat([retrieve(PROJECT.business_id, name=CONTEXT), finish], max_requests=2)
    assert_complete_evidence(chat.ask("Skill requirements for PRJ-000001?", unexpected_reply))


@pytest.mark.parametrize("focus", [False, True])
@pytest.mark.parametrize("first,second", [(PROJECTS, SKILLS), (SKILLS, PROJECTS)])
@pytest.mark.parametrize("complete", [False, True])
def test_coordinated_employee_topics_cannot_substitute_for_each_other(harness, focus, first, second, complete):
    def after_first(declarations, result, _):
        assert "Current mode is excerpts" in declarations[-1].description
        return retrieve(ADA.business_id, name=second, call_id="second") if complete else terminal(result=result, excerpts=True)

    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[-1].description
        return terminal(result=result)

    chat = harness.chat([retrieve(ADA.business_id, name=first), after_first, finish])
    chat.focus = (ADA,) if focus else ()
    text = "For the same employee, show skills and projects." if focus else "Show skills and projects for EMP-000001"
    output = chat.ask(text, unexpected_reply)
    if complete:
        assert_complete_evidence(output)
        assert "No skills recorded." in output and "No assignments recorded." in output
    else:
        assert output.startswith("Partial answer\n")
    harness.operations[first].assert_called_once()
    assert harness.operations[second].call_count == complete


@pytest.mark.parametrize("annotation", ["EMP-000002", "PRJ-000001", 'employee "Grace Hopper"'])
def test_contradictory_annotation_requires_restatement_before_specialized_read(harness, annotation):
    harness.resolve.side_effect = [rm.EntityResolutionResult(FOUND, (candidate(GRACE),)),
                                   rm.EntityResolutionResult(FOUND, (candidate(ADA),))]
    chat = harness.chat([retrieve(ADA.business_id), lambda _, result, __: terminal(result=result)])

    def restate(prompt):
        assert not harness.exchanges
        harness.operations[SKILLS].assert_not_called()
        if not annotation.startswith("employee"):
            harness.resolve.assert_not_called()
            harness.resolve.side_effect = harness.resolve_literal
        return "Skills for EMP-000001 (EMP-000001)"

    assert_complete_evidence(chat.ask(f"Show skills for EMP-000001 ({annotation})", restate))
    harness.operations[SKILLS].assert_called_once_with(harness, ADA.business_id)


def test_annotation_conflict_between_clauses_requires_no_graph_lookup(harness):
    chat = harness.chat()
    question = ('Skills for employee "Ada Ng" (EMP-000001) and '
                'projects for employee "ADA NG" (EMP-000002)')
    with pytest.raises(chatbot.ChatError, match="clarify the intended target"):
        chat.ask(question, harness.reply(question))
    assert not harness.exchanges
    harness.resolve.assert_not_called()


@pytest.mark.parametrize("matches", [True, False])
def test_annotated_bare_name_disambiguates_projects_with_identity_verification(harness, matches):
    question = "Projects for Ada Ng (EMP-000001)"
    if matches:
        chat = harness.chat([
            retrieve("Ada Ng", name=PROJECTS, kind="full_name"),
            lambda _, result, __: terminal(result=result),
        ])
        assert_complete_evidence(chat.ask(question, harness.reply("1")))
        assert len(harness.notes) == 1 and f"Ada Ng ({ADA.business_id})" in harness.notes[0]
        harness.operations[PROJECTS].assert_called_once_with(harness, ADA.business_id)
    else:
        harness.resolve.side_effect = None
        harness.resolve.return_value = rm.EntityResolutionResult(FOUND, (candidate(GRACE),))
        chat = harness.chat()
        with pytest.raises(chatbot.ChatError, match="clarify the intended target"):
            chat.ask(question, harness.reply(question))
        assert not harness.exchanges
        assert len(harness.notes) == 1 and "Restate the full request" in harness.notes[0]
        harness.operations[PROJECTS].assert_not_called()
    harness.resolve.assert_any_call(harness, "Employee", "Ada Ng", match_by="full_name")


@pytest.mark.parametrize("resolved", [ADA, GRACE])
def test_verified_annotation_constrains_other_spelling_before_first_read(harness, resolved):
    harness.resolve.side_effect = [
        rm.EntityResolutionResult(FOUND, (candidate(ADA),)),
        rm.EntityResolutionResult(FOUND, (candidate(resolved),)),
    ]
    chat = harness.chat([
        retrieve("ADA NG", name=PROJECTS, kind="full_name"), retrieve("Ada Ng", kind="full_name", call_id="skills"),
        lambda _, result, __: terminal(result=result),
    ])
    question = ('Show skills for employee "Ada Ng" (EMP-000001) and '
                'projects for employee "ADA NG" (EMP-000001)')
    if resolved == GRACE:
        with pytest.raises(chatbot.ChatError, match="conflicts with the verified target annotation"):
            chat.ask(question, unexpected_reply)
        harness.operations[PROJECTS].assert_not_called()
        harness.operations[SKILLS].assert_not_called()
        assert len(harness.exchanges[0].steps) == 1
    else:
        assert_complete_evidence(chat.ask(question, unexpected_reply))
        harness.operations[PROJECTS].assert_called_once_with(harness, ADA.business_id)
        harness.operations[SKILLS].assert_called_once_with(harness, ADA.business_id)


@pytest.mark.parametrize("verified", [False, True])
@pytest.mark.parametrize("asserted", [False, True])
def test_replacement_is_committed_only_after_fresh_check(harness, observed_questions, verified, asserted):
    replacement = (
        rm.EntityResolutionResult(FOUND, (candidate(GRACE),))
        if verified else rm.EntityResolutionResult(rm.EntityResolutionStatus.NOT_FOUND)
    )
    harness.resolve.side_effect = [rm.EntityResolutionResult(FOUND, (candidate(ADA),)), replacement]
    harness.operations[PROJECTS].side_effect = [
        rm.EmployeeProjectsResult(rm.LookupStatus.NOT_FOUND),
        rm.EmployeeProjectsResult(rm.LookupStatus.FOUND, candidate(GRACE).summary),
    ]
    key = chatbot._Target("Employee", "full_name", "ADA NG")

    def restart(declarations, result, _):
        question = observed_questions[-1]
        assert chatbot._assertion_identity(question, key) == (ADA if asserted else None)
        assert chatbot._effective_targets(question, (key,)) == (key,)
        assert {tool.name for tool in declarations} == {PROJECTS, "submit_answer"}
        old = harness.exchanges[0].steps[1][1].payload["records"][0]["evidence_ref"]
        assert result is None and not question.ledger.has_citation(old)
        return retrieve(GRACE.business_id, name=PROJECTS)

    def clarify(prompt):
        if not harness.notes:
            return harness.reply(GRACE.business_id)(prompt)
        assert chatbot._effective_targets(observed_questions[-1], (key,)) == (key,)
        raise chatbot.ChatError("Replacement verification stopped.")

    chat = harness.chat(
        [retrieve("Ada Ng", kind="full_name"), retrieve("Ada Ng", name=PROJECTS, kind="full_name", call_id="projects")],
        [restart, lambda _, result, __: terminal(result=result, excerpts=True)],
    )
    text = 'Skills and projects for employee "Ada Ng"'
    if asserted:
        text += " (EMP-000001)"
    if verified:
        assert chat.ask(text, clarify).startswith("Partial answer\n")
    else:
        with pytest.raises(chatbot.ChatError, match="Replacement verification stopped"):
            chat.ask(text, clarify)
    if asserted:
        assert chatbot._assertion_identity(observed_questions[-1], key) == (GRACE if verified else ADA)
    expected_target = chatbot._Target("Employee", "id", GRACE.business_id) if verified else key
    assert chatbot._effective_targets(observed_questions[-1], (key,)) == (expected_target,)
    assert [entry.args[1] for entry in harness.operations[PROJECTS].call_args_list] == (
        [ADA.business_id, GRACE.business_id] if verified else [ADA.business_id]
    )


@pytest.mark.parametrize("projects_first", [False, True])
def test_asserted_name_correction_preserves_independent_exact_id_work(harness, projects_first):
    harness.operations[SKILLS].side_effect = [
        rm.EmployeeSkillsResult(rm.LookupStatus.NOT_FOUND),
        rm.EmployeeSkillsResult(rm.LookupStatus.FOUND, candidate(GRACE).summary),
    ]
    skills = retrieve("Ada Ng", kind="full_name", call_id="skills")
    projects = retrieve(ADA.business_id, name=PROJECTS, call_id="projects")

    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[0].description
        first = harness.exchanges[0].steps[1][1].payload["records"][0]["evidence_ref"]
        answer = terminal(result=result)
        answer.arguments["statements"][0]["evidence_refs"].append(first)
        return answer

    script = [projects, skills] if projects_first else [skills, projects]
    chat = harness.chat([*script, finish], max_requests=3)
    text = 'Skills for employee "Ada Ng" (EMP-000001) and projects for EMP-000001'
    assert_complete_evidence(chat.ask(text, harness.reply(GRACE.business_id)))
    assert len(harness.exchanges) == 1
    harness.operations[PROJECTS].assert_called_once_with(harness, ADA.business_id)
    assert [call.args[1] for call in harness.operations[SKILLS].call_args_list] == [ADA.business_id, GRACE.business_id]


def test_converged_exact_id_correction_preserves_the_other_assertion_scope(harness, observed_questions):
    harness.resolve.side_effect = [
        rm.EntityResolutionResult(FOUND, (candidate(ADA),)),
        rm.EntityResolutionResult(rm.EntityResolutionStatus.NOT_FOUND),
        rm.EntityResolutionResult(FOUND, (candidate(GRACE),)),
        rm.EntityResolutionResult(FOUND, (candidate(KATHERINE),)),
    ]
    harness.operations[PROJECTS].side_effect = [
        rm.EmployeeProjectsResult(rm.LookupStatus.NOT_FOUND),
        rm.EmployeeProjectsResult(rm.LookupStatus.FOUND, candidate(KATHERINE).summary),
    ]

    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[0].description
        skills = harness.exchanges[0].steps[1][1].payload["records"][0]["evidence_ref"]
        answer = terminal(result=result)
        answer.arguments["statements"][0]["evidence_refs"].append(skills)
        return answer

    chat = harness.chat([retrieve(ADA.business_id), retrieve(GRACE.business_id, name=PROJECTS, call_id="projects"), finish])
    replies = iter([GRACE.business_id, KATHERINE.business_id])
    text = 'Skills for employee "Ada Ng" (EMP-000001) and projects for EMP-000002'
    assert_complete_evidence(chat.ask(text, lambda prompt: harness.reply(next(replies))(prompt)))
    question, = observed_questions
    assert chatbot._assertion_identity(question, chatbot._Target("Employee", "full_name", "Ada Ng")) == GRACE
    assert [call.args[1] for call in harness.operations[PROJECTS].call_args_list] == [
        GRACE.business_id, KATHERINE.business_id,
    ]
    harness.operations[SKILLS].assert_called_once_with(harness, GRACE.business_id)


def install_reports(harness, monkeypatch):
    name = "get_direct_reports"
    label, _, description = chatbot.tools._RETRIEVAL[name]
    member = rm.DirectReport(candidate(KATHERINE).summary, rm.EdgeEvidence(KATHERINE, "REPORTS_TO", ADA))
    operation = Mock(return_value=rm.DirectReportsResult(rm.LookupStatus.FOUND, candidate(ADA).summary, (member,)))
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, name, (label, operation, description))
    return name


@pytest.mark.parametrize("found", [True, False])
def test_asserted_menu_variant_uses_one_fresh_check_of_the_displayed_identity(harness, monkeypatch, found):
    reports = install_reports(harness, monkeypatch)
    monkeypatch.setattr(chatbot, "MAX_RESOLUTIONS", 2)
    harness.resolve.side_effect = [
        rm.EntityResolutionResult(FOUND, (candidate(ADA),)),
        (rm.EntityResolutionResult(FOUND, (candidate(ADA),)) if found
         else rm.EntityResolutionResult(rm.EntityResolutionStatus.NOT_FOUND)),
    ]

    def proposed(_, result, __):
        member = result.payload["records"][1]["fact"]["edge"]["source"]["entity_ref"]
        return retrieve(member, kind="entity_ref", call_id="skills")

    def choose(prompt):
        assert f'ADA NG ({ADA.business_id})' in prompt
        assert not harness.session_open
        assert KATHERINE.business_id not in prompt
        return harness.reply("2")(prompt)

    chat = harness.chat([
        retrieve("Ada Ng", name=reports, kind="full_name"), proposed,
        lambda _, result, __: terminal(result=result),
    ])
    text = ('Reports for employee "Ada Ng" (EMP-000001) and '
            'skills for employee "ADA NG" (EMP-000001)')
    if found:
        assert_complete_evidence(chat.ask(text, choose))
        harness.operations[SKILLS].assert_called_once_with(harness, ADA.business_id)
    else:
        with pytest.raises(chatbot.ChatError, match="selected target could not be verified"):
            chat.ask(text, choose)
        harness.operations[SKILLS].assert_not_called()
    assert len(harness.exchanges) == 1
    assert [(entry.args[2], entry.kwargs["match_by"]) for entry in harness.resolve.call_args_list] == [
        ("Ada Ng", "full_name"), (ADA.business_id, "id"),
    ]


@pytest.mark.parametrize("route", [
    "original", "variant", "id", "reference", "other_topic", "department", "independent", "no_room",
    "no_alternative", "independent_resolver",
])
def test_pending_asserted_selection_is_scoped_across_equivalent_routes(harness, monkeypatch, route):
    reports = install_reports(harness, monkeypatch)
    dept_tool = "get_department_organization"
    label, _, description = chatbot.tools._RETRIEVAL[dept_tool]
    dept_id = "DEP-000001"
    department = Mock(return_value=rm.DepartmentOrganizationResult(
        rm.LookupStatus.FOUND, rm.DepartmentSummary(dept_id, "Operations"),
    ))
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, dept_tool, (label, department, description))
    without_extra_work = route in {"no_alternative", "independent_resolver"}
    expected_resolutions = (ADA, ADA) if without_extra_work else (ADA, PROJECT, ADA)
    harness.resolve.side_effect = [
        rm.EntityResolutionResult(FOUND, (candidate(identity),))
        for identity in expected_resolutions
    ]

    def proposed(_, result, __):
        member = result.payload["records"][1]["fact"]["edge"]["source"]["entity_ref"]
        return retrieve(member, kind="entity_ref", call_id="select")

    def choose(prompt):
        assert f'ADA NG ({ADA.business_id})' in prompt
        # Model exhaustion at the boundary after a known choice has been made.
        monkeypatch.setattr(chatbot, "MAX_RESOLUTIONS", harness.resolve.call_count)
        assert KATHERINE.business_id not in prompt
        return harness.reply("2")(prompt)

    def after_block(declarations, result, _):
        assert result.payload == {"status": "work_limit"}
        first = harness.exchanges[0].steps[1][1]
        if route in {"no_room", "no_alternative"}:
            assert [tool.name for tool in declarations] == ["submit_answer"]
            return terminal(result=first, excerpts=True)
        assert (dept_tool in {tool.name for tool in declarations}) == (not without_extra_work)
        if route == "department":
            return retrieve(dept_id, name=dept_tool, call_id="department")
        if route == "reference":
            reference = first.payload["records"][0]["fact"]["identity"]["entity_ref"]
            return retrieve(reference, kind="entity_ref", call_id="reproposed")
        if route in {"id", "independent", "other_topic", "independent_resolver"}:
            return retrieve(ADA.business_id, call_id="reproposed")
        spelling = "Ada Ng" if route == "original" else "ADA NG"
        return retrieve(spelling, kind="full_name", call_id="reproposed")

    def finish(declarations, result, _):
        assert "Current mode is excerpts" in declarations[0].description
        if route not in {"department", "independent", "independent_resolver"}:
            assert result.payload == {"status": "work_limit"}
            result = harness.exchanges[0].steps[1][1]
        return terminal(result=result, excerpts=True)

    chat = harness.chat([
        retrieve(ADA.business_id, name=reports), proposed, after_block, finish,
    ], max_requests=3 if route == "no_room" else 4)
    text = 'Reports for employee "Ada Ng" (EMP-000001) and skills for employee "ADA NG" (EMP-000001)'
    if not without_extra_work:
        text += ' and explain project "Platform" (PRJ-000001) and projects for DEP-000001'
    if route in {"independent", "independent_resolver"}:
        text += " and skills for EMP-000001"
    elif route == "other_topic":
        text += " and projects for EMP-000001"
    output = chat.ask(text, choose)
    assert output.startswith("Partial answer\n")
    if route == "no_room":
        assert "request budget prevented" in output
    elif without_extra_work:
        assert "resolver budget prevented" in output
    assert len(harness.notes) == 1 and harness.resolve.call_count == len(expected_resolutions)
    assert harness.operations[SKILLS].call_count == (route in {"independent", "independent_resolver"})
    assert department.call_count == (route == "department")


@pytest.mark.parametrize("route", ["initial_id", "id", "reference"])
def test_bare_annotation_only_correlates_an_already_selected_read(harness, monkeypatch, route):
    staff_project(harness, ADA)
    dept_tool = "get_department_organization"
    label, _, description = chatbot.tools._RETRIEVAL[dept_tool]
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, dept_tool, (label, Mock(), description))
    harness.resolve.side_effect = [
        rm.EntityResolutionResult(FOUND, (candidate(identity),)) for identity in (ADA, PROJECT)
    ]

    def choose(prompt):
        assert f"Ada Ng ({ADA.business_id})" in prompt
        monkeypatch.setattr(chatbot, "MAX_RESOLUTIONS", harness.resolve.call_count)
        return harness.reply("1")(prompt)

    def equivalent(declarations, result, _):
        assert result.payload == {"status": "work_limit"}
        assert dept_tool in {tool.name for tool in declarations}
        if route == "id":
            return retrieve(ADA.business_id, call_id="equivalent")
        parent = harness.exchanges[0].steps[1][1]
        member = parent.payload["records"][1]["fact"]["edge"]["source"]["entity_ref"]
        return retrieve(member, kind="entity_ref", call_id="equivalent")

    def finish(declarations, result, _):
        assert "Current mode is excerpts" in declarations[0].description
        assert result.payload == {"status": "work_limit"}
        return terminal(result=harness.exchanges[0].steps[1][1], excerpts=True)

    text = "Staffing for PRJ-000001 and skills for Ada Ng (EMP-000001) and projects for DEP-000001"
    initial = retrieve(PROJECT.business_id, name=STAFFING)
    if route == "initial_id":
        chat = harness.chat([initial, retrieve(ADA.business_id, call_id="unconfirmed")])
        with pytest.raises(chatbot.ChatError, match="not authorized"):
            chat.ask(text, unexpected_reply)
    else:
        chat = harness.chat([initial, retrieve("Ada Ng", kind="full_name", call_id="select"), equivalent, finish])
        assert chat.ask(text, choose).startswith("Partial answer\n")
        assert len(harness.notes) == 1
    harness.operations[SKILLS].assert_not_called()
    assert harness.resolve.call_count == 2


def test_annotated_bare_name_cannot_authorize_an_identically_named_employee(harness):
    harness.resolve.side_effect = [rm.EntityResolutionResult(FOUND, (candidate(PROJECT),))]
    chat = harness.chat([retrieve("Research Hub", kind="full_name")])
    with pytest.raises(chatbot.ChatError, match="invalid tool exchange"):
        chat.ask("Explain Research Hub (PRJ-000001)", unexpected_reply)
    harness.resolve.assert_called_once_with(harness, "Project", "Research Hub", match_by="full_name")
    harness.operations[SKILLS].assert_not_called()


def test_standalone_project_skills_prompt_offers_both_interpretations(harness):
    chat = harness.chat()
    with pytest.raises(chatbot.ChatError, match="clarify the intended target"):
        chat.ask("Show skills for PRJ-000001", harness.reply("Show skills for PRJ-000001"))
    prompt, = harness.notes
    assert "assigned employees' skills" in prompt and "skill requirements" in prompt
    assert not harness.exchanges


@pytest.mark.parametrize("finish_early", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_bare_name_comparison_tracks_both_locally_confirmed_operands(harness, finish_early, reverse):
    named = [("Ada Ng", ADA), ("Grace Hopper", GRACE)]
    if reverse:
        named.reverse()
    harness.resolve.side_effect = [
        rm.EntityResolutionResult(FOUND, (candidate(identity),))
        for _, identity in (named[:1] if finish_early else named)
        for _ in range(2)
    ]

    def finish(declarations, result, _):
        mode = "excerpts" if finish_early else "normal"
        assert f"Current mode is {mode}" in declarations[-1].description
        return terminal(result=result, excerpts=finish_early)

    def select(prompt):
        reads = harness.operations[SKILLS].call_count
        assert not harness.session_open
        assert named[reads][1].business_id in prompt
        assert harness.resolve.call_count == 2 * reads + 1
        return "1"

    calls = [retrieve(name, kind="full_name", call_id=f"read-{i}") for i, (name, _) in enumerate(named)]
    chat = harness.chat([*calls[:1 if finish_early else 2], finish])
    chat.focus = (KATHERINE,)
    answer = chat.ask("Compare Ada Ng and Grace Hopper?", select)
    if finish_early:
        assert answer.startswith("Partial answer\n")
    else:
        assert_complete_evidence(answer)
    assert harness.operations[SKILLS].call_count == (1 if finish_early else 2)
    assert chat.focus == ()


def test_partial_name_match_cannot_cover_a_comparison_operand(harness):
    chat = harness.chat([retrieve("Ada", kind="full_name")])
    with pytest.raises(chatbot.ChatError, match="not authorized"):
        chat.ask("Compare Ada Ng and Grace Hopper", unexpected_reply)
    harness.resolve.assert_not_called()
    harness.operations[SKILLS].assert_not_called()
    assert chat.focus == ()


def test_duplicate_of_confirmed_bare_operand_leaves_other_operand_available(harness):
    harness.resolve.side_effect = [
        rm.EntityResolutionResult(FOUND, (candidate(identity),))
        for identity in (ADA, ADA, GRACE, GRACE)
    ]

    def proceed(declarations, result, _):
        assert result.payload == {"status": "duplicate_retrieval"}
        assert SKILLS in {tool.name for tool in declarations}
        return retrieve("Grace Hopper", kind="full_name", call_id="grace")

    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[0].description
        return terminal(result=result)

    chat = harness.chat([
        retrieve("Ada Ng", kind="full_name"), retrieve(ADA.business_id, call_id="dup"),
        proceed, finish,
    ], max_requests=4)
    assert_complete_evidence(chat.ask("Compare Ada Ng and Grace Hopper?", harness.reply("1")))
    assert [call.args[1] for call in harness.operations[SKILLS].call_args_list] == [ADA.business_id, GRACE.business_id]
    assert len(harness.notes) == 2 and harness.resolve.call_count == 4


def test_corrected_bare_operand_on_restart_covers_only_its_verified_replacement(harness, observed_questions):
    harness.resolve.side_effect = [
        rm.EntityResolutionResult(FOUND, (candidate(ADA),)),
        rm.EntityResolutionResult(FOUND, (candidate(ADA),)),
        rm.EntityResolutionResult(rm.EntityResolutionStatus.SEARCH_LIMIT),
        rm.EntityResolutionResult(FOUND, (candidate(KATHERINE),)),
    ]

    def finish(declarations, result, _):
        assert "Current mode is excerpts" in declarations[0].description
        return terminal(result=result, excerpts=True)

    chat = harness.chat(
        [retrieve("Ada Ng", kind="full_name"), retrieve("Grace Hopper", kind="full_name", call_id="grace")],
        [retrieve(KATHERINE.business_id, call_id="replacement"), finish],
        max_requests=4,
    )
    replies = iter(["1", KATHERINE.business_id])
    assert chat.ask("Compare Ada Ng and Grace Hopper?", lambda prompt: harness.reply(next(replies))(prompt)).startswith(
        "Partial answer\n"
    )
    question = observed_questions[-1]
    missing, = chatbot._uncovered_work(question, question.delivered)
    assert missing.operand == "Ada Ng"
    assert question.completed["replacement"].anchor == KATHERINE
    assert chat.remaining_requests == 0 and chat.focus == ()


def test_two_comparison_operands_cannot_silently_bind_to_same_employee(harness):
    chat = harness.chat([retrieve("Ada Ng", kind="full_name"), retrieve("Grace Hopper", kind="full_name", call_id="two")])
    with pytest.raises(chatbot.ChatError, match="clarify the intended target"):
        chat.ask("Compare Ada Ng and Grace Hopper", harness.reply("1"))
    harness.operations[SKILLS].assert_called_once_with(harness, ADA.business_id)


@pytest.mark.parametrize("maximum", [2, 20])
def test_unread_comparison_operand_requires_excerpts_even_for_an_early_submission(harness, maximum):
    def finish(declarations, result, _):
        assert "Current mode is excerpts" in declarations[-1].description
        assert (len(declarations) == 1) is (maximum == 2)
        return terminal(result=result, excerpts=True)

    chat = harness.chat([retrieve(ADA.business_id), finish], max_requests=maximum)
    output = chat.ask("Compare EMP-000001 and EMP-000002?", unexpected_reply)
    assert output.startswith("Partial answer\n")
    assert ("budget prevented" in output) is (maximum == 2)
    assert chat.focus == ()


def test_third_retrieval_cannot_hide_unread_comparison_operand(harness, monkeypatch):
    name = "get_direct_reports"
    label, _, description = chatbot.tools._RETRIEVAL[name]
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, name, (label, lambda *args: rm.DirectReportsResult(
        rm.LookupStatus.FOUND, candidate(ADA).summary,
    ), description))

    def finish(declarations, result, _):
        assert [item.name for item in declarations] == ["submit_answer"]
        assert "Current mode is excerpts" in declarations[0].description
        return terminal(result=result, excerpts=True)

    chat = harness.chat([
        retrieve(ADA.business_id), retrieve(ADA.business_id, name=PROJECTS, call_id="projects"),
        retrieve(ADA.business_id, name=name, call_id="reports"), finish,
    ])
    assert "budget prevented" in chat.ask("Compare EMP-000001 and EMP-000002", unexpected_reply)


@pytest.mark.parametrize("additional,partial", [(None, True), (GRACE, False), (KATHERINE, True)])
def test_comparison_requires_shared_operation(harness, additional, partial):
    def finish(declarations, result, _):
        assert ("Current mode is excerpts" in declarations[-1].description) is partial
        return terminal(result=result, excerpts=partial)

    question = "Compare EMP-000001 and EMP-000002"
    calls = [retrieve(ADA.business_id), retrieve(GRACE.business_id, name=PROJECTS, call_id="projects")]
    if additional is not None:
        calls.append(retrieve(additional.business_id, call_id="skills"))
    if additional == KATHERINE:
        question += " and EMP-000003"
    chat = harness.chat([*calls, finish])
    output = chat.ask(question, unexpected_reply)
    assert output.startswith("Partial answer") is partial
    assert "No assignments recorded" in output and "No skills recorded" in output


def test_project_comparison_requires_shared_operation(harness):
    harness.operations[STAFFING].side_effect = None
    harness.operations[STAFFING].return_value = complete_staffing(PROJECT, ADA)
    chat = harness.chat([
        retrieve(PROJECT.business_id, name=STAFFING), retrieve("PRJ-000002", name=CONTEXT, call_id="context"),
        lambda decl, result, _: terminal(result=result, excerpts="Current mode is excerpts" in decl[-1].description),
    ])
    output = chat.ask("Compare PRJ-000001 and PRJ-000002", unexpected_reply)
    assert output.startswith("Partial answer")


def test_citing_one_of_two_completed_comparison_subjects_grants_no_implicit_focus(harness):
    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[-1].description
        return terminal(result=result)

    chat = harness.chat([
        retrieve(ADA.business_id), retrieve(GRACE.business_id, call_id="second"), finish,
    ], [retrieve(GRACE.business_id)])
    assert_complete_evidence(chat.ask("Compare EMP-000001 and EMP-000002", unexpected_reply))
    assert chat.focus == ()
    with pytest.raises(chatbot.ChatError, match="invalid tool exchange"):
        chat.ask("For the same employee, which skills are recorded?", unexpected_reply)
    assert harness.operations[SKILLS].call_count == 2


def test_delivered_reference_cannot_repeat_an_alias_read(harness):
    def repeat(_, result, __):
        return retrieve(result.payload["records"][0]["fact"]["identity"]["entity_ref"],
                        kind="entity_ref", call_id="duplicate")

    def finalize(declarations, result, _):
        assert [item.name for item in declarations] == ["submit_answer"]
        assert "Current mode is normal" in declarations[0].description
        assert result.payload == {"status": "duplicate_retrieval"}
        citation = harness.exchanges[0].steps[1][1].payload["records"][0]["evidence_ref"]
        return terminal(citation=citation)

    chat = harness.chat([retrieve(ADA.business_id), repeat, finalize])
    assert_complete_evidence(chat.ask("Skills of EMP-000001?", unexpected_reply))
    assert chat.focus == (ADA,)
    harness.operations[SKILLS].assert_called_once()
    harness.resolve.assert_called_once()


@pytest.mark.parametrize("maximum", [3, 4])
def test_duplicate_leaves_room_to_complete_an_established_comparison(harness, maximum):
    def duplicate(_, result, __):
        reference = result.payload["records"][0]["fact"]["identity"]["entity_ref"]
        return retrieve(reference, kind="entity_ref", call_id="duplicate")

    def next_subject(declarations, result, _):
        assert "Current mode is excerpts" in declarations[-1].description
        assert (result.call_id, result.name, result.payload) == ("duplicate", SKILLS, {"status": "duplicate_retrieval"})
        if maximum == 3:
            assert [tool.name for tool in declarations] == ["submit_answer"]
            return terminal(result=harness.exchanges[0].steps[1][1], excerpts=True)
        assert SKILLS in {tool.name for tool in declarations}
        return retrieve(GRACE.business_id, call_id="second")

    def finish(declarations, result, _):
        assert [item.name for item in declarations] == ["submit_answer"]
        assert "Current mode is normal" in declarations[0].description
        answer = terminal(result=result)
        original = harness.exchanges[0].steps[1][1]
        answer.arguments["statements"][0]["evidence_refs"].append(original.payload["records"][0]["evidence_ref"])
        return answer

    chat = harness.chat([retrieve(ADA.business_id), duplicate, next_subject, finish][:maximum], max_requests=maximum)
    output = chat.ask("Compare EMP-000001 and EMP-000002", unexpected_reply)
    if maximum == 4:
        assert_complete_evidence(output)
    else:
        assert output.startswith("Partial answer\n")
    expected = [ADA.business_id, GRACE.business_id] if maximum == 4 else [ADA.business_id]
    assert [call.args[1] for call in harness.operations[SKILLS].call_args_list] == expected
    assert harness.resolve.call_count == len(expected) and chat.remaining_requests == 0


@pytest.mark.parametrize("employee_first", [True, False])
@pytest.mark.parametrize("maximum", [3, 4])
def test_duplicate_continuation_for_typed_focus_and_project_is_order_independent(harness, employee_first, maximum):
    employee_read = retrieve(ADA.business_id, call_id="employee")
    project_read = retrieve(PROJECT.business_id, name=CONTEXT, call_id="project")
    first, second = (employee_read, project_read) if employee_first else (project_read, employee_read)
    duplicate = ToolCall("duplicate", first.name, first.arguments)

    def continue_or_finish(declarations, result, _):
        assert result.payload == {"status": "duplicate_retrieval"}
        assert "Current mode is excerpts" in declarations[-1].description
        if maximum == 3:
            assert [tool.name for tool in declarations] == ["submit_answer"]
            return terminal(result=harness.exchanges[0].steps[1][1], excerpts=True)
        assert second.name in {tool.name for tool in declarations}
        return second

    def finish(declarations, result, _):
        assert [tool.name for tool in declarations] == ["submit_answer"]
        assert "Current mode is normal" in declarations[0].description
        initial = harness.exchanges[0].steps[1][1]
        answer = terminal(result=result)
        answer.arguments["statements"][0]["evidence_refs"].append(initial.payload["records"][0]["evidence_ref"])
        return answer

    chat = harness.chat([first, duplicate, continue_or_finish, finish][:maximum], max_requests=maximum)
    chat.focus = (ADA,)
    output = chat.ask("For the same employee, show skills and explain PRJ-000001!", unexpected_reply)
    if maximum == 4:
        assert_complete_evidence(output)
    else:
        assert output.startswith("Partial answer\n")
    assert ("budget prevented" in output) is (maximum == 3)
    harness.operations[first.name].assert_called_once()
    assert harness.operations[second.name].call_count == (maximum == 4)


@pytest.mark.parametrize("employee_first", [True, False])
@pytest.mark.parametrize("maximum", [3, 4])
def test_duplicate_continuation_through_ambiguous_employee_clarification(harness, employee_first, maximum):
    employee_read = retrieve(ADA.business_id, call_id="employee")
    project_read = retrieve(PROJECT.business_id, name=CONTEXT, call_id="project")
    first, second = (employee_read, project_read) if employee_first else (project_read, employee_read)
    duplicate = (retrieve(GRACE.business_id, call_id="duplicate") if employee_first else
                 retrieve(PROJECT.business_id, name=CONTEXT, call_id="duplicate"))

    def reply(prompt):
        assert ADA.business_id in prompt and GRACE.business_id in prompt
        assert not harness.session_open
        harness.operations[SKILLS].assert_not_called()
        harness.notes.append(prompt)
        return "2"

    def continue_or_finish(declarations, result, _):
        assert result.payload == {"status": "duplicate_retrieval"}
        assert "Current mode is excerpts" in declarations[-1].description
        if maximum == 3:
            assert [tool.name for tool in declarations] == ["submit_answer"]
            return terminal(result=harness.exchanges[0].steps[1][1], excerpts=True)
        assert second.name in {tool.name for tool in declarations}
        return second

    def finish(declarations, result, _):
        assert [tool.name for tool in declarations] == ["submit_answer"]
        assert "Current mode is normal" in declarations[0].description
        original = harness.exchanges[0].steps[1][1]
        answer = terminal(result=result)
        answer.arguments["statements"][0]["evidence_refs"].append(original.payload["records"][0]["evidence_ref"])
        return answer

    chat = harness.chat([first, duplicate, continue_or_finish, finish][:maximum], max_requests=maximum)
    chat.focus = (ADA, GRACE)
    output = chat.ask("For the same employee, show skills and explain PRJ-000001.", reply)
    if maximum == 4:
        assert_complete_evidence(output)
    else:
        assert output.startswith("Partial answer\n")
    assert len(harness.notes) == (employee_first or maximum == 4)
    harness.operations[first.name].assert_called_once()
    assert harness.operations[second.name].call_count == (maximum == 4)
    if employee_first or maximum == 4:
        harness.operations[SKILLS].assert_called_once_with(harness, GRACE.business_id)


@pytest.mark.parametrize("has_focus", [False, True])
def test_duplicate_cannot_open_an_employee_read_without_a_viable_clarification(harness, monkeypatch, has_focus):
    if has_focus:
        monkeypatch.setattr(chatbot, "MAX_RESOLUTIONS", 1)

    def finish(declarations, result, _):
        assert [tool.name for tool in declarations] == ["submit_answer"]
        assert result.payload == {"status": "duplicate_retrieval"}
        assert "Current mode is excerpts" in declarations[0].description
        return terminal(result=harness.exchanges[0].steps[1][1], excerpts=True)

    chat = harness.chat([retrieve(PROJECT.business_id, name=CONTEXT),
                         retrieve(PROJECT.business_id, name=CONTEXT, call_id="duplicate"), finish])
    chat.focus = (ADA, GRACE) if has_focus else ()
    output = chat.ask("For the same employee, show skills and explain PRJ-000001.", unexpected_reply)
    assert output.startswith("Partial answer\n")
    assert ("budget prevented" in output) is has_focus
    harness.operations[SKILLS].assert_not_called()
    harness.resolve.assert_called_once()
    assert chat.focus == ((ADA, GRACE) if has_focus else ())


@pytest.mark.parametrize("label,topic,tool", [
    ("Project", "dependencies", "get_project_dependencies"),
    ("Employee", "skills", SKILLS),
    ("Department", "projects", "get_department_organization"),
])
def test_follow_up_context_retains_related_focus_with_long_ids(harness, monkeypatch, label, topic, tool):
    employee = rm.EntityIdentity("Employee", "EMP-" + "1" * 252)
    project = rm.EntityIdentity("Project", "PRJ-" + "2" * 252)
    department = rm.EntityIdentity("Department", "DEP-" + "3" * 252)
    target = {"Employee": employee, "Project": project, "Department": department}[label]
    if label == "Project":
        result = rm.ProjectDependenciesResult(rm.LookupStatus.FOUND, candidate(project).summary)
    elif label == "Employee":
        result = rm.EmployeeSkillsResult(rm.LookupStatus.FOUND, candidate(employee).summary)
    else:
        result = rm.DepartmentOrganizationResult(
            rm.LookupStatus.FOUND, rm.DepartmentSummary(department.business_id, "Operations"),
        )
    operation = Mock(return_value=result)
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, tool, (label, operation, chatbot.tools._RETRIEVAL[tool][2]))

    def follow(*_):
        focus = json.loads(harness.contexts[-1])["focus"]
        assert len(json.dumps(focus, ensure_ascii=False).encode()) <= chatbot.MAX_FOCUS_BYTES
        assert focus == [{"label": label, "business_id": target.business_id}]
        return retrieve(focus[0]["business_id"], name=tool)

    def finish(_, data, __):
        return terminal(result=data)

    if label == "Project":
        assignment = rm.EmployeeProjectAssignment(
            candidate(project).summary, "Engineer", 25, None, None, rm.EdgeEvidence(employee, "WORKS_ON", project),
        )
        harness.operations[PROJECTS].side_effect = None
        harness.operations[PROJECTS].return_value = rm.EmployeeProjectsResult(
            rm.LookupStatus.FOUND, candidate(employee).summary, (assignment,),
        )
        def cite_assignment(_, data, __):
            row = next(item for item in data.payload["records"] if item["collection"] == "assignments")
            return terminal(citation=row["evidence_ref"])

        chat = harness.chat([retrieve(employee.business_id, name=PROJECTS), cite_assignment], [follow, finish])
        assert_complete_evidence(chat.ask(f"Projects for {employee.business_id}", unexpected_reply))
        assert chat.focus == (employee, project)
    else:
        chat = harness.chat([follow, finish])
        chat.focus = (project, target)
    output = chat.ask(f"For the same {label.lower()}, show {topic}", unexpected_reply)
    assert_complete_evidence(output)
    operation.assert_called_once_with(harness, target.business_id)


def test_follow_up_rejects_focus_that_cannot_fit_after_json_escaping(harness):
    chat = harness.chat([])
    chat.focus = (rm.EntityIdentity("Employee", '\\' * 256),)
    with pytest.raises(chatbot.ChatError, match="clarify"):
        chat.ask("For the same employee, show skills", unexpected_reply)
    assert not harness.contexts


@pytest.mark.parametrize("route", ["id", "name", "choice_reference", "outside_reference"])
def test_pending_employee_skills_requires_local_selection_before_read(harness, route):
    staff_project(harness, ADA, KATHERINE)

    def propose(_, result, __):
        if route == "id":
            return retrieve(KATHERINE.business_id, call_id="skills")
        if route == "name":
            return retrieve("Ada Ng", kind="full_name", call_id="skills")
        assignment = result.payload["records"][1 if route == "choice_reference" else 2]
        reference = assignment["fact"]["edge"]["source"]["entity_ref"]
        return retrieve(reference, kind="entity_ref", call_id="skills")

    def select(prompt):
        harness.operations[SKILLS].assert_not_called()
        harness.resolve.assert_called_once_with(harness, "Project", PROJECT.business_id, match_by="id")
        assert ADA.business_id in prompt and GRACE.business_id in prompt
        assert KATHERINE.business_id not in prompt
        return harness.reply("2")(prompt)

    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[0].description
        assert result.call_id == "skills"
        return terminal(result=result)

    chat = harness.chat([retrieve(PROJECT.business_id, name=STAFFING), propose, finish], max_requests=3)
    chat.focus = (ADA, GRACE)
    assert_complete_evidence(chat.ask("For the same employee, show skills and explain PRJ-000001.", select))
    harness.operations[SKILLS].assert_called_once_with(harness, GRACE.business_id)
    assert harness.resolve.call_count == 2 and len(harness.notes) == 1 and len(harness.exchanges) == 1
    assert harness.resolve.call_args.args == (harness, "Employee", GRACE.business_id)
    assert harness.resolve.call_args.kwargs == {"match_by": "id"}


@pytest.mark.parametrize("case", ["empty_choices", "unknown_reference", "wrong_label", "failed_verification"])
def test_pending_employee_skills_fails_closed(harness, case):
    staff_project(harness, KATHERINE)
    if case == "failed_verification":
        harness.resolve.side_effect = [
            rm.EntityResolutionResult(FOUND, (candidate(PROJECT),)),
            rm.EntityResolutionResult(rm.EntityResolutionStatus.NOT_FOUND),
        ]

    def propose(_, result, __):
        if case == "unknown_reference":
            reference = "N.stale.0001"
        elif case == "wrong_label":
            reference = result.payload["records"][0]["fact"]["identity"]["entity_ref"]
        else:
            reference = result.payload["records"][1]["fact"]["edge"]["source"]["entity_ref"]
        return retrieve(reference, kind="entity_ref", call_id="skills")

    chat = harness.chat([retrieve(PROJECT.business_id, name=STAFFING), propose])
    chat.focus = () if case == "empty_choices" else (ADA, GRACE)
    focus = chat.focus
    failed_verification = case == "failed_verification"
    diagnostic = {"failed_verification": "could not be verified", "empty_choices": "invalid tool exchange"}
    with pytest.raises(chatbot.ChatError, match=diagnostic.get(case, "not authorized")):
        chat.ask("For the same employee, show skills and explain PRJ-000001.",
                 harness.reply("2") if failed_verification else unexpected_reply)
    harness.operations[SKILLS].assert_not_called()
    assert harness.resolve.call_count == 1 + failed_verification
    assert chat.focus == focus


@pytest.mark.parametrize("choose_employee", [False, True])
@pytest.mark.parametrize("kind,matching", [
    ("id", True), ("id", False), ("entity_ref", True), ("entity_ref", False),
    ("full_name", True), ("full_name", False), ("unknown_name", False),
])
def test_established_employee_skills_binding_applies_to_every_proposal(
    harness, monkeypatch, choose_employee, kind, matching,
):
    staff_project(harness, GRACE, ADA)
    if kind == "full_name":
        exchange = chatbot.Chat._exchange

        def verify_alias(chat, question, revision, reply):
            with harness.session() as session:
                chat._resolve(question, session, "Employee", "Ada Ng", match_by="full_name")
            return exchange(chat, question, revision, reply)

        monkeypatch.setattr(chatbot.Chat, "_exchange", verify_alias)
        harness.resolve.side_effect = lambda session, label, reference, *, match_by: (
            rm.EntityResolutionResult(FOUND, (candidate(GRACE),))
            if match_by == "full_name" and matching
            else harness.resolve_literal(session, label, reference, match_by=match_by)
        )

    def propose_again(_, result, __):
        if kind == "entity_ref":
            staffing = harness.exchanges[0].steps[1][1]
            row = staffing.payload["records"][1 if matching else 2]
            reference = row["fact"]["edge"]["source"]["entity_ref"]
        elif kind == "id":
            reference = (GRACE if matching else ADA).business_id
        else:
            return retrieve("Unknown Name" if kind == "unknown_name" else "ADA NG",
                            kind="full_name", call_id="again")
        return retrieve(reference, kind=kind, call_id="again")

    def finish(declarations, result, _):
        assert [tool.name for tool in declarations] == ["submit_answer"]
        assert "Current mode is normal" in declarations[0].description
        assert result.payload == {"status": "duplicate_retrieval"}
        return terminal(result=harness.exchanges[0].steps[2][1])

    chat = harness.chat([retrieve(PROJECT.business_id, name=STAFFING),
                         retrieve(GRACE.business_id, call_id="skills"), propose_again, finish])
    chat.focus = (ADA, GRACE) if choose_employee else (GRACE,)
    reply = harness.reply("2") if choose_employee else unexpected_reply
    if matching:
        assert_complete_evidence(chat.ask("For the same employee, show skills and explain PRJ-000001.", reply))
    else:
        with pytest.raises(chatbot.ChatError, match="not authorized"):
            chat.ask("For the same employee, show skills and explain PRJ-000001.", reply)
    harness.operations[SKILLS].assert_called_once_with(harness, GRACE.business_id)
    assert harness.resolve.call_count == 2 + (kind == "full_name")
    assert len(harness.notes) == choose_employee


def test_verified_alias_can_authorize_first_skills_read_with_independent_root(harness, observed_questions):
    def propose(_, __, ___):
        with harness.session() as session:
            harness_chat._resolve(observed_questions[0], session, "Employee", "Ada Ng", match_by="full_name")
        harness.operations[SKILLS].assert_not_called()
        return retrieve("ADA NG", kind="full_name", call_id="skills")

    harness_chat = harness.chat([
        retrieve(PROJECT.business_id, name=CONTEXT), propose,
        lambda _, result, __: terminal(result=result),
    ])
    harness_chat.focus = (ADA,)
    assert_complete_evidence(harness_chat.ask(MIXED_QUESTION, unexpected_reply))
    read = observed_questions[0].completed["skills"]
    assert read.anchor == ADA
    assert read.authorization == chatbot._Authorization(root=chatbot._Target("Employee", "id", ADA.business_id))
    harness.operations[SKILLS].assert_called_once_with(harness, ADA.business_id)
    assert [entry.kwargs["match_by"] for entry in harness.resolve.call_args_list] == ["id", "full_name", "id"]


def test_unrequested_employee_operation_cannot_bind_pending_skills(harness):
    chat = harness.chat([
        retrieve(PROJECT.business_id, name=CONTEXT),
        retrieve(ADA.business_id, name=PROJECTS, call_id="projects"),
    ])
    chat.focus = (ADA, GRACE)
    with pytest.raises(chatbot.ChatError, match="invalid tool exchange"):
        chat.ask(MIXED_QUESTION, unexpected_reply)
    assert chat.focus == (ADA, GRACE)
    harness.operations[PROJECTS].assert_not_called()
    harness.operations[SKILLS].assert_not_called()


def test_project_excerpt_preserves_employee_choices_for_later_follow_up(harness):
    def excerpt(declarations, result, _):
        assert "Current mode is excerpts" in declarations[-1].description
        return terminal(result=result, excerpts=True)

    chat = harness.chat(
        [retrieve(PROJECT.business_id, name=CONTEXT), excerpt],
        [retrieve(ADA.business_id), lambda _, result, __: terminal(result=result)],
    )
    chat.focus = (ADA, GRACE)
    output = chat.ask("For the same employee, show skills and explain PRJ-000001.", unexpected_reply)
    assert output.startswith("Partial answer\n")
    assert chat.focus == (ADA, GRACE)

    def select(prompt):
        assert ADA.business_id in prompt and GRACE.business_id in prompt
        harness.operations[SKILLS].assert_not_called()
        return harness.reply("2")(prompt)

    assert_complete_evidence(chat.ask("For the same employee, show skills.", select))
    harness.operations[SKILLS].assert_called_once_with(harness, GRACE.business_id)


def test_incidental_project_reference_does_not_establish_required_work(harness):
    def finish(declarations, result, _):
        assert [tool.name for tool in declarations] == ["submit_answer"]
        assert result.payload == {"status": "duplicate_retrieval"}
        assert "Current mode is normal" in declarations[0].description
        return terminal(result=harness.exchanges[0].steps[1][1])

    chat = harness.chat([retrieve(ADA.business_id), retrieve(ADA.business_id, call_id="duplicate"), finish])
    chat.focus = (ADA,)
    output = chat.ask("For the same employee, show skills without explaining PRJ-000001.", unexpected_reply)
    assert_complete_evidence(output)
    harness.operations[CONTEXT].assert_not_called()


def test_explicit_project_exclusion_cannot_authorize_a_project_read(harness):
    chat = harness.chat([retrieve(PROJECT.business_id, name=CONTEXT)])
    chat.focus = (ADA,)
    with pytest.raises(chatbot.ChatError, match="invalid tool exchange"):
        chat.ask("For the same employee, show skills without explaining PRJ-000001.", unexpected_reply)
    harness.resolve.assert_not_called()
    harness.operations[CONTEXT].assert_not_called()


def test_excluded_project_name_is_blocked_before_confirmation(harness):
    chat = harness.chat([retrieve("Skills", name=CONTEXT, kind="full_name")])
    chat.focus = (ADA,)
    with pytest.raises(chatbot.ChatError, match="invalid tool exchange"):
        chat.ask("For the same employee, show skills without explaining PRJ-000001.", harness.reply("1"))
    harness.resolve.assert_not_called()
    harness.operations[CONTEXT].assert_not_called()


@pytest.mark.parametrize("retrieve_skills", [False, True])
def test_project_context_does_not_cover_requested_skills(harness, retrieve_skills):
    def after_context(declarations, result, _):
        assert "Current mode is excerpts" in declarations[-1].description
        if retrieve_skills:
            return retrieve(ADA.business_id, call_id="skills")
        return terminal(result=result, excerpts=True)

    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[-1].description
        assert {row["collection"] for row in result.payload["records"]} == {"anchor"}
        return terminal(result=result)

    chat = harness.chat([
        retrieve(PROJECT.business_id, name=CONTEXT, call_id="project"), after_context, finish,
    ])
    chat.focus = (ADA,)
    output = chat.ask("For the same employee, show skills and summarize PRJ-000001.", unexpected_reply)
    if retrieve_skills:
        assert_complete_evidence(output)
    else:
        assert output.startswith("Partial answer\n")
    assert harness.operations[SKILLS].call_count == retrieve_skills


def test_duplicate_for_different_employee_operation_leaves_required_skills_outstanding(harness):
    def continue_to_skills(declarations, result, _):
        assert result.payload == {"status": "duplicate_retrieval"}
        assert SKILLS in {tool.name for tool in declarations}
        assert "Current mode is excerpts" in declarations[-1].description
        return retrieve(ADA.business_id, call_id="skills")

    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[-1].description
        return terminal(result=result)

    chat = harness.chat([
        retrieve(ADA.business_id, name=PROJECTS), retrieve(ADA.business_id, name=PROJECTS, call_id="dup"),
        continue_to_skills, finish,
    ])
    chat.focus = (ADA,)
    assert_complete_evidence(chat.ask("For the same employee, show skills and projects.", unexpected_reply))
    harness.operations[SKILLS].assert_called_once()
    harness.operations[PROJECTS].assert_called_once()


@pytest.mark.parametrize("empty_kind", ["clean", "rejected", "truncated"])
def test_empty_skills_collection_keeps_anchor_and_requires_clean_result(harness, empty_kind):
    harness.operations[SKILLS].side_effect = None
    harness.operations[SKILLS].return_value = rm.EmployeeSkillsResult(
        rm.LookupStatus.FOUND, candidate(ADA).summary,
        truncated=empty_kind == "truncated",
        rejected_collections=frozenset({"skills"}) if empty_kind == "rejected" else frozenset(),
    )

    def finish(declarations, result, _):
        mode = "normal" if empty_kind == "clean" else "excerpts"
        assert f"Current mode is {mode}" in declarations[-1].description
        assert [row["collection"] for row in result.payload["records"]] == ["anchor"]
        return terminal(result=result, excerpts=empty_kind != "clean")

    chat = harness.chat([retrieve(PROJECT.business_id, name=CONTEXT), retrieve(ADA.business_id, call_id="skills"), finish])
    chat.focus = (ADA,)
    output = chat.ask(MIXED_QUESTION, unexpected_reply)
    if empty_kind == "clean":
        assert_complete_evidence(output)
    else:
        assert output.startswith("Partial answer\n")


@pytest.fixture
def zero_row_projection(monkeypatch):
    """Inject empty envelopes at projection without inventing a graph result shape."""
    project = chatbot.prepare_evidence

    def configure(*, omitted=False):
        def prepare(result):
            prepared = project(result)
            if not isinstance(result, rm.EmployeeSkillsResult):
                return prepared
            payload = prepared.payload
            assert [row["collection"] for row in payload["records"]] == ["anchor"]
            payload["records"] = []
            payload["application_truncated"]["anchor"] = omitted
            encoded = json.dumps(payload).encode()
            return replace(prepared, _encoded=encoded, _candidate_pool=encoded)

        monkeypatch.setattr(chatbot, "prepare_evidence", prepare)

    return configure


@pytest.mark.parametrize("other_evidence", [False, True])
def test_clean_metadata_only_delivery_records_attempt_without_creating_references(
    harness, observed_questions, other_evidence, zero_row_projection,
):
    zero_row_projection()

    def finish(declarations, result, _):
        assert result.payload["records"] == []
        assert "Current mode is excerpts" in declarations[-1].description
        project = harness.exchanges[0].steps[1][1]
        return terminal(result=project, excerpts=True)

    calls = [retrieve(PROJECT.business_id, name=CONTEXT)] if other_evidence else []
    chat = harness.chat([*calls, retrieve(ADA.business_id, call_id="skills"), finish], max_requests=2 + other_evidence)
    chat.focus = (ADA,)
    output = chat.ask(MIXED_QUESTION if other_evidence else "Skills of EMP-000001?", unexpected_reply)
    question, = observed_questions
    if other_evidence:
        assert output.startswith("Partial answer\n")
        assert "budget prevented" not in output
        assert "skills" in question.delivered and (SKILLS, ADA) in question.reads
        missing, = chatbot._uncovered_work(question, question.delivered)
        assert missing.tool == SKILLS and chatbot._work_subject(question, missing) == ADA
        assert all("skills" not in origins for origins in question.origins.values())
        assert len(question.origins) == 1
    else:
        assert output == "The available evidence is insufficient to answer the question."
        assert question.delivered == set() and chat.remaining_requests == 1
        assert not question.ledger.has_delivered_evidence


def test_late_metadata_only_response_does_not_cover_work(harness, observed_questions, zero_row_projection):
    zero_row_projection()

    def late(_, result, __):
        assert result.payload["records"] == []
        harness.now = 60
        return terminal()

    chat = harness.chat([retrieve(ADA.business_id), late])
    with pytest.raises(chatbot.ChatError, match="active time limit"):
        chat.ask("Skills of EMP-000001?", unexpected_reply)
    question, = observed_questions
    assert not question.delivered and chatbot._uncovered_work(question, question.delivered)


def test_projected_away_rows_do_not_cover_work(harness, zero_row_projection):
    zero_row_projection(omitted=True)

    def finish(declarations, result, _):
        assert result.payload["records"] == [] and result.payload["application_truncated"]["anchor"]
        assert "Current mode is excerpts" in declarations[-1].description
        return terminal(result=harness.exchanges[0].steps[1][1], excerpts=True)

    chat = harness.chat([retrieve(PROJECT.business_id, name=CONTEXT), retrieve(ADA.business_id, call_id="skills"), finish])
    chat.focus = (ADA,)
    assert chat.ask(MIXED_QUESTION, unexpected_reply).startswith("Partial answer\n")


def test_missing_assignment_diagnostic_prevents_claiming_full_group_coverage(harness):
    staff_project(harness)
    staffing = harness.operations[STAFFING]
    staffing.return_value = replace(staffing.return_value, issues=(rm.DataIssue(rm.IssueCode.MISSING_ASSIGNMENT, 1),))

    def finish(declarations, result, _):
        assert "Current mode is excerpts" in declarations[-1].description
        return terminal(result=result, excerpts=True)

    chat = harness.chat([retrieve(PROJECT.business_id, name=STAFFING), finish], max_requests=2)
    output = chat.ask("Who works on PRJ-000001, and what skills are recorded?", unexpected_reply)
    assert output == chatbot._INSUFFICIENT


@pytest.mark.parametrize("broad,truncated,rejected", [
    (False, False, False), (True, False, False), (False, True, False), (False, False, True),
])
def test_manager_assignment_diagnostic_scope(harness, broad, truncated, rejected):
    staffing = complete_staffing(PROJECT, ADA, GRACE)
    harness.operations[STAFFING].side_effect = None
    harness.operations[STAFFING].return_value = replace(
        staffing, assignments=staffing.assignments[1:], truncated=truncated,
        rejected_collections=frozenset({"assignments"}) if rejected else frozenset(),
        issues=(rm.DataIssue(rm.IssueCode.MISSING_MANAGER_ASSIGNMENT, 1),),
    )

    def finish(declarations, result, _):
        assert bool(result.payload["issues"]) is broad
        partial = "Current mode is excerpts" in declarations[-1].description
        assignment = next(row for row in result.payload["records"] if row["collection"] == "assignments")
        return terminal(citation=assignment["evidence_ref"], excerpts=partial)

    chat = harness.chat([retrieve(PROJECT.business_id, name=STAFFING), finish])
    output = chat.ask("Staffing for PRJ-000001" if broad else "Who works on PRJ-000001?", unexpected_reply)
    assert output.startswith("Partial answer") is (broad or truncated or rejected)
    assert ("missing_manager_assignment" in output) is broad
    assert "WORKS_ON" in output and GRACE.business_id in output


@pytest.mark.parametrize("assignments_only", [False, True])
def test_missing_project_manager_only_affects_broad_staffing(harness, assignments_only):
    staff_project(harness, ADA)
    staffing = harness.operations[STAFFING]
    department = rm.EntityIdentity("Department", "DEP-000001")
    staffing.return_value = replace(
        staffing.return_value,
        owner=rm.ProjectOwnership(
            rm.DepartmentSummary(department.business_id, "Operations"),
            rm.EdgeEvidence(department, "OWNS", PROJECT),
        ),
        issues=(rm.DataIssue(rm.IssueCode.MISSING_MANAGER, 1),),
    )

    def finish(declarations, result, _):
        assert f"Current mode is {'normal' if assignments_only else 'excerpts'}" in declarations[-1].description
        assignment = next(row for row in result.payload["records"] if row["collection"] == "assignments")
        return terminal(citation=assignment["evidence_ref"], excerpts=not assignments_only)

    chat = harness.chat([retrieve(PROJECT.business_id, name=STAFFING), finish])
    if assignments_only:
        output = chat.ask("Who works on PRJ-000001?", unexpected_reply)
        assert_complete_evidence(output)
        assert "WORKS_ON" in output and "missing_manager" not in output
    else:
        output = chat.ask("Staffing for PRJ-000001", unexpected_reply)
        assert output.startswith("Partial answer\n")
        assert "WORKS_ON" in output and "missing_manager (1)" in output


@pytest.mark.parametrize("question_kind", ["assignments", "with skills", "staffing"])
@pytest.mark.parametrize("citation", ["anchor", "assignments", "manager", "owner"])
def test_project_assignment_questions_scope_terminal_citations(harness, monkeypatch, question_kind, citation):
    inject_extra = question_kind != "staffing" and citation in ("manager", "owner")
    if inject_extra:
        # Exercise terminal citation checks independently of the delivery filter.
        original_selection = chatbot._delivery_collections

        def include_staffing(question, read):
            return None if read.tool == STAFFING else original_selection(question, read)

        monkeypatch.setattr(chatbot, "_delivery_collections", include_staffing)
    staff_project(harness, ADA, GRACE)
    staffing = harness.operations[STAFFING]
    department = rm.EntityIdentity("Department", "DEP-000001")
    staffing.return_value = replace(
        staffing.return_value,
        owner=rm.ProjectOwnership(
            rm.DepartmentSummary(department.business_id, "Operations"),
            rm.EdgeEvidence(department, "OWNS", PROJECT),
        ),
        manager=rm.ProjectManagement(candidate(KATHERINE).summary, rm.EdgeEvidence(KATHERINE, "MANAGES", PROJECT)),
    )

    def member(index):
        def follow(_, result, __):
            staffing_result = harness.exchanges[0].steps[1][1]
            assignments = [row for row in staffing_result.payload["records"] if row["collection"] == "assignments"]
            ref = assignments[index]["fact"]["edge"]["source"]["entity_ref"]
            return retrieve(ref, kind="entity_ref", call_id=f"member-{index}")
        return follow

    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[-1].description
        original = harness.exchanges[0].steps[1][1]
        refs = {row["collection"]: row["evidence_ref"] for row in original.payload["records"]}
        if question_kind == "staffing" or inject_extra:
            assert {"owner", "manager"} <= refs.keys()
        else:
            assert set(refs) == {"anchor", "assignments"}
        ref = refs[citation]
        return terminal(citation=ref)

    script = [retrieve(PROJECT.business_id, name=STAFFING)]
    if question_kind == "with skills":
        script.extend([member(0), member(1)])
        text = "Who works on PRJ-000001, and what skills do they have?"
    elif question_kind == "staffing":
        text = "Staffing for PRJ-000001?"
    else:
        text = "Who works on PRJ-000001?"
    chat = harness.chat([*script, finish])
    output = chat.ask(text, unexpected_reply)
    if question_kind == "staffing":
        assert_complete_evidence(output)
        assert "Platform" in output and "status: active" in output
        assert "OWNS" in output and "MANAGES" in output and output.count("WORKS_ON") == 2
    elif citation != "assignments":
        assert output == chatbot._INSUFFICIENT
    else:
        assert_complete_evidence(output)
        assert GRACE.business_id in output and "WORKS_ON" in output
        assert "OWNS" not in output and "MANAGES" not in output
        if question_kind == "with skills":
            assert output.count("No skills recorded.") == 2
    assert harness.operations[SKILLS].call_count == (2 if question_kind == "with skills" else 0)


@pytest.mark.parametrize("drop_row", [False, True])
def test_project_assignment_completeness_uses_rendered_rows(harness, monkeypatch, drop_row):
    staff_project(harness, ADA, GRACE)
    render_excerpts = qa_evidence.EvidenceLedger.cited_excerpts
    if drop_row:
        def omit_grace(ledger, references, *, collections=None):
            return tuple(
                (ref, line) for ref, line in render_excerpts(ledger, references, collections=collections)
                if GRACE.business_id not in line
            )
        monkeypatch.setattr(qa_evidence.EvidenceLedger, "cited_excerpts", omit_grace)

    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[-1].description
        refs = [row["evidence_ref"] for row in result.payload["records"] if row["collection"] == "assignments"]
        call = terminal(citation=refs[0])
        call.arguments["statements"][0].update(text="Only EMP-000001 works on the project.", evidence_refs=refs)
        return call

    chat = harness.chat([retrieve(PROJECT.business_id, name=STAFFING), finish])
    output = chat.ask("Who works on PRJ-000001?", unexpected_reply)
    assert "Only EMP-000001" not in output and ADA.business_id in output
    if drop_row:
        assert output.startswith("Partial answer\n") and GRACE.business_id not in output
        assert chat.focus == (PROJECT,)
    else:
        assert_complete_evidence(output)
        assert GRACE.business_id in output and output.count("WORKS_ON") == 2


def test_project_manager_skills_cannot_cover_assignment_member_skills(harness):
    staff_project(harness, ADA)
    staffing = harness.operations[STAFFING]
    staffing.return_value = replace(
        staffing.return_value,
        manager=rm.ProjectManagement(candidate(KATHERINE).summary, rm.EdgeEvidence(KATHERINE, "MANAGES", PROJECT)),
    )

    def follow_manager(_, result, __):
        assert "manager" not in {row["collection"] for row in result.payload["records"]}
        return retrieve(KATHERINE.business_id, call_id="manager")

    chat = harness.chat([retrieve(PROJECT.business_id, name=STAFFING), follow_manager])
    with pytest.raises(chatbot.ChatError, match="not authorized"):
        chat.ask("Who works on PRJ-000001, and what skills are recorded?", unexpected_reply)
    harness.operations[SKILLS].assert_not_called()


def test_duplicate_of_incomplete_read_does_not_invent_a_budget_cutoff(harness):
    harness.operations[SKILLS].side_effect = None
    skill = rm.EmployeeSkill(
        "S-1", "Recorded skill", "Technical", "expert", 3.0,
        rm.EdgeEvidence(ADA, "HAS_SKILL", rm.EntityIdentity("Skill", "S-1")),
    )
    harness.operations[SKILLS].return_value = rm.EmployeeSkillsResult(
        rm.LookupStatus.FOUND, candidate(ADA).summary, (skill,), rejected_collections=frozenset({"skills"}),
    )

    def finish(declarations, result, _):
        assert [tool.name for tool in declarations] == ["submit_answer"]
        assert result.payload == {"status": "duplicate_retrieval"}
        return terminal(result=harness.exchanges[0].steps[1][1], excerpts=True)

    chat = harness.chat([retrieve(ADA.business_id), retrieve(ADA.business_id, call_id="duplicate"), finish])
    output = chat.ask("Show skills for EMP-000001", unexpected_reply)
    assert output.startswith("Partial answer\n") and "budget prevented" not in output


def test_resolver_limit_on_optional_read_leaves_resolver_free_required_work(harness, monkeypatch):
    monkeypatch.setattr(chatbot, "MAX_RESOLUTIONS", 1)
    dept_id = "DEP-000001"
    dept_tool = "get_department_organization"
    label, _, description = chatbot.tools._RETRIEVAL[dept_tool]
    read_department = Mock(return_value=rm.DepartmentOrganizationResult(
        rm.LookupStatus.FOUND, rm.DepartmentSummary(dept_id, "Operations"),
    ))
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, dept_tool, (label, read_department, description))

    def optional(_, result, __):
        reference = result.payload["records"][0]["fact"]["identity"]["entity_ref"]
        return retrieve(reference, name=PROJECTS, kind="entity_ref", call_id="optional")

    def required(declarations, result, _):
        assert result.payload == {"status": "work_limit"}
        assert dept_tool in {tool.name for tool in declarations}
        return retrieve(dept_id, name=dept_tool, call_id="required")

    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[0].description
        return terminal(result=result)

    chat = harness.chat([retrieve("Ada Ng", kind="full_name"), optional, required, finish])
    assert_complete_evidence(chat.ask('Explain employee "Ada Ng" and projects for DEP-000001', unexpected_reply))
    read_department.assert_called_once_with(harness, dept_id)
    harness.operations[PROJECTS].assert_not_called()


@pytest.mark.parametrize("after_cutoff", ["department", "equivalent", "no_room"])
def test_blocked_selected_name_does_not_consume_other_required_work(harness, monkeypatch, after_cutoff):
    staff_project(harness, KATHERINE)
    dept_id = "DEP-000001"
    dept_tool = "get_department_organization"
    label, _, description = chatbot.tools._RETRIEVAL[dept_tool]
    read_department = Mock(return_value=rm.DepartmentOrganizationResult(
        rm.LookupStatus.FOUND, rm.DepartmentSummary(dept_id, "Operations"),
    ))
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, dept_tool, (label, read_department, description))
    harness.resolve.side_effect = [
        rm.EntityResolutionResult(FOUND, (candidate(identity),))
        for identity in (PROJECT, ADA, PROJECT)
    ]

    def select_member(_, result, __):
        member = result.payload["records"][1]["fact"]["edge"]["source"]["entity_ref"]
        return retrieve(member, name=PROJECTS, kind="entity_ref", call_id="select")

    def after_selection(declarations, result, _):
        assert result.payload == {"status": "work_limit"}
        if after_cutoff == "no_room":
            assert [tool.name for tool in declarations] == ["submit_answer"]
            return terminal(result=harness.exchanges[0].steps[1][1], excerpts=True)
        assert dept_tool in {tool.name for tool in declarations}
        if after_cutoff == "equivalent":
            return retrieve("GRACE HOPPER", name=PROJECTS, kind="full_name", call_id="equivalent")
        return retrieve(dept_id, name=dept_tool, call_id="required")

    def finish(declarations, result, _):
        assert "Current mode is excerpts" in declarations[0].description
        if after_cutoff == "equivalent":
            assert result.payload == {"status": "work_limit"}
            result = harness.exchanges[0].steps[1][1]
        return terminal(result=result, excerpts=True)

    chat = harness.chat([
        retrieve(PROJECT.business_id, name=STAFFING), select_member, after_selection, finish,
    ], max_requests=3 if after_cutoff == "no_room" else 4)
    question = ('Staffing for project "Platform" (PRJ-000001) and skills of employee "Ada Ng" (EMP-000001) '
                'and projects for employee "Grace Hopper" and projects for DEP-000001')
    assert chat.ask(question, harness.reply("1")).startswith("Partial answer\n")
    assert "Grace Hopper" in harness.notes[0] and KATHERINE.business_id not in harness.notes[0]
    assert len(harness.notes) == 1
    assert harness.resolve.call_count == 3
    assert read_department.call_count == (after_cutoff == "department")
    harness.operations[PROJECTS].assert_not_called()


@pytest.mark.parametrize("case,citation", [
    ("missing", "department"), ("unreported", "department"), ("rejected", "department"),
    ("complete", "department"), ("complete", "office"),
])
def test_employee_organization_requires_department_and_base_office(harness, monkeypatch, case, citation):
    tool = "get_employee_organization"
    department = rm.EntityIdentity("Department", "DEP-000001")
    office = rm.EntityIdentity("Office", "OFF-000001")
    result = rm.EmployeeOrganizationResult(
        rm.LookupStatus.FOUND, candidate(ADA).summary,
        department=rm.EmployeeDepartment(
            rm.DepartmentSummary(department.business_id, "Engineering"),
            rm.EdgeEvidence(ADA, "WORKS_IN", department),
        ),
        office=rm.EmployeeBaseOffice(
            rm.OfficeSummary(office.business_id, "Headquarters", "Stockholm", "Sweden"),
            rm.EdgeEvidence(ADA, "BASED_AT", office),
        ) if case == "complete" else None,
        issues=(rm.DataIssue(rm.IssueCode.MISSING_BASE_OFFICE, 1),) if case == "missing" else (),
        rejected_collections=frozenset({"office"}) if case == "rejected" else frozenset(),
    )
    label, _, description = chatbot.tools._RETRIEVAL[tool]
    operation = Mock(return_value=result)
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, tool, (label, operation, description))

    def finish(declarations, result, _):
        refs = {row["collection"]: row["evidence_ref"] for row in result.payload["records"]}
        mode = "normal" if case == "complete" else "excerpts"
        assert f"Current mode is {mode}." in declarations[0].description
        return terminal(citation=refs[citation], excerpts=case != "complete")

    chat = harness.chat([retrieve(ADA.business_id, name=tool), finish], max_requests=2)
    output = chat.ask("Organization for EMP-000001", unexpected_reply)
    if case == "complete":
        assert_complete_evidence(output)
        assert "Engineering" in output and "Stockholm" in output
    else:
        assert output.startswith("Partial answer\n")
        assert "Engineering" in output and "budget prevented" not in output
        assert "Evidence for office is incomplete" in output
        assert ("missing_base_office (1)" in output) == (case == "missing")
        assert ("source rejected records: office" in output) == (case == "rejected")
    operation.assert_called_once_with(harness, ADA.business_id)


@pytest.mark.parametrize("topic", ["Organization", "Projects"])
def test_department_profile_only_in_broad_answer(harness, monkeypatch, topic):
    department = rm.EntityIdentity("Department", "DEP-000001")
    tool = "get_department_organization"
    label, _, description = chatbot.tools._RETRIEVAL[tool]
    data = rm.DepartmentOrganizationResult(
        rm.LookupStatus.FOUND, rm.DepartmentSummary(department.business_id, "Operations"),
        leader=rm.DepartmentLeader(candidate(ADA).summary, rm.EdgeEvidence(ADA, "LEADS", department)),
        projects=(rm.DepartmentProject(candidate(PROJECT).summary, rm.EdgeEvidence(department, "OWNS", PROJECT)),),
    )
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, tool, (label, Mock(return_value=data), description))

    def finish(_, result, __):
        refs = {row["collection"]: row["evidence_ref"] for row in result.payload["records"]}
        return terminal(citation=refs["projects"])

    chat = harness.chat([retrieve(department.business_id, name=tool), finish])
    output = chat.ask(f"{topic} for DEP-000001", unexpected_reply)
    assert_complete_evidence(output)
    assert "Platform" in output
    assert ("Operations" in output) == ("LEADS" in output) == (topic == "Organization")


def test_incomplete_department_at_request_limit_does_not_report_false_cutoff(harness, monkeypatch):
    dept_id = "DEP-000001"
    tool = "get_department_organization"
    label, _, description = chatbot.tools._RETRIEVAL[tool]
    operation = Mock(return_value=rm.DepartmentOrganizationResult(
        rm.LookupStatus.FOUND, rm.DepartmentSummary(dept_id, "Operations"), projects_truncated=True,
    ))
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, tool, (label, operation, description))

    def finish(declarations, result, _):
        assert "Current mode is excerpts" in declarations[0].description
        return terminal(result=result, excerpts=True)

    chat = harness.chat([retrieve(dept_id, name=tool), finish], max_requests=2)
    output = chat.ask("Explain DEP-000001", unexpected_reply)
    assert output.startswith("Partial answer\n") and "budget prevented" not in output
    operation.assert_called_once_with(harness, dept_id)


@pytest.mark.parametrize("request_limit", [2, 4])
def test_subject_level_work_keeps_other_unattempted_operations_viable(harness, request_limit):
    harness.operations[SKILLS].side_effect = None
    harness.operations[SKILLS].return_value = rm.EmployeeSkillsResult(
        rm.LookupStatus.FOUND, candidate(ADA).summary, rejected_collections=frozenset({"skills"}),
    )

    def proceed_or_finish(declarations, result, _):
        assert "Current mode is excerpts" in declarations[-1].description
        if request_limit == 2:
            return terminal(result=result, excerpts=True)
        assert result.payload == {"status": "duplicate_retrieval"}
        assert PROJECTS in {tool.name for tool in declarations}
        return retrieve(ADA.business_id, name=PROJECTS, call_id="alternate")

    script = [retrieve(ADA.business_id)]
    if request_limit == 4:
        script.append(retrieve(ADA.business_id, call_id="duplicate"))
    script += [proceed_or_finish, lambda _, result, __: terminal(result=result, excerpts=True)]
    chat = harness.chat(script, max_requests=request_limit)
    output = chat.ask("Explain EMP-000001", unexpected_reply)
    assert output.startswith("Partial answer\n")
    assert ("request budget prevented" in output) == (request_limit == 2)
    assert harness.operations[PROJECTS].call_count == (request_limit == 4)


def test_cached_group_member_still_needs_fresh_verification_when_explicit_target_competes(
    harness, monkeypatch, observed_questions,
):
    monkeypatch.setattr(chatbot, "MAX_RESOLUTIONS", 2)
    staff_project(harness, KATHERINE)

    def finish(declarations, result, _):
        assert "Current mode is excerpts" in declarations[0].description
        with harness.session() as session:
            chat._resolve(observed_questions[0], session, "Employee", KATHERINE.business_id, match_by="id")
        return terminal(result=result, excerpts=True)

    chat = harness.chat([retrieve(PROJECT.business_id, name=STAFFING), finish], max_requests=2)
    output = chat.ask('Staffing and skills for PRJ-000001 and projects for employee "Ada Ng"', unexpected_reply)
    assert output.startswith("Partial answer\n")
    assert output.endswith("The resolver budget prevented completing the question.")
    harness.operations[PROJECTS].assert_not_called()
    harness.operations[SKILLS].assert_not_called()


@pytest.mark.parametrize("route", ["cached", "department", "unrelated_cache"])
def test_duplicate_continuation_with_exhausted_resolver_budget(harness, monkeypatch, route):
    department_tool = "get_department_organization"
    department = "DEP-000001"
    operation = Mock(return_value=rm.DepartmentOrganizationResult(
        rm.LookupStatus.FOUND, rm.DepartmentSummary(department, "Operations"),
    ))
    label, _, description = chatbot.tools._RETRIEVAL[department_tool]
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, department_tool, (label, operation, description))
    resolver_cap = 1 if route == "department" else 2
    monkeypatch.setattr(chatbot, "MAX_RESOLUTIONS", resolver_cap)

    # Seed the cache through the real budgeted resolver so the branch is isolated from intent inference.
    exchange = chatbot.Chat._exchange

    def with_cached_resolution(chat, question, revision, reply):
        if route != "department":
            cached = GRACE if route == "cached" else KATHERINE
            with harness.session() as session:
                chat._resolve(question, session, cached.label, cached.business_id, match_by="id")
        return exchange(chat, question, revision, reply)

    monkeypatch.setattr(chatbot.Chat, "_exchange", with_cached_resolution)
    second = retrieve(department, name=department_tool, call_id="second") if route == "department" else (
        retrieve(GRACE.business_id, call_id="second")
    )

    def continue_or_finish(declarations, result, _):
        assert harness.resolve.call_count == resolver_cap
        assert result.payload == {"status": "duplicate_retrieval"}
        if route == "unrelated_cache":
            assert [tool.name for tool in declarations] == ["submit_answer"]
            return terminal(result=harness.exchanges[0].steps[1][1], excerpts=True)
        assert second.name in {tool.name for tool in declarations}
        return second

    def finish(declarations, result, _):
        assert harness.resolve.call_count == resolver_cap
        assert "Current mode is normal" in declarations[0].description
        return terminal(result=result)

    chat = harness.chat([retrieve(ADA.business_id), retrieve(ADA.business_id, call_id="duplicate"),
                         continue_or_finish, finish], max_requests=4)
    output = chat.ask(f"Compare {ADA.business_id} and {second.arguments['reference']}", unexpected_reply)
    if route == "unrelated_cache":
        assert output.startswith("Partial answer\n")
    else:
        assert_complete_evidence(output)
    assert harness.resolve.call_count == resolver_cap
    assert harness.operations[SKILLS].call_count == (2 if route == "cached" else 1)
    assert operation.call_count == (1 if route == "department" else 0)


def test_cached_corrected_id_cannot_bypass_required_fresh_resolution(harness, monkeypatch):
    harness.resolve.side_effect = [rm.EntityResolutionResult(FOUND, (candidate(ADA),)),
                                   rm.EntityResolutionResult(rm.EntityResolutionStatus.SEARCH_LIMIT),
                                   rm.EntityResolutionResult(FOUND, (candidate(GRACE),))]
    exchange = chatbot.Chat._exchange

    def at_resolver_cap(chat, question, revision, reply):
        if revision.correction is not None:
            with harness.session() as session:
                chat._resolve(question, session, GRACE.label, GRACE.business_id, match_by="id")
            monkeypatch.setattr(chatbot, "MAX_RESOLUTIONS", question.resolutions)
        return exchange(chat, question, revision, reply)

    monkeypatch.setattr(chatbot.Chat, "_exchange", at_resolver_cap)
    chat = harness.chat([
        retrieve("ADA NG", kind="full_name"), retrieve("Ada Ng", name=PROJECTS, kind="full_name", call_id="projects"),
    ], [retrieve(GRACE.business_id, name=PROJECTS)])
    with pytest.raises(chatbot.ChatError, match="work budget"):
        chat.ask('Skills for employee "ADA NG" and projects for employee "Ada Ng"?', harness.reply(GRACE.business_id))
    assert len(harness.exchanges) == 2 and harness.resolve.call_count == 3
    harness.operations[PROJECTS].assert_not_called()


@pytest.mark.parametrize("verified", [True, False])
def test_name_aliases_require_verification_for_coverage_and_focus(harness, verified):
    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[0].description
        return terminal(result=result)

    proposal = retrieve("Ada Ng", kind="full_name") if verified else retrieve(ADA.business_id)
    chat = harness.chat([proposal, finish], max_requests=2)
    question = 'Skills of employee "Ada Ng" (employee "ADA NG", EMP-000001)?'
    assert_complete_evidence(chat.ask(question, unexpected_reply))
    assert chat.focus == (ADA,)
    assert harness.resolve.call_count == (1 if verified else 2)


def test_disagreeing_verified_name_aliases_do_not_collapse_to_one_subject():
    question = chatbot._Question(60, local_context())
    for name, identity in (("Ada Ng", ADA), ("ADA NG", GRACE)):
        question.confirmed_names[chatbot._Target("Employee", "full_name", name)] = chatbot._Target(
            "Employee", "id", identity.business_id,
        )
    target = chatbot._Target("Employee", "full_name", "Ada Ng")
    assert chatbot._subject(question, target) == target


def test_cache_hint_does_not_authorize_an_exact_id_or_cover_a_named_subject(harness):
    question = chatbot._Question(60, local_context())
    target = chatbot._Target("Employee", "full_name", "Ada Ng")
    question.cache[target] = rm.EntityResolutionResult(FOUND, (candidate(ADA),))
    question.required = (chatbot._Work(target, SKILLS),)
    chat = harness.chat()
    intent = chatbot.tools.retrieval_target(retrieve(ADA.business_id))

    assert chatbot._subject(question, target) == target
    with pytest.raises(chatbot.ChatError, match="not authorized"):
        chat._authorize(question, intent, (target,), 'Skills of employee "Ada Ng"?')
    harness.operations[SKILLS].assert_not_called()


@pytest.mark.parametrize("failure", ["database", "late", "semantic"])
def test_failed_named_read_does_not_commit_binding(harness, observed_questions, monkeypatch, failure):
    operation = harness.operations[SKILLS]
    original = operation.side_effect

    def attempt(*args):
        if failure == "database":
            raise chatbot.graph.RetrievalError("Simulated failure")
        if failure == "late":
            harness.now = 60.0
        return original(*args)

    operation.side_effect = attempt
    if failure == "semantic":
        monkeypatch.setattr(chatbot, "prepare_evidence", Mock(side_effect=chatbot.EvidenceProjectionError("Invalid")))
    chat = harness.chat([retrieve("Ada Ng", kind="full_name")])
    with pytest.raises(chatbot.ChatError):
        chat.ask('Skills of employee "Ada Ng"?', unexpected_reply)

    question, = observed_questions
    assert question.reads == {(SKILLS, ADA)}
    assert not question.cache and not question.confirmed_names and not question.roots
    assert not question.completed and not question.delivered and not question.origins
    assert not question.ledger.has_delivered_evidence


def test_completed_read_cannot_cover_work_or_publish_references_before_delivery(harness, observed_questions):
    def finish(_, result, __):
        question, = observed_questions
        assert "read" in question.completed
        assert chatbot._uncovered_work(question, question.delivered) == question.required
        assert not question.origins
        assert not question.ledger.has_delivered_evidence
        return terminal(result=result)

    chat = harness.chat([retrieve(ADA.business_id), finish])
    assert chat.ask("Skills of EMP-000001?", unexpected_reply)
    question, = observed_questions
    assert not chatbot._uncovered_work(question, question.delivered)
    assert question.origins


def test_dependent_delivered_reference_and_cited_primary_with_multiple_people(harness):
    people = [candidate(identity).summary for identity in (ADA, GRACE)]
    assignments = tuple(rm.ProjectAssignment(
        person, "Engineer", 50, None, None,
        rm.EdgeEvidence(rm.EntityIdentity("Employee", person.employee_id), "WORKS_ON", PROJECT),
    ) for person in people)
    harness.operations[STAFFING].side_effect = None
    harness.operations[STAFFING].return_value = rm.ProjectStaffingResult(
        rm.LookupStatus.FOUND, candidate(PROJECT).summary, assignments=assignments,
    )

    def next_call(_, result, __):
        employee = result.payload["records"][1]["fact"]["edge"]["source"]["entity_ref"]
        return retrieve(employee, kind="entity_ref", call_id="dependent")

    def finish(_, result, __):
        first = harness.exchanges[0].steps[1][1]
        final = terminal(result=first, excerpts=True)
        final.arguments["excerpt_refs"].append(result.payload["records"][0]["evidence_ref"])
        return final

    chat = harness.chat([retrieve(PROJECT.business_id, name=STAFFING), next_call, finish])
    assert chat.ask("Who works on PRJ-000001, and what skills are recorded?", unexpected_reply).startswith(
        "Partial answer\n"
    )
    assert chat.focus == (PROJECT,)
    assert harness.operations[SKILLS].call_args.args[1] == ADA.business_id


@pytest.mark.parametrize(("parent", "members", "reads", "truncated", "normal"), [
    (CONTEXT, (), 0, False, False),
    (STAFFING, (), 0, False, True),
    (STAFFING, (ADA,), 0, False, False),
    (STAFFING, (ADA,), 1, False, True),
    (STAFFING, (ADA, ADA), 1, False, True),
    (STAFFING, (ADA,), 1, True, False),
    (STAFFING, (ADA, GRACE), 2, False, True),
    (STAFFING, (ADA, GRACE, KATHERINE), 2, False, False),
    ("get_direct_reports", (ADA,), 0, False, False),
    ("get_direct_reports", (ADA,), 1, False, True),
])
def test_group_coverage_requires_membership_and_all_member_skills(
    harness, monkeypatch, parent, members, reads, truncated, normal,
):
    reports = parent == "get_direct_reports"
    anchor = KATHERINE if reports else PROJECT
    collection = "reports" if reports else "assignments"
    if reports:
        label, _, description = chatbot.tools._RETRIEVAL[parent]
        result = rm.DirectReportsResult(
            rm.LookupStatus.FOUND, candidate(anchor).summary,
            tuple(rm.DirectReport(candidate(member).summary, rm.EdgeEvidence(member, "REPORTS_TO", anchor))
                  for member in members),
        )
        monkeypatch.setitem(chatbot.tools._RETRIEVAL, parent, (label, Mock(return_value=result), description))
    else:
        staff_project(harness, *members)
        operation = harness.operations[STAFFING]
        operation.return_value = replace(operation.return_value, truncated=truncated)

    def next_member(index):
        def propose(declarations, result, _):
            assert "Current mode is excerpts" in declarations[-1].description
            assert {tool.name for tool in declarations} == {parent, SKILLS, "submit_answer"}
            staff = harness.exchanges[0].steps[1][1]
            edges = [row["fact"]["edge"] for row in staff.payload["records"] if row["collection"] == collection]
            return retrieve(edges[index]["source"]["entity_ref"], kind="entity_ref", call_id=f"member-{index}")
        return propose

    def finish(declarations, result, _):
        assert f"Current mode is {'normal' if normal else 'excerpts'}" in declarations[-1].description
        original = harness.exchanges[0].steps[1][1]
        row = next((row for row in original.payload["records"] if row["collection"] == collection), None)
        return terminal(citation=row["evidence_ref"], excerpts=not normal) if row else terminal(
            result=original, excerpts=not normal,
        )

    chat = harness.chat([retrieve(anchor.business_id, name=parent), *(next_member(i) for i in range(reads)), finish])
    question = ("Who reports to EMP-000003, and what skills are recorded?" if reports else
                "Who works on PRJ-000001, and what skills are recorded?")
    if parent == CONTEXT:
        with pytest.raises(chatbot.ChatError, match="invalid tool exchange"):
            chat.ask(question, unexpected_reply)
        harness.operations[CONTEXT].assert_not_called()
        return
    output = chat.ask(question, harness.reply("1") if reports else unexpected_reply)
    first_tools = harness.exchanges[0].steps[0][0]
    assert {tool.name for tool in first_tools} == {parent, "submit_answer"}
    if normal:
        assert_complete_evidence(output)
    else:
        assert output.startswith("Partial answer\n")
    assert harness.operations[SKILLS].call_count == reads
    assert ("retrieval budget prevented" in output) == (len(members) > 2)


def test_group_parent_correction_retires_old_membership_and_keeps_new_group_outstanding(harness, observed_questions):
    staff_project(harness, ADA)
    replacement = rm.EntityIdentity("Project", "PRJ-000002")
    harness.operations[CONTEXT].side_effect = [
        rm.ProjectContextResult(rm.LookupStatus.NOT_FOUND),
        rm.ProjectContextResult(
            rm.LookupStatus.FOUND, candidate(replacement).summary,
            details=rm.ProjectDetails("Replacement", None, None, None),
            owner=complete_staffing(replacement, ADA).owner,
        ),
    ]

    def finish(declarations, result, _):
        assert "Current mode is excerpts" in declarations[0].description
        question = observed_questions[-1]
        old = harness.exchanges[0].steps[1][1].payload["records"][1]
        assert not question.ledger.has_citation(old["evidence_ref"])
        assert question.ledger.resolve_entity_ref(old["fact"]["edge"]["source"]["entity_ref"]) is None
        pending, = chatbot._uncovered_work(question, question.delivered | {result.call_id})
        assert pending.group_skills and chatbot._work_subject(question, pending) == replacement
        return terminal(result=result, excerpts=True)

    chat = harness.chat(
        [retrieve(PROJECT.business_id, name=STAFFING), retrieve(PROJECT.business_id, name=CONTEXT, call_id="failed")],
        [retrieve(replacement.business_id, name=CONTEXT), finish],
    )
    output = chat.ask("Staffing and skills and context for PRJ-000001", harness.reply(replacement.business_id))
    assert output.startswith("Partial answer")
    harness.operations[SKILLS].assert_not_called()


def test_fresh_id_correction_before_delivery_uses_original_call(harness):
    missing = rm.EntityResolutionResult(rm.EntityResolutionStatus.SEARCH_LIMIT)
    harness.resolve.side_effect = [missing, rm.EntityResolutionResult(FOUND, (candidate(GRACE),))]

    def finish(_, result, __):
        assert result.call_id == "read" and result.payload["target_corrected"]
        assert result.payload["records"][0]["fact"]["identity"]["business_id"] == GRACE.business_id
        return terminal(result=result)

    chat = harness.chat([retrieve("Ada Ng", kind="full_name"), finish])
    assert chat.ask("Skills for Ada Ng?", harness.reply(GRACE.business_id))
    assert chat.focus == (GRACE,)
    assert len(harness.exchanges) == 1


@pytest.mark.parametrize("expected", [GRACE, ADA])
def test_same_label_dependent_read_requires_operation_target_confirmation(harness, monkeypatch, expected):
    name = "get_direct_reports"
    _, _, description = chatbot.tools._RETRIEVAL[name]
    report = rm.DirectReport(candidate(GRACE).summary, rm.EdgeEvidence(GRACE, "REPORTS_TO", ADA))
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, name, ("Employee", lambda *a: rm.DirectReportsResult(
        rm.LookupStatus.FOUND, candidate(ADA).summary, (report,),
    ), description))

    def follow_report(_, result, __):
        reference = result.payload["records"][1]["fact"]["edge"]["source"]["entity_ref"]
        return retrieve(reference, kind="entity_ref", call_id="dependent")

    def finish(_, result, __):
        final = terminal(result=result)
        edge = harness.exchanges[0].steps[1][1].payload["records"][1]["evidence_ref"]
        final.arguments["statements"][0]["evidence_refs"].append(edge)
        return final

    chat = harness.chat([retrieve(ADA.business_id, name=name), follow_report, finish])

    def choose(prompt):
        harness.operations[SKILLS].assert_not_called()
        assert harness.resolve.call_count == 1 and not harness.session_open
        excluded = ADA if expected == GRACE else GRACE
        assert expected.business_id in prompt and excluded.business_id not in prompt
        return "1"

    question = ("Who reports to EMP-000001, and what skills do they have?" if expected == GRACE else
                "List EMP-000001's direct reports and show EMP-000001's skills.")
    assert chat.ask(question, choose)
    harness.operations[SKILLS].assert_called_once_with(harness, expected.business_id)
    assert chat.focus == (ADA, GRACE)


@pytest.mark.parametrize("submission", ["abstain", "excerpt", "prose"])
def test_exhausted_resolver_budget_finalizes_without_prompt_or_another_read(harness, monkeypatch, submission):
    monkeypatch.setattr(chatbot, "MAX_RETRIEVALS", 2)
    monkeypatch.setattr(chatbot, "MAX_RESOLUTIONS", 2)
    harness.resolve.side_effect = [rm.EntityResolutionResult(FOUND, (candidate(PROJECT),)),
                                   rm.EntityResolutionResult(rm.EntityResolutionStatus.SEARCH_LIMIT)]
    def finalize(declarations, result, _):
        assert [item.name for item in declarations] == ["submit_answer"]
        assert "Current mode is excerpts" in declarations[0].description
        assert result.payload == {"status": "work_limit"}
        if submission == "abstain":
            return terminal()
        delivered = harness.exchanges[0].steps[1][1]
        return terminal(result=delivered, excerpts=submission == "excerpt")

    chat = harness.chat([
        retrieve(PROJECT.business_id, name=CONTEXT), retrieve("Ada Ng", kind="full_name", call_id="name"),
        finalize,
    ])
    question = "Explain PRJ-000001 and Ada Ng's skills"
    if submission == "prose":
        with pytest.raises(chatbot.ChatError, match="validated evidence"):
            chat.ask(question, unexpected_reply)
    else:
        output = chat.ask(question, unexpected_reply)
        if submission == "abstain":
            assert output.startswith("The available evidence")
        else:
            assert output.startswith("Partial answer\n")
            assert output.endswith("The resolver budget prevented completing the question.")
    assert harness.resolve.call_count == 2
    declaration, status, _ = harness.exchanges[0].steps[-1]
    assert [item.name for item in declaration] == ["submit_answer"]
    assert status.payload == {"status": "work_limit"}
    harness.operations[SKILLS].assert_not_called()


@pytest.mark.parametrize("outcome", ["verified", "missing_id", "oversized_id", "short_budget"])
def test_selected_uncached_typed_name_requires_a_fresh_exact_id_check(harness, monkeypatch, outcome):
    if outcome == "short_budget":
        monkeypatch.setattr(chatbot, "MAX_RESOLUTIONS", 2)
    harness.operations[STAFFING].side_effect = None
    harness.operations[STAFFING].return_value = complete_staffing(PROJECT, ADA)
    named_target = rm.EntityIdentity("Employee", "é" * 1025) if outcome == "oversized_id" else GRACE
    matches = [rm.EntityResolutionResult(FOUND, (candidate(PROJECT),)),
               rm.EntityResolutionResult(FOUND, (candidate(named_target),)),
               (rm.EntityResolutionResult(rm.EntityResolutionStatus.NOT_FOUND) if outcome == "missing_id"
                else rm.EntityResolutionResult(FOUND, (candidate(GRACE),)))]
    harness.resolve.side_effect = matches

    def related(_, result, __):
        row = next(row for row in result.payload["records"] if row["collection"] == "assignments")
        reference = row["fact"]["edge"]["source"]["entity_ref"]
        return retrieve(reference, kind="entity_ref", call_id="skills")

    def finish(declarations, result, _):
        if outcome == "short_budget":
            assert [item.name for item in declarations] == ["submit_answer"]
            assert result.payload == {"status": "work_limit"}
            return terminal()
        return terminal(result=result)

    chat = harness.chat([retrieve(PROJECT.business_id, name=STAFFING), related, finish])
    question = 'Staffing of PRJ-000001 and skills of employee "Grace Hopper"?'
    if outcome == "missing_id":
        with pytest.raises(chatbot.ChatError, match="selected target could not be verified"):
            chat.ask(question, harness.reply("1"))
    elif outcome == "oversized_id":
        with pytest.raises(chatbot.ChatError, match="selected target ID exceeds"):
            chat.ask(question, harness.reply("1"))
    else:
        assert chat.ask(question, harness.reply("1"))
    references = [(call.args[2], call.kwargs["match_by"]) for call in harness.resolve.call_args_list]
    expected = [(PROJECT.business_id, "id")]
    if outcome != "short_budget":
        expected.append(("Grace Hopper", "full_name"))
    if outcome in ("verified", "missing_id"):
        expected.append((GRACE.business_id, "id"))
    assert references == expected
    assert harness.operations[SKILLS].call_count == (outcome == "verified")


def test_exact_id_correction_remains_authorized_for_another_tool(harness):
    harness.resolve.side_effect = [rm.EntityResolutionResult(rm.EntityResolutionStatus.NOT_FOUND),
                                   rm.EntityResolutionResult(FOUND, (candidate(GRACE),))]
    chat = harness.chat([
        retrieve(ADA.business_id), retrieve(GRACE.business_id, name=PROJECTS, call_id="projects"),
        lambda _, result, __: terminal(result=result),
    ])
    assert chat.ask("Skills and projects for EMP-000001?", harness.reply(GRACE.business_id))
    assert chat.focus == (GRACE,)
    assert harness.resolve.call_count == 2
    harness.operations[PROJECTS].assert_called_once_with(harness, GRACE.business_id)


@pytest.mark.parametrize("variant", ["ADA NG", "  Ada\tNg  ", "ADA\u00a0NG"])
def test_normalized_superseded_name_never_reopens_a_resolver_lookup(harness, variant):
    harness.resolve.side_effect = [rm.EntityResolutionResult(rm.EntityResolutionStatus.SEARCH_LIMIT),
                                   rm.EntityResolutionResult(FOUND, (candidate(GRACE),))]
    chat = harness.chat([retrieve("Ada Ng", kind="full_name"), retrieve(variant, kind="full_name", call_id="stale")])
    with pytest.raises(chatbot.ChatError, match="superseded.*confirmed target ID"):
        chat.ask('Skills of employee "Ada Ng"?', harness.reply(GRACE.business_id))
    assert len(harness.notes) == 1 and harness.resolve.call_count == 2
    harness.operations[SKILLS].assert_called_once_with(harness, GRACE.business_id)


def test_correction_removes_all_superseded_spellings_from_menu_coverage_and_focus(harness, monkeypatch):
    name = "get_direct_reports"
    label, _, description = chatbot.tools._RETRIEVAL[name]
    report = rm.DirectReport(candidate(KATHERINE).summary, rm.EdgeEvidence(KATHERINE, "REPORTS_TO", GRACE))
    reports = Mock(return_value=rm.DirectReportsResult(rm.LookupStatus.FOUND, candidate(GRACE).summary, (report,)))
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, name, (label, reports, description))
    harness.resolve.side_effect = [rm.EntityResolutionResult(rm.EntityResolutionStatus.SEARCH_LIMIT),
                                   rm.EntityResolutionResult(FOUND, (candidate(GRACE),)),
                                   rm.EntityResolutionResult(FOUND, (candidate(GRACE),))]

    def follow_report(_, result, __):
        reference = result.payload["records"][1]["fact"]["edge"]["source"]["entity_ref"]
        return retrieve(reference, kind="entity_ref", call_id="dependent")

    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[0].description
        return terminal(result=result)

    def reply(prompt):
        harness.notes.append(prompt)
        if len(harness.notes) == 1:
            return GRACE.business_id
        assert "Ada Ng" not in prompt and "ADA NG" not in prompt
        assert KATHERINE.business_id not in prompt and GRACE.business_id in prompt
        return "1"

    chat = harness.chat([retrieve("Ada Ng", name=name, kind="full_name"), follow_report, finish], max_requests=3)
    output = chat.ask('Show reports and skills for employee "Ada Ng" (employee "ADA NG")?', reply)
    assert_complete_evidence(output)
    assert "budget prevented" not in output
    assert "REPORTS_TO" in output
    assert chat.focus == (GRACE, KATHERINE)
    assert [entry.kwargs["match_by"] for entry in harness.resolve.call_args_list] == ["full_name", "id", "id"]
    reports.assert_called_once_with(harness, GRACE.business_id)
    harness.operations[SKILLS].assert_called_once_with(harness, GRACE.business_id)


def test_superseding_a_normalized_root_restarts_and_retires_its_variants(harness, monkeypatch):
    harness.resolve.side_effect = [rm.EntityResolutionResult(FOUND, (candidate(ADA),)),
                                   rm.EntityResolutionResult(rm.EntityResolutionStatus.SEARCH_LIMIT),
                                   rm.EntityResolutionResult(FOUND, (candidate(GRACE),))]
    authorize = chatbot.Chat._authorize

    def inspect(chat, question, target, explicit, text):
        if question.replacements:
            assert explicit == (chatbot._Target("Employee", "id", GRACE.business_id),)
            assert not question.delivered
            stale = chatbot.tools.TargetIntent(SKILLS, "Employee", "full_name", "ADA NG")
            with pytest.raises(chatbot.ChatError, match="superseded"):
                authorize(chat, question, stale, explicit, text)
        return authorize(chat, question, target, explicit, text)

    monkeypatch.setattr(chatbot.Chat, "_authorize", inspect)
    chat = harness.chat([
        retrieve("ADA NG", kind="full_name"), retrieve("Ada Ng", name=PROJECTS, kind="full_name", call_id="projects"),
    ], [retrieve(GRACE.business_id, name=PROJECTS), lambda _, result, __: terminal(result=result, excerpts=True)])
    output = chat.ask('Skills for employee "ADA NG" and projects for employee "Ada Ng"?', harness.reply(GRACE.business_id))
    assert output.startswith("Partial answer\n") and "request budget prevented" in output
    assert len(harness.exchanges) == 2 and chat.focus == (GRACE,)
    assert [entry.kwargs["match_by"] for entry in harness.resolve.call_args_list] == ["full_name", "full_name", "id"]


@pytest.mark.parametrize("first, first_tool, question", [
    (PROJECT, CONTEXT, "Explain PRJ-000001 and the skills of EMP-000001"),
    (KATHERINE, SKILLS, "Compare EMP-000003 and EMP-000001"),
])
def test_correction_can_keep_independently_authorized_evidence(harness, first, first_tool, question):
    harness.resolve.side_effect = [rm.EntityResolutionResult(FOUND, (candidate(first),)),
                                   rm.EntityResolutionResult(rm.EntityResolutionStatus.NOT_FOUND),
                                   rm.EntityResolutionResult(FOUND, (candidate(GRACE),))]

    def finish(_, result, __):
        valid = terminal(result=result)
        project = harness.exchanges[0].steps[1][1].payload["records"][0]["evidence_ref"]
        valid.arguments["statements"][0]["evidence_refs"].append(project)
        return valid

    chat = harness.chat([
        retrieve(first.business_id, name=first_tool), retrieve(ADA.business_id, call_id="skills"), finish,
    ])
    assert_complete_evidence(chat.ask(question, harness.reply(GRACE.business_id)))
    assert len(harness.exchanges) == 1
    assert harness.resolve.call_count == 3


def test_normalized_name_correction_keeps_independent_exact_id_evidence(harness):
    harness.resolve.side_effect = [rm.EntityResolutionResult(FOUND, (candidate(ADA),)),
                                   rm.EntityResolutionResult(rm.EntityResolutionStatus.SEARCH_LIMIT),
                                   rm.EntityResolutionResult(FOUND, (candidate(GRACE),))]

    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[-1].description
        answer = terminal(result=result)
        original = harness.exchanges[0].steps[1][1]
        answer.arguments["statements"][0]["evidence_refs"].append(original.payload["records"][0]["evidence_ref"])
        return answer

    chat = harness.chat([
        retrieve(ADA.business_id), retrieve("ADA NG", name=PROJECTS, kind="full_name", call_id="projects"), finish,
    ])
    output = chat.ask('Show skills for EMP-000001 and projects for employee "Ada Ng"', harness.reply(GRACE.business_id))
    assert_complete_evidence(output)
    assert len(harness.exchanges) == 1 and chat.remaining_requests == 17
    harness.operations[SKILLS].assert_called_once_with(harness, ADA.business_id)
    harness.operations[PROJECTS].assert_called_once_with(harness, GRACE.business_id)
    assert [entry.kwargs["match_by"] for entry in harness.resolve.call_args_list] == ["id", "full_name", "id"]


@pytest.mark.parametrize("resolution, selected, stale_citation", [
    (rm.EntityResolutionStatus.AMBIGUOUS, ADA, False),
    (rm.EntityResolutionStatus.AMBIGUOUS, GRACE, False),
    (rm.EntityResolutionStatus.AMBIGUOUS, GRACE, True),
    (FOUND, GRACE, False),
])
def test_binding_change_retires_dependent_citations_regardless_of_resolution_status(
    harness, monkeypatch, resolution, selected, stale_citation,
):
    candidates = (candidate(GRACE),) if resolution == FOUND else (candidate(ADA), candidate(GRACE))
    harness.resolve.side_effect = [rm.EntityResolutionResult(FOUND, (candidate(ADA),)),
                                   rm.EntityResolutionResult(resolution, candidates),
                                   rm.EntityResolutionResult(FOUND, (candidate(selected),))]
    authorize = chatbot.Chat._authorize

    def inspect(chat, question, target, explicit, text):
        if question.replacements:
            old_row = harness.exchanges[0].steps[1][1].payload["records"][0]
            assert not question.ledger.has_citation(old_row["evidence_ref"])
            assert question.ledger.resolve_entity_ref(old_row["fact"]["identity"]["entity_ref"]) is None
            assert explicit == (chatbot._Target("Employee", "id", GRACE.business_id),)
        return authorize(chat, question, target, explicit, text)

    def finish(declarations, result, _):
        old = harness.exchanges[0].steps[1][1].payload["records"][0]["evidence_ref"]
        assert f"Current mode is {'normal' if selected == ADA else 'excerpts'}" in declarations[-1].description
        if stale_citation:
            return terminal(citation=old, excerpts=True)
        answer = terminal(result=result, excerpts=selected != ADA)
        if selected == ADA:
            answer.arguments["statements"][0]["evidence_refs"].append(old)
        return answer

    def reply(prompt):
        assert not harness.session_open
        harness.operations[PROJECTS].assert_not_called()
        assert selected.business_id in prompt
        return "1" if len(candidates) == 1 or selected == ADA else "2"

    monkeypatch.setattr(chatbot.Chat, "_authorize", inspect)
    scripts = [[retrieve("ADA NG", kind="full_name"),
                retrieve("Ada Ng", name=PROJECTS, kind="full_name", call_id="projects")]]
    if selected == ADA:
        scripts[0].append(finish)
    else:
        scripts.append([retrieve(GRACE.business_id, name=PROJECTS), finish])
    chat = harness.chat(*scripts)
    question = 'Skills for employee "ADA NG" and projects for employee "Ada Ng"?'
    if stale_citation:
        with pytest.raises(chatbot.ChatError, match="validated evidence"):
            chat.ask(question, reply)
    else:
        output = chat.ask(question, reply)
        if selected == ADA:
            assert_complete_evidence(output)
        else:
            assert output.startswith("Partial answer\n")
        assert chat.focus == (selected,)
    assert len(harness.exchanges) == len(scripts)
    assert chat.remaining_requests == (17 if selected == ADA else 16)
    assert [entry.kwargs["match_by"] for entry in harness.resolve.call_args_list] == ["full_name", "full_name", "id"]
    harness.operations[SKILLS].assert_called_once_with(harness, ADA.business_id)
    harness.operations[PROJECTS].assert_called_once_with(harness, selected.business_id)


def test_selecting_a_changed_explicit_name_in_a_conflict_menu_restarts_before_retrieval(harness, monkeypatch):
    name = "get_direct_reports"
    label, _, description = chatbot.tools._RETRIEVAL[name]
    report = rm.DirectReport(candidate(KATHERINE).summary, rm.EdgeEvidence(KATHERINE, "REPORTS_TO", ADA))
    reports = Mock(return_value=rm.DirectReportsResult(rm.LookupStatus.FOUND, candidate(ADA).summary, (report,)))
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, name, (label, reports, description))
    harness.resolve.side_effect = [rm.EntityResolutionResult(FOUND, (candidate(ADA),)),
                                   rm.EntityResolutionResult(FOUND, (candidate(GRACE),)),
                                   rm.EntityResolutionResult(FOUND, (candidate(GRACE),))]

    def follow_report(_, result, __):
        reference = result.payload["records"][1]["fact"]["edge"]["source"]["entity_ref"]
        return retrieve(reference, kind="entity_ref", call_id="skills")

    def choose(prompt):
        if "Replace EMP-000001" in prompt:
            assert GRACE.business_id in prompt
            return "1"
        assert "Employee Ada Ng" in prompt and KATHERINE.business_id not in prompt
        return "1"

    def corrected(declarations, result, _):
        assert result is None
        assert [tool.name for tool in declarations if tool.name != "submit_answer"] == [SKILLS]
        harness.operations[SKILLS].assert_not_called()
        return retrieve(GRACE.business_id)

    chat = harness.chat([retrieve("ADA NG", name=name, kind="full_name"), follow_report],
                        [corrected, lambda _, result, __: terminal(result=result, excerpts=True)])
    output = chat.ask('Skills for employee "Ada Ng" and reports for employee "ADA NG"?', choose)
    assert output.startswith("Partial answer\n")
    assert len(harness.exchanges) == 2 and chat.focus == (GRACE,)
    assert [entry.kwargs["match_by"] for entry in harness.resolve.call_args_list] == ["full_name", "full_name", "id"]
    harness.operations[SKILLS].assert_called_once_with(harness, GRACE.business_id)


def test_failed_fresh_recheck_after_binding_restart_never_retrieves_the_replacement(harness, monkeypatch):
    monkeypatch.setattr(chatbot, "MAX_RESOLUTIONS", 3)
    harness.resolve.side_effect = [rm.EntityResolutionResult(FOUND, (candidate(ADA),)),
                                   rm.EntityResolutionResult(rm.EntityResolutionStatus.AMBIGUOUS,
                                                             (candidate(ADA), candidate(GRACE))),
                                   rm.EntityResolutionResult(rm.EntityResolutionStatus.NOT_FOUND)]
    chat = harness.chat([
        retrieve("ADA NG", kind="full_name"), retrieve("Ada Ng", name=PROJECTS, kind="full_name", call_id="projects"),
    ], [retrieve(GRACE.business_id, name=PROJECTS)])
    with pytest.raises(chatbot.ChatError, match="work budget"):
        chat.ask('Skills for employee "ADA NG" and projects for employee "Ada Ng"?', harness.reply("2"))
    assert len(harness.exchanges) == 2 and harness.resolve.call_count == 3
    assert len(harness.notes) == 1 and chat.remaining_requests == 17
    harness.operations[PROJECTS].assert_not_called()


@pytest.mark.parametrize("bad_call, diagnostic", [
    (retrieve(PROJECT.business_id, name=CONTEXT), "invalid tool exchange"),
    (retrieve(ADA.business_id), "did not match the confirmed correction"),
])
def test_restart_rejects_a_different_tool_or_target(harness, bad_call, diagnostic):
    harness.resolve.side_effect = [rm.EntityResolutionResult(FOUND, (candidate(PROJECT),)),
                                   rm.EntityResolutionResult(rm.EntityResolutionStatus.INDETERMINATE)]
    chat = harness.chat([
        retrieve(PROJECT.business_id, name=CONTEXT), retrieve("Ada Ng", kind="full_name", call_id="name"),
    ], [bad_call])
    with pytest.raises(chatbot.ChatError, match=diagnostic):
        chat.ask("Explain PRJ-000001 and Ada Ng's skills", harness.reply(GRACE.business_id))
    assert len(harness.exchanges) == 2
    assert harness.resolve.call_count == 2
    harness.operations[CONTEXT].assert_called_once()
    harness.operations[SKILLS].assert_not_called()


def test_restart_rechecks_corrected_identity_even_if_previously_cached(harness):
    harness.resolve.side_effect = [rm.EntityResolutionResult(FOUND, (candidate(GRACE),)),
                                   rm.EntityResolutionResult(rm.EntityResolutionStatus.INDETERMINATE),
                                   rm.EntityResolutionResult(FOUND, (candidate(GRACE),))]
    chat = harness.chat([
        retrieve(GRACE.business_id, name=PROJECTS), retrieve("Ada Ng", kind="full_name", call_id="name"),
    ], [retrieve(GRACE.business_id), lambda _, result, __: terminal(result=result, excerpts=True)])
    output = chat.ask("Projects of EMP-000002 and skills for Ada Ng?", harness.reply(GRACE.business_id))
    assert output.startswith("Partial answer\n")
    assert harness.resolve.call_count == 3
    assert harness.resolve.call_args.args[2] == GRACE.business_id
    assert harness.resolve.call_args.kwargs == {"match_by": "id"}


def test_correction_restarts_when_a_delivered_read_used_the_replaced_root(harness):
    harness.operations[PROJECTS].side_effect = [rm.EmployeeProjectsResult(rm.LookupStatus.NOT_FOUND),
                                               rm.EmployeeProjectsResult(rm.LookupStatus.FOUND, candidate(GRACE).summary)]

    def finish(declarations, result, _):
        assert "Current mode is excerpts" in declarations[0].description
        old = harness.exchanges[0].steps[1][1].payload["records"][0]["evidence_ref"]
        assert old != result.payload["records"][0]["evidence_ref"]
        return terminal(result=result, excerpts=True)

    chat = harness.chat([
        retrieve(ADA.business_id), retrieve(ADA.business_id, name=PROJECTS, call_id="missing"),
    ], [retrieve(GRACE.business_id, name=PROJECTS), finish])
    output = chat.ask("Skills and projects for EMP-000001?", harness.reply(GRACE.business_id))
    assert output.startswith("Partial answer\n")
    assert len(harness.exchanges) == 2 and chat.remaining_requests == 16
    assert [entry.args[1] for entry in harness.operations[PROJECTS].call_args_list] == [ADA.business_id, GRACE.business_id]


@pytest.mark.parametrize("propose_former", [False, True])
def test_employee_correction_updates_same_exchange_authorization_and_deduplication(
    harness, observed_questions, propose_former,
):
    harness.operations[SKILLS].side_effect = [
        rm.EmployeeSkillsResult(rm.LookupStatus.NOT_FOUND),
        rm.EmployeeSkillsResult(rm.LookupStatus.FOUND, candidate(GRACE).summary),
    ]

    def propose_again(_, result, __):
        assert result.payload["target_corrected"]
        return retrieve((ADA if propose_former else GRACE).business_id, call_id="again")

    def continue_to_project(declarations, result, _):
        assert result.payload == {"status": "duplicate_retrieval"}
        assert CONTEXT in {tool.name for tool in declarations}
        assert "Current mode is excerpts" in declarations[-1].description
        return retrieve(PROJECT.business_id, name=CONTEXT, call_id="project")

    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[0].description
        return terminal(result=result)

    chat = harness.chat([retrieve(ADA.business_id), propose_again, continue_to_project, finish])
    chat.focus = (ADA,)
    if propose_former:
        with pytest.raises(chatbot.ChatError, match="not authorized"):
            chat.ask(MIXED_QUESTION, harness.reply(GRACE.business_id))
        harness.operations[CONTEXT].assert_not_called()
    else:
        assert_complete_evidence(chat.ask(MIXED_QUESTION, harness.reply(GRACE.business_id)))
        harness.operations[CONTEXT].assert_called_once()
    question, = observed_questions
    grace_root = chatbot._Target("Employee", "id", GRACE.business_id)
    assert question.bound_employee == grace_root
    assert question.completed["read"].authorization == chatbot._Authorization(root=grace_root)
    assert GRACE in {chatbot._work_subject(question, work) for work in question.required}
    assert [call.args[1] for call in harness.operations[SKILLS].call_args_list] == [ADA.business_id, GRACE.business_id]
    expected_resolutions = [ADA.business_id, GRACE.business_id]
    if not propose_former:
        expected_resolutions.append(PROJECT.business_id)
    assert [call.args[2] for call in harness.resolve.call_args_list] == expected_resolutions


@pytest.mark.parametrize("corrected_tool", [SKILLS, PROJECTS])
def test_employee_correction_restart_commits_verified_root_and_retires_dependent_evidence(
    harness, observed_questions, corrected_tool,
):
    first_tool = PROJECTS if corrected_tool == SKILLS else SKILLS
    result_type = rm.EmployeeSkillsResult if corrected_tool == SKILLS else rm.EmployeeProjectsResult
    harness.operations[corrected_tool].side_effect = [
        result_type(rm.LookupStatus.NOT_FOUND), result_type(rm.LookupStatus.FOUND, candidate(GRACE).summary),
    ]
    ada_root = chatbot._Target("Employee", "id", ADA.business_id)
    grace_root = chatbot._Target("Employee", "id", GRACE.business_id)

    def miss(_, result, __):
        nonlocal old_record, spent, deadline
        old_record = result.payload["records"][0]
        question = observed_questions[0]
        spent, deadline = question.ledger.spent_bytes, question.deadline
        with harness.session() as session:
            chat._resolve(question, session, "Employee", GRACE.business_id, match_by="id")
        return retrieve(ADA.business_id, name=corrected_tool, call_id="missing")

    def resume(declarations, result, _):
        assert result is None
        assert {tool.name for tool in declarations} == {corrected_tool, "submit_answer"}
        question = observed_questions[-1]
        assert question is observed_questions[0]
        assert question.bound_employee == ada_root and question.replacements == {}
        assert not question.ledger.has_citation(old_record["evidence_ref"])
        assert question.ledger.resolve_entity_ref(old_record["fact"]["identity"]["entity_ref"]) is None
        assert question.ledger.spent_bytes == spent and question.deadline == deadline
        assert question.reads == {(first_tool, ADA), (corrected_tool, ADA)}
        assert grace_root not in question.cache and question.resolutions == 2
        return retrieve(GRACE.business_id, name=corrected_tool, call_id="replacement")

    def finish(declarations, result, _):
        assert [tool.name for tool in declarations] == ["submit_answer"]
        assert "Current mode is excerpts" in declarations[0].description
        question = observed_questions[-1]
        assert question.bound_employee == grace_root
        assert question.completed["replacement"].authorization == chatbot._Authorization(root=grace_root)
        assert GRACE in {chatbot._work_subject(question, work) for work in question.required}
        stale = chatbot.tools.retrieval_target(retrieve(ADA.business_id))
        with pytest.raises(chatbot.ChatError, match="not authorized"):
            chat._authorize(question, stale, (grace_root,), MIXED_QUESTION)
        return terminal(result=result, excerpts=True)

    old_record = spent = deadline = None
    chat = harness.chat([retrieve(ADA.business_id, name=first_tool), miss], [resume, finish], max_requests=4)
    chat.focus = (ADA,)
    output = chat.ask("For the same employee, show skills and projects.", harness.reply(GRACE.business_id))
    assert output.startswith("Partial answer\n")
    assert chat.remaining_requests == 0
    assert [call.args[2] for call in harness.resolve.call_args_list] == [
        ADA.business_id, GRACE.business_id, GRACE.business_id,
    ]
    assert [call.args[1] for call in harness.operations[corrected_tool].call_args_list] == [
        ADA.business_id, GRACE.business_id,
    ]


@pytest.mark.parametrize("bad_proposal,diagnostic", [
    (retrieve(ADA.business_id), "did not match the confirmed correction"),
    (retrieve(GRACE.business_id, name=PROJECTS), "invalid tool exchange"),
])
def test_employee_correction_restart_rejects_wrong_target_or_operation(
    harness, observed_questions, bad_proposal, diagnostic,
):
    harness.operations[SKILLS].side_effect = None
    harness.operations[SKILLS].return_value = rm.EmployeeSkillsResult(rm.LookupStatus.NOT_FOUND)
    chat = harness.chat(
        [retrieve(ADA.business_id, name=PROJECTS), retrieve(ADA.business_id, call_id="missing")], [bad_proposal],
    )
    chat.focus = (ADA,)
    with pytest.raises(chatbot.ChatError, match=diagnostic):
        chat.ask("For the same employee, show skills and projects.", harness.reply(GRACE.business_id))
    harness.resolve.assert_called_once_with(harness, "Employee", ADA.business_id, match_by="id")
    harness.operations[SKILLS].assert_called_once_with(harness, ADA.business_id)
    assert observed_questions[-1].bound_employee.literal == ADA.business_id
    assert observed_questions[-1].replacements == {}


@pytest.mark.parametrize("path", ["same_exchange", "restart", "request_cutoff"])
def test_failed_employee_correction_never_authorizes_replacement(harness, monkeypatch, observed_questions, path):
    monkeypatch.setattr(chatbot, "MAX_RESOLUTIONS", 2)
    harness.resolve.side_effect = [
        rm.EntityResolutionResult(FOUND, (candidate(ADA),)),
        rm.EntityResolutionResult(rm.EntityResolutionStatus.NOT_FOUND),
    ]
    harness.operations[SKILLS].side_effect = None
    harness.operations[SKILLS].return_value = rm.EmployeeSkillsResult(rm.LookupStatus.NOT_FOUND)
    initial = [retrieve(ADA.business_id, call_id="missing")]
    scripts = [initial]
    if path != "same_exchange":
        initial.insert(0, retrieve(ADA.business_id, name=PROJECTS))
        scripts.append([retrieve(GRACE.business_id, call_id="replacement")])
    chat = harness.chat(*scripts, max_requests=3 if path == "request_cutoff" else 4)
    chat.focus = (ADA,)
    diagnostic = {
        "same_exchange": "could not be verified",
        "restart": "work budget",
        "request_cutoff": "insufficient request budget",
    }
    with pytest.raises(chatbot.ChatError, match=diagnostic[path]):
        chat.ask("For the same employee, show skills and projects.", harness.reply(GRACE.business_id))
    question = observed_questions[-1]
    assert question.bound_employee.literal == ADA.business_id and question.replacements == {}
    assert all(read.anchor != GRACE for read in question.completed.values())
    assert not question.ledger.has_delivered_evidence
    assert chat.focus == (ADA,)
    harness.operations[SKILLS].assert_called_once_with(harness, ADA.business_id)
    assert harness.resolve.call_count == (1 if path == "request_cutoff" else 2)


def test_clarification_after_failed_restart_replaces_the_committed_employee(harness, observed_questions):
    harness.resolve.side_effect = [
        rm.EntityResolutionResult(FOUND, (candidate(ADA),)),
        rm.EntityResolutionResult(rm.EntityResolutionStatus.NOT_FOUND),
        rm.EntityResolutionResult(FOUND, (candidate(KATHERINE),)),
    ]
    harness.operations[SKILLS].side_effect = [
        rm.EmployeeSkillsResult(rm.LookupStatus.NOT_FOUND),
        rm.EmployeeSkillsResult(rm.LookupStatus.FOUND, candidate(KATHERINE).summary),
    ]
    chat = harness.chat(
        [retrieve(ADA.business_id, name=PROJECTS), retrieve(ADA.business_id, call_id="missing")],
        [retrieve(GRACE.business_id, call_id="replacement"), lambda _, result, __: terminal(result=result, excerpts=True)],
    )
    chat.focus = (ADA,)

    def select(prompt):
        question = observed_questions[-1]
        assert question.bound_employee.literal == ADA.business_id and question.replacements == {}
        return harness.reply(KATHERINE.business_id if harness.notes else GRACE.business_id)(prompt)

    assert chat.ask("For the same employee, show skills and projects.", select).startswith("Partial answer\n")
    question = observed_questions[-1]
    ada_root = chatbot._Target("Employee", "id", ADA.business_id)
    katherine_root = chatbot._Target("Employee", "id", KATHERINE.business_id)
    assert question.bound_employee == katherine_root
    assert question.replacements == {ada_root: katherine_root}
    assert question.completed["replacement"].authorization == chatbot._Authorization(root=katherine_root)
    assert [call.args[1] for call in harness.operations[SKILLS].call_args_list] == [ADA.business_id, KATHERINE.business_id]


@pytest.mark.parametrize("correct_project", [False, True])
def test_employee_role_and_project_evidence_keep_independent_scope(harness, observed_questions, correct_project):
    replacement_project = rm.EntityIdentity("Project", "PRJ-000002")
    if correct_project:
        harness.operations[CONTEXT].side_effect = [
            rm.ProjectContextResult(rm.LookupStatus.NOT_FOUND),
            rm.ProjectContextResult(rm.LookupStatus.FOUND, candidate(replacement_project).summary),
        ]
    else:
        harness.operations[SKILLS].side_effect = [
            rm.EmployeeSkillsResult(rm.LookupStatus.NOT_FOUND),
            rm.EmployeeSkillsResult(rm.LookupStatus.FOUND, candidate(GRACE).summary),
        ]

    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[-1].description
        project = harness.exchanges[0].steps[1][1].payload["records"][0]["evidence_ref"]
        assert observed_questions[0].ledger.has_citation(project)
        answer = terminal(result=result)
        answer.arguments["statements"][0]["evidence_refs"].append(project)
        return answer

    chat = harness.chat([retrieve(PROJECT.business_id, name=CONTEXT), retrieve(ADA.business_id, call_id="skills"), finish])
    chat.focus = (ADA,)
    corrected = replacement_project if correct_project else GRACE
    assert_complete_evidence(chat.ask(MIXED_QUESTION, harness.reply(corrected.business_id)))
    question, = observed_questions
    assert question.bound_employee.literal == (ADA if correct_project else GRACE).business_id
    assert len(question.delivered) == 2


def test_indirect_provenance_follows_recorded_origins_and_leaves_independent_reads():
    first = chatbot._Target("Project", "id", PROJECT.business_id)
    independent = chatbot._Target("Employee", "id", GRACE.business_id)
    question = chatbot._Question(60, local_context())
    question.completed.update({
        "root": chatbot._CompletedRead(STAFFING, PROJECT, chatbot._Authorization(root=first)),
        "dependent": chatbot._CompletedRead(SKILLS, ADA, chatbot._Authorization(origins=frozenset({"root"}))),
        "indirect": chatbot._CompletedRead(PROJECTS, GRACE, chatbot._Authorization(origins=frozenset({"dependent"}))),
    })
    question.delivered.update(question.completed)
    assert chatbot._affected_results(question, chatbot._Authorization(root=first), first) == {
        "root", "dependent", "indirect",
    }
    # A separate authorization for the same identity does not inherit the dependency.
    question.completed["indirect"] = chatbot._CompletedRead(SKILLS, GRACE, chatbot._Authorization(root=independent))
    assert chatbot._affected_results(question, chatbot._Authorization(root=first), first) == {"root", "dependent"}


@pytest.mark.parametrize("repeated_before_use", [False, True])
def test_repeated_reference_tracks_all_delivered_origins_at_authorization(harness, monkeypatch, repeated_before_use):
    another_project = rm.EntityIdentity("Project", "PRJ-000002")
    harness.operations[STAFFING].side_effect = lambda _, identifier: complete_staffing(
        rm.EntityIdentity("Project", identifier), ADA,
    )
    observed = {}
    expected = {"root", "second"} if repeated_before_use else {"root"}
    dispatch = chatbot.Chat._dispatch

    def observe(chat, question, call, decision):
        observed["question"] = question
        return dispatch(chat, question, call, decision)

    monkeypatch.setattr(chatbot.Chat, "_dispatch", observe)

    def employee_ref(result):
        row = next(row for row in result.payload["records"] if row["collection"] == "assignments")
        return row["fact"]["edge"]["source"]["entity_ref"]

    def follow(_, result, __):
        first = harness.exchanges[0].steps[1][1]
        reference = employee_ref(first)
        assert employee_ref(result) == reference
        return retrieve(reference, kind="entity_ref", call_id="dependent")

    def finish(declarations, result, __):
        question = observed["question"]
        assert "Current mode is normal" in declarations[-1].description
        reference = employee_ref(harness.exchanges[0].steps[1][1])
        assert question.completed["dependent"].authorization.origins == expected
        assert question.origins[reference] == ({"root", "second"} if repeated_before_use else {"root", "dependent"})
        return terminal(result=result)

    first = retrieve(PROJECT.business_id, name=STAFFING, call_id="root")
    second = retrieve(another_project.business_id, name=STAFFING, call_id="second")
    script = [first, second, follow, finish] if repeated_before_use else [first, follow, second, finish]
    chat = harness.chat(script)
    assert chat.ask("Staffing and skills for PRJ-000001 and PRJ-000002?", unexpected_reply)
    reference = employee_ref(harness.exchanges[0].steps[1][1])
    assert observed["question"].origins[reference] == {"root", "second", "dependent"}
    assert observed["question"].completed["dependent"].authorization.origins == expected
    harness.operations[SKILLS].assert_called_once_with(harness, ADA.business_id)


def test_confirmed_name_reuses_delivered_skills(harness, observed_questions):
    def finish(_, result, __):
        original = harness.exchanges[0].steps[1][1]
        assert result.payload == {
            "status": "duplicate_retrieval",
            "confirmed_name": "Ada Ng",
            "reused_evidence_ref": original.payload["records"][0]["evidence_ref"],
        }
        question, = observed_questions
        assert not question.confirmed_names
        return terminal()

    chat = harness.chat([
        retrieve(ADA.business_id), retrieve("Ada Ng", kind="full_name", call_id="name"), finish,
    ], max_requests=3)
    output = chat.ask("Skills for EMP-000001 and Ada Ng?", harness.reply("1"))

    original = harness.exchanges[0].steps[1][1].payload["records"][0]["evidence_ref"]
    assert output.startswith("Ada Ng (EMP-000001)\n")
    assert f"[{original}]" in output
    assert f"No skills recorded. [{original}]" in output
    assert not output.startswith("Partial answer")
    assert "budget prevented" not in output
    assert len(harness.exchanges) == 1
    assert [(entry.args[2], entry.kwargs["match_by"]) for entry in harness.resolve.call_args_list] == [
        (ADA.business_id, "id"), ("Ada Ng", "full_name"), (ADA.business_id, "id"),
    ]
    harness.operations[SKILLS].assert_called_once_with(harness, ADA.business_id)
    question, = observed_questions
    name = chatbot._Target("Employee", "full_name", "Ada Ng")
    exact = chatbot._Target("Employee", "id", ADA.business_id)
    assert question.confirmed_names == {name: exact}
    assert not question.replacements


@pytest.mark.parametrize("by_name", [False, True])
def test_reused_name_continues_with_verified_id(harness, monkeypatch, observed_questions, by_name):
    reports = "get_direct_reports"
    monkeypatch.setattr(chatbot, "MAX_RESOLUTIONS", 4 if by_name else 3)
    alternate = rm.EntityResolutionResult(FOUND, (candidate(GRACE),))
    harness.resolve.side_effect = [
        rm.EntityResolutionResult(FOUND, (candidate(ADA),)),
        rm.EntityResolutionResult(rm.EntityResolutionStatus.INDETERMINATE),
        rm.EntityResolutionResult(FOUND, (candidate(ADA),)),
        *([alternate] if by_name else []),
    ]
    read_reports = Mock(return_value=rm.DirectReportsResult(rm.LookupStatus.FOUND, candidate(ADA).summary))
    label, _, description = chatbot.tools._RETRIEVAL[reports]
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, reports, (label, read_reports, description))

    def follow(declarations, result, _):
        question, = observed_questions
        assert not question.confirmed_names
        assert result.payload["confirmed_name"] == "Ada Ng"
        assert reports in {tool.name for tool in declarations}
        return retrieve("ADAA NG" if by_name else ADA.business_id, name=reports,
                        kind="full_name" if by_name else "id", call_id="reports")

    chat = harness.chat([
        retrieve(ADA.business_id), retrieve("Adaa Ng", kind="full_name", call_id="name"), follow, terminal(),
    ])
    output = chat.ask('Skills for EMP-000001 and employee "Adaa Ng", and reports for employee "Adaa Ng"?',
                      harness.reply(ADA.business_id))
    read_reports.assert_called_once_with(harness, ADA.business_id)
    assert harness.resolve.call_count == 3
    assert "No reports recorded" in output and not output.startswith("Partial answer")


@pytest.mark.parametrize("ack", ["valid", "invalid", "late", "failed"])
def test_reused_name_publishes_annotation_correction_after_ack(harness, monkeypatch, observed_questions, ack):
    harness.operations[SKILLS].side_effect = [
        rm.EmployeeSkillsResult(rm.LookupStatus.FOUND, candidate(GRACE).summary),
        rm.EmployeeSkillsResult(rm.LookupStatus.NOT_FOUND),
    ]
    name = chatbot._Target("Employee", "full_name", "Ada Ng")

    def finish(declarations, result, _):
        question, = observed_questions
        assert chatbot._assertion_identity(question, name) == ADA
        assert not question.replacements
        assert "Current mode is normal" in declarations[0].description
        assert result.payload["confirmed_name"] == "Ada Ng"
        if ack == "late":
            harness.now = chatbot.ACTIVE_SECONDS
        if ack == "invalid":
            return ModelStep(ToolCall("terminal", "submit_answer", {}))
        if ack == "failed":
            raise ProviderError("timeout")
        return ModelStep(terminal())

    def propose(_, result, __):
        monkeypatch.setattr(harness.exchanges[0], "_request", finish)
        return retrieve("Ada Ng", kind="full_name", call_id="name")

    chat = harness.chat([retrieve(GRACE.business_id), propose])
    text = 'Skills for EMP-000002 and skills for employee "Ada Ng" (EMP-000001)?'
    if ack == "valid":
        assert chat.ask(text, harness.reply(GRACE.business_id)).startswith("Ada Ng (EMP-000002)")
    else:
        message = {"invalid": "invalid tool exchange", "late": "active time limit", "failed": "timed out"}[ack]
        with pytest.raises(chatbot.ChatError, match=message):
            chat.ask(text, harness.reply(GRACE.business_id))
    question, = observed_questions
    assert chatbot._assertion_identity(question, name) == (GRACE if ack == "valid" else ADA)
    assert bool(question.replacements) == (ack == "valid")


@pytest.mark.parametrize("variation", [
    "normal", "empty", "truncated", "rejected", "context", "summary", "name_first", "confirmed",
])
def test_alias_expands_delivered_project_topics(harness, observed_questions, variation):
    requirement = rm.SkillRequirement(
        "S-1", "Required skill", "advanced",
        rm.EdgeEvidence(PROJECT, "REQUIRES_SKILL", rm.EntityIdentity("Skill", "S-1")),
    )
    technology = rm.ProjectTechnology(
        "T-1", "Recorded technology", "Languages",
        rm.EdgeEvidence(PROJECT, "USES_TECHNOLOGY", rm.EntityIdentity("Technology", "T-1")),
    )
    harness.operations[CONTEXT].side_effect = None
    harness.operations[CONTEXT].return_value = rm.ProjectContextResult(
        rm.LookupStatus.FOUND, candidate(PROJECT).summary, requirements=(requirement,),
        technologies=() if variation in ("empty", "rejected") else (technology,),
        technologies_truncated=variation == "truncated",
        rejected_collections=frozenset({"technologies"}) if variation == "rejected" else frozenset(),
        details=rm.ProjectDetails("Project details", None, None, None), owner=complete_staffing(PROJECT, ADA).owner,
    )
    resolved = rm.EntityResolutionResult(FOUND, (candidate(PROJECT),))
    harness.resolve.side_effect = (
        [resolved, rm.EntityResolutionResult(rm.EntityResolutionStatus.INDETERMINATE), resolved]
        if variation == "confirmed" else [resolved, resolved]
    )
    exact = retrieve(PROJECT.business_id, name=CONTEXT)
    alias = retrieve("Platform", name=CONTEXT, kind="full_name", call_id="alias")
    broad = variation in ("context", "summary")
    partial = variation in ("truncated", "rejected")

    def second(_, result, __):
        topics = {row["collection"] for row in result.payload["records"]}
        if variation == "name_first":
            assert topics == {"anchor", "requirements", "technologies"}
            return exact
        assert topics == {"anchor", "requirements"}
        return alias

    def finish(declarations, result, _):
        assert f"Current mode is {'excerpts' if partial else 'normal'}." in declarations[-1].description
        if variation == "name_first":
            assert result.payload["status"] == "duplicate_retrieval"
            original = harness.exchanges[0].steps[1][1]
            return terminal(citation=original.payload["records"][1]["evidence_ref"])
        question, = observed_questions
        assert not question.confirmed_names
        rows = result.payload["records"]
        assert all(not question.ledger.has_citation(row["evidence_ref"]) for row in rows)
        assert "requirements" not in result.payload["source_truncated"]
        assert ("clients" in result.payload["source_truncated"]) == broad
        assert all(row["collection"] in {"anchor", "technologies"} for row in rows) or broad
        return terminal(result=result, excerpts=partial)

    topic = {"context": "context for", "summary": "summarize"}.get(variation, "technologies for")
    chat = harness.chat([alias if variation == "name_first" else exact, second, finish])
    reply = harness.reply(PROJECT.business_id) if variation == "confirmed" else unexpected_reply
    output = chat.ask(f'Skill requirements for PRJ-000001 and {topic} project "Platform"', reply)
    assert output.startswith("Partial answer") == partial
    assert output.count("Required skill") == 1
    assert output.count("Recorded technology") == int(variation not in ("empty", "rejected"))
    assert ("No technologies recorded" in output) == (variation == "empty")
    assert ("Project details" in output) == broad
    assert "Evidence for requirements is incomplete" not in output
    harness.operations[CONTEXT].assert_called_once_with(harness, PROJECT.business_id)


@pytest.mark.parametrize("alias_route", ["second_name", "other_tool"])
def test_alias_supplement_remains_available_across_multiple_calls(harness, monkeypatch, alias_route):
    monkeypatch.setattr(chatbot, "MAX_QUESTION_REQUESTS", 5)
    harness.resolve.side_effect = None
    harness.resolve.return_value = rm.EntityResolutionResult(FOUND, (candidate(PROJECT),))
    staffing = complete_staffing(PROJECT, ADA)
    harness.operations[STAFFING].side_effect = None
    harness.operations[STAFFING].return_value = staffing
    harness.operations[CONTEXT].side_effect = None
    harness.operations[CONTEXT].return_value = rm.ProjectContextResult(
        rm.LookupStatus.FOUND, candidate(PROJECT).summary, owner=staffing.owner,
        details=rm.ProjectDetails("Description", None, None, None),
    )
    script = [retrieve(PROJECT.business_id, name=CONTEXT)]
    text = 'Skill requirements for PRJ-000001 and technologies for project "Platform"'
    if alias_route == "other_tool":
        text += ' and staffing for PRJ-000001 and project "Platform"'
        script.extend([
            retrieve(PROJECT.business_id, name=STAFFING, call_id="staff"),
            retrieve("Platform", name=STAFFING, kind="full_name", call_id="staff_alias"),
        ])
    script.append(retrieve("Platform", name=CONTEXT, kind="full_name", call_id="tech"))
    if alias_route == "second_name":
        text += ' and context for project "Other name"'
        script.append(retrieve("Other name", name=CONTEXT, kind="full_name", call_id="context"))

    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[-1].description
        assert "requirements" not in result.payload["source_truncated"]
        return terminal(result=result)

    chat = harness.chat([*script, finish])
    output = chat.ask(text, unexpected_reply)
    assert_complete_evidence(output)
    assert output.count("No requirements recorded") == output.count("No technologies recorded") == 1
    assert ("Description" in output) == (alias_route == "second_name")
    harness.operations[CONTEXT].assert_called_once()


@pytest.mark.parametrize("tool,topic,result", [
    (SKILLS, "Skills", rm.EmployeeSkillsResult(rm.LookupStatus.FOUND, candidate(ADA).summary)),
    (PROJECTS, "Projects", rm.EmployeeProjectsResult(rm.LookupStatus.FOUND, candidate(ADA).summary)),
    ("get_employee_technologies", "Technologies", rm.EmployeeTechnologiesResult(
        rm.LookupStatus.FOUND, candidate(ADA).summary,
    )),
    ("get_direct_reports", "Reports", rm.DirectReportsResult(rm.LookupStatus.FOUND, candidate(ADA).summary)),
    ("get_management_chain", "Management chain", rm.ManagementChainResult(
        rm.LookupStatus.FOUND, replace(candidate(ADA).summary, job_title="CEO"),
        termination=rm.ChainTermination.REACHED_CEO,
    )),
    ("get_employee_organization", "Organization", rm.EmployeeOrganizationResult(
        rm.LookupStatus.FOUND, candidate(ADA).summary,
        rm.EmployeeDepartment(rm.DepartmentSummary("DEP-1", "Engineering"),
                              rm.EdgeEvidence(ADA, "WORKS_IN", rm.EntityIdentity("Department", "DEP-1"))),
        rm.EmployeeBaseOffice(rm.OfficeSummary("OFF-1", "HQ", "Stockholm", "Sweden"),
                              rm.EdgeEvidence(ADA, "BASED_AT", rm.EntityIdentity("Office", "OFF-1"))),
    )),
    (STAFFING, "Staffing", complete_staffing(PROJECT, ADA)),
    (CONTEXT, "Context", rm.ProjectContextResult(
        rm.LookupStatus.FOUND, candidate(PROJECT).summary, details=rm.ProjectDetails("Description", None, None, None),
        owner=complete_staffing(PROJECT, ADA).owner,
    )),
    ("get_project_dependencies", "Dependencies", rm.ProjectDependenciesResult(
        rm.LookupStatus.FOUND, candidate(PROJECT).summary,
    )),
    ("get_recorded_skill_coverage", "Recorded skill coverage", rm.RecordedSkillCoverageResult(
        rm.LookupStatus.FOUND, candidate(PROJECT).summary, rm.CoverageAssessment.ASSESSED,
        (rm.SkillRequirement("S-1", "SQL", "advanced",
                             rm.EdgeEvidence(PROJECT, "REQUIRES_SKILL", rm.EntityIdentity("Skill", "S-1"))),),
    )),
    ("get_department_organization", "Organization", rm.DepartmentOrganizationResult(
        rm.LookupStatus.FOUND, rm.DepartmentSummary("DEP-000001", "Operations"),
        leader=rm.DepartmentLeader(candidate(ADA).summary,
                                   rm.EdgeEvidence(ADA, "LEADS", rm.EntityIdentity("Department", "DEP-000001"))),
    )),
])
def test_complete_read_covers_summary_duplicate(harness, monkeypatch, tool, topic, result):
    label, _, description = chatbot.tools._RETRIEVAL[tool]
    operation = Mock(return_value=result)
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, tool, (label, operation, description))
    if label == "Department":
        identifier = "DEP-000001"
        alias = identifier
        again = retrieve(identifier, name=tool, call_id="again")
    else:
        identity = ADA if label == "Employee" else PROJECT
        identifier = identity.business_id
        name = candidate(identity).display_name
        harness.resolve.side_effect = None
        harness.resolve.return_value = rm.EntityResolutionResult(FOUND, (candidate(identity),))
        alias = f'{label.lower()} "{name}"'
        again = retrieve(name, name=tool, kind="full_name", call_id="again")

    def finish(declarations, result, _):
        assert result.payload["status"] == "duplicate_retrieval"
        assert "Current mode is normal" in declarations[-1].description
        return terminal(result=harness.exchanges[0].steps[1][1])

    chat = harness.chat([retrieve(identifier, name=tool), again, finish])
    output = chat.ask(f"{topic} for {identifier} and summarize {alias}", unexpected_reply)
    assert_complete_evidence(output)
    operation.assert_called_once_with(harness, identifier)


@pytest.mark.parametrize("ack", ["valid", "failed", "budget", "metadata_only"])
def test_staffing_alias_supplement_commits_only_after_delivery(harness, monkeypatch, observed_questions, ack):
    harness.operations[STAFFING].side_effect = None
    harness.operations[STAFFING].return_value = complete_staffing(PROJECT, ADA)
    harness.resolve.side_effect = None
    harness.resolve.return_value = rm.EntityResolutionResult(FOUND, (candidate(PROJECT),))

    def expand(_, result, __):
        assert [row["collection"] for row in result.payload["records"]] == ["anchor", "assignments"]
        if ack in ("budget", "metadata_only"):
            used = len(qa_evidence._encode(result.payload))
            monkeypatch.setattr(qa_evidence, "MAX_QUESTION_BYTES", used + (60 if ack == "budget" else 260))
        return retrieve("Platform", name=STAFFING, kind="full_name", call_id="alias")

    def finish(_, result, __):
        question, = observed_questions
        assert not question.confirmed_names and not question.completed["read"].supplements
        if ack == "budget":
            assert result.payload["status"] == "evidence_budget_exhausted"
            return terminal(result=harness.exchanges[0].steps[1][1], excerpts=True)
        if ack == "metadata_only":
            assert not result.payload["records"]
            return terminal(result=harness.exchanges[0].steps[1][1], excerpts=True)
        assert [row["collection"] for row in result.payload["records"]] == ["anchor", "owner", "manager"]
        if ack == "failed":
            raise ProviderError("timeout")
        return terminal(result=result)

    chat = harness.chat([retrieve(PROJECT.business_id, name=STAFFING), expand, finish])
    text = 'Who works on PRJ-000001 and staffing for project "Platform"'
    if ack == "failed":
        with pytest.raises(chatbot.ChatError, match="timed out"):
            chat.ask(text, unexpected_reply)
    else:
        output = chat.ask(text, unexpected_reply)
        assert output.startswith("Partial answer") == (ack in ("budget", "metadata_only"))
        assert output.count("WORKS_ON") == 1
        assert ("MANAGES" in output and "OWNS" in output) == (ack == "valid")
    question, = observed_questions
    assert bool(question.confirmed_names) == bool(question.completed["read"].supplements) == (ack == "valid")
    harness.operations[STAFFING].assert_called_once()


def test_direct_name_duplicate_does_not_bind_before_ack(harness, observed_questions):
    def late(_, result, __):
        question, = observed_questions
        assert not question.confirmed_names
        harness.now = chatbot.ACTIVE_SECONDS
        return terminal()

    chat = harness.chat([retrieve(ADA.business_id), retrieve("Ada Ng", kind="full_name", call_id="name"), late])
    with pytest.raises(chatbot.ChatError, match="active time limit"):
        chat.ask('Skills for EMP-000001 and employee "Ada Ng"?', unexpected_reply)
    question, = observed_questions
    assert not question.confirmed_names


@pytest.mark.parametrize("variation", [
    "technology_limit", "technology_issue", "requirements_limit", "empty", "no_rows", "combined",
    "technology_rejected", "technology_rejected_empty_requirements", "requirements_rejected",
    "requirements_absent", "requirements_absent_rejected", "requirements_absent_truncated",
    "requirements_absent_combined", "technology_absent",
])
def test_reused_project_answer_uses_requested_collections(harness, variation):
    harness.resolve.side_effect = [
        rm.EntityResolutionResult(FOUND, (candidate(PROJECT),)),
        rm.EntityResolutionResult(rm.EntityResolutionStatus.INDETERMINATE),
        rm.EntityResolutionResult(FOUND, (candidate(PROJECT),)),
    ]
    skill = rm.SkillRequirement(
        "S-1", "Required skill", "advanced",
        rm.EdgeEvidence(PROJECT, "REQUIRES_SKILL", rm.EntityIdentity("Skill", "S-1")),
    )
    tech = rm.ProjectTechnology(
        "T-1", "Other technology", "Languages",
        rm.EdgeEvidence(PROJECT, "USES_TECHNOLOGY", rm.EntityIdentity("Technology", "T-1")),
    )
    empty_requirements = (
        variation in ("empty", "no_rows", "technology_rejected_empty_requirements")
        or variation.startswith("requirements_absent")
    )
    rejected = {
        "technology_rejected": {"technologies"},
        "technology_rejected_empty_requirements": {"technologies"},
        "requirements_rejected": {"requirements"},
        "requirements_absent_rejected": {"requirements"},
    }.get(variation, set())
    if variation.startswith("requirements_absent"):
        issues = (rm.DataIssue(rm.IssueCode.MISSING_REQUIREMENTS, 1),)
    elif variation in ("technology_issue", "technology_absent"):
        issues = (rm.DataIssue(rm.IssueCode.MISSING_TECHNOLOGIES_USED, 1),)
    elif rejected:
        issues = (rm.DataIssue(rm.IssueCode.DUPLICATE_EDGE, 1),)
    else:
        issues = ()
    harness.operations[CONTEXT].side_effect = None
    harness.operations[CONTEXT].return_value = rm.ProjectContextResult(
        rm.LookupStatus.FOUND, candidate(PROJECT).summary, rm.ProjectDetails("Other project details", "high", None, None),
        technologies=() if variation in ("technology_issue", "technology_absent") else (tech,),
        requirements=() if empty_requirements else (skill,),
        issues=issues,
        rejected_collections=frozenset(rejected),
        technologies_truncated=variation == "technology_limit",
        requirements_truncated=variation in ("requirements_limit", "no_rows", "requirements_absent_truncated"),
    )
    partial = variation in (
        "requirements_limit", "no_rows", "requirements_rejected", "requirements_absent_rejected",
        "requirements_absent_truncated",
    )

    def finish(declarations, result, _):
        assert result.payload["status"] == "duplicate_retrieval"
        assert f"Current mode is {'excerpts' if partial else 'normal'}" in declarations[-1].description
        return terminal()

    chat = harness.chat([
        retrieve(PROJECT.business_id, name=CONTEXT),
        retrieve("Old Platform", name=CONTEXT, kind="full_name", call_id="name"), finish,
    ])
    combined = variation in ("combined", "requirements_absent_combined")
    topic = "Skill requirements and technologies" if combined else "Skill requirements"
    if variation == "technology_absent":
        topic = "Technologies"
    output = chat.ask(f'{topic} for PRJ-000001 and project "Old Platform"?', harness.reply(PROJECT.business_id))
    if empty_requirements and partial:
        assert output == chatbot._INSUFFICIENT
        return
    assert "Other project details" not in output and "No clients" not in output
    assert ("Other technology" in output) == combined
    assert ("Required skill" in output) == (not empty_requirements and variation != "technology_absent")
    assert ("No requirements recorded" in output) == (empty_requirements and not partial)
    assert ("No technologies recorded" in output) == (variation == "technology_absent")
    assert output.startswith("Partial answer") == partial
    assert "omissions: technologies" not in output
    assert "missing_technologies_used" not in output
    assert "missing_requirements" not in output
    assert "duplicate_edge" not in output
    assert ("source rejected records: requirements" in output) == (variation == "requirements_rejected")


@pytest.mark.parametrize("variation", ["long_id", "budget", "surviving_row", "combined"])
def test_reused_answer_checks_project_topics_without_delivered_anchor(harness, monkeypatch, variation):
    project_id = "PRJ-" + "7" * (qa_evidence.MAX_TEXT_BYTES + 1) if variation == "long_id" else PROJECT.business_id
    identity = rm.EntityIdentity("Project", project_id)
    summary = rm.ProjectSummary(project_id, "A" * qa_evidence.MAX_TEXT_BYTES, "active")
    requirement = rm.SkillRequirement(
        "S", "X", "expert",
        rm.EdgeEvidence(identity, "REQUIRES_SKILL", rm.EntityIdentity("Skill", "S")),
    )
    has_row = variation in ("surviving_row", "combined")
    harness.operations[CONTEXT].side_effect = None
    harness.operations[CONTEXT].return_value = rm.ProjectContextResult(
        rm.LookupStatus.FOUND, summary, requirements=(requirement,) if has_row else (),
    )
    if variation != "long_id":
        monkeypatch.setattr(qa_evidence, "MAX_TOOL_BYTES", 610 if has_row else 400)

    def propose_name(_, result, __):
        assert [row["collection"] for row in result.payload["records"]] == (["requirements"] if has_row else [])
        assert result.payload["application_truncated"]["anchor"]
        return retrieve("Ada Ng", kind="full_name", call_id="name")

    def finish(declarations, result, _):
        assert result.payload["status"] == "duplicate_retrieval"
        mode = "normal" if variation == "surviving_row" else "excerpts"
        assert f"Current mode is {mode}" in declarations[-1].description
        return terminal()

    chat = harness.chat([
        retrieve(ADA.business_id), retrieve(project_id, name=CONTEXT, call_id="project"), propose_name, finish,
    ])
    topic = "Skill requirements and technologies" if variation == "combined" else "Skill requirements"
    output = chat.ask(f"{topic} for {project_id}, and show skills for EMP-000001 and Ada Ng?", harness.reply("1"))
    assert output.startswith("Partial answer") == (variation != "surviving_row")
    assert "No requirements recorded" not in output
    assert ("skill name: X" in output) == has_row
    if variation != "surviving_row":
        missing = "technologies" if variation == "combined" else "requirements"
        assert f"No citable evidence for {missing}." in output


def test_comparison_counts_authored_targets_across_topics():
    exact = chatbot._Target("Employee", "id", ADA.business_id)
    name = chatbot._Target("Employee", "full_name", "Ada Ng")
    question = chatbot._Question(
        60, local_context(), comparison=True, required=(chatbot._Work(exact, SKILLS), chatbot._Work(exact, PROJECTS)),
    )
    assert not chatbot._conflicting_comparison(question)
    question.required += (chatbot._Work(name, SKILLS),)
    question.confirmed_names[name] = exact
    assert chatbot._conflicting_comparison(question)

    repeated = chatbot._requested_scope("Compare EMP-000001 and EMP-000001?")
    assert repeated is not None
    question.required = repeated.work
    assert chatbot._conflicting_comparison(question)


@pytest.mark.parametrize("mixed", [False, True])
def test_reused_name_keeps_delivered_summary_evidence(harness, mixed):
    chat = harness.chat([
        retrieve(ADA.business_id),
        *([retrieve(PROJECT.business_id, name=CONTEXT, call_id="project")] if mixed else []),
        retrieve("Ada Ng", kind="full_name", call_id="name"), terminal(),
    ])
    question = (
        "Show skills for EMP-000001 and Ada Ng, and explain PRJ-000001."
        if mixed else "Summarize EMP-000001 and Ada Ng?"
    )
    output = chat.ask(question, harness.reply("1"))
    assert output.startswith("Ada Ng (EMP-000001)\n")
    assert "budget prevented" not in output
    ids = ("EMP-000001", "PRJ-000001") if mixed else ("EMP-000001",)
    for index, identity in enumerate(ids, 1):
        original = harness.exchanges[0].steps[index][1].payload["records"][0]
        assert identity in output
        assert f"[{original['evidence_ref']}]" in output


@pytest.mark.parametrize("summary", [False, True])
def test_reused_name_counts_omissions_in_selected_reads(harness, summary, extra_evidence):
    if not summary:
        extra_evidence(PROJECTS, ADA)
    harness.operations[PROJECTS].side_effect = None
    harness.operations[PROJECTS].return_value = rm.EmployeeProjectsResult(
        rm.LookupStatus.FOUND, candidate(ADA).summary, truncated=True,
    )

    def finish(declarations, result, _):
        project = harness.exchanges[0].steps[2][1].payload["records"][0]["evidence_ref"]
        mode = "excerpts" if summary else "normal"
        assert f"Current mode is {mode}" in declarations[-1].description
        return terminal(citation=project, excerpts=summary)

    chat = harness.chat([
        retrieve(ADA.business_id), retrieve(ADA.business_id, name=PROJECTS, call_id="projects"),
        retrieve("Ada Ng", kind="full_name", call_id="name"), finish,
    ])
    topic = "Summarize" if summary else "Skills for"
    output = chat.ask(f"{topic} EMP-000001 and Ada Ng?", harness.reply("1"))
    assert output.startswith("Partial answer") == summary
    assert ("source omissions: assignments" in output) == summary


def test_reused_name_correction_uses_delivered_record_name(harness):
    harness.resolve.side_effect = [
        rm.EntityResolutionResult(FOUND, (candidate(ADA),)),
        rm.EntityResolutionResult(rm.EntityResolutionStatus.INDETERMINATE),
        rm.EntityResolutionResult(FOUND, (candidate(ADA),)),
    ]

    def finish(_, result, __):
        original = harness.exchanges[0].steps[1][1].payload["records"][0]
        assert result.payload == {
            "status": "duplicate_retrieval",
            "confirmed_name": "Ada Ng",
            "requested_name": "Completely Different",
            "reused_evidence_ref": original["evidence_ref"],
        }
        return terminal()

    chat = harness.chat([
        retrieve(ADA.business_id), retrieve("Completely Different", kind="full_name", call_id="name"), finish,
    ])
    output = chat.ask('Skills for EMP-000001 and employee "Completely Different"?', harness.reply(ADA.business_id))
    assert output.startswith("Ada Ng (EMP-000001)\n")
    assert "Completely Different" not in output


def test_reused_name_with_clipped_anchor_displays_the_verified_id(harness):
    summary = replace(candidate(ADA).summary, first_name="A" * (qa_evidence.MAX_TEXT_BYTES + 1))
    harness.operations[SKILLS].side_effect = None
    harness.operations[SKILLS].return_value = rm.EmployeeSkillsResult(rm.LookupStatus.FOUND, summary)

    def finish(declarations, result, _):
        assert "Current mode is normal." in declarations[-1].description
        original = harness.exchanges[0].steps[1][1].payload["records"][0]
        assert original["text_clipped"]
        assert result.payload == {
            "status": "duplicate_retrieval",
            "confirmed_target_id": ADA.business_id,
            "requested_name": "Ada Ng",
            "reused_evidence_ref": original["evidence_ref"],
        }
        return terminal()

    chat = harness.chat([
        retrieve(ADA.business_id), retrieve("Ada Ng", kind="full_name", call_id="name"), finish,
    ])
    output = chat.ask("Skills for EMP-000001 and Ada Ng?", harness.reply("1"))
    anchor = harness.exchanges[0].steps[1][1].payload["records"][0]
    assert output == (
        "Employee (EMP-000001)\n"
        f"- No skills recorded. [{anchor['evidence_ref']}]"
    )


def test_reused_name_reports_metadata_only_topic_as_unavailable(zero_row_projection, harness, observed_questions):
    zero_row_projection()
    harness.resolve.side_effect = [
        rm.EntityResolutionResult(FOUND, (candidate(ADA),)),
        rm.EntityResolutionResult(FOUND, (candidate(GRACE),)),
        rm.EntityResolutionResult(rm.EntityResolutionStatus.AMBIGUOUS, (candidate(ADA), candidate(GRACE))),
        rm.EntityResolutionResult(FOUND, (candidate(ADA),)),
    ]
    chat = harness.chat([
        retrieve(ADA.business_id, name=PROJECTS), retrieve(GRACE.business_id, call_id="skills"),
        retrieve("Ada Ng", name=PROJECTS, kind="full_name", call_id="name"), terminal(),
    ])
    output = chat.ask('Projects for EMP-000001 and employee "Ada Ng" and skills for EMP-000002?', harness.reply("1"))
    project = harness.exchanges[0].steps[1][1].payload["records"][0]["evidence_ref"]
    assert output.startswith("Partial answer\nAda Ng (EMP-000001)\n")
    assert f"No assignments recorded. [{project}]" in output
    assert "Employee (EMP-000002)\n- No citable evidence for skills." in output
    question, = observed_questions
    assert "skills" in question.delivered and (SKILLS, GRACE) in question.reads
    missing, = chatbot._uncovered_work(question, question.delivered)
    assert missing.tool == SKILLS and chatbot._work_subject(question, missing) == GRACE


@pytest.mark.parametrize("selection", [0, 1])
@pytest.mark.parametrize("separate_skills", [False, True])
def test_reused_name_renders_only_requested_skills(harness, selection, separate_skills, extra_evidence):
    if not separate_skills:
        extra_evidence(SKILLS, ADA, GRACE)
    identities = (ADA, GRACE)
    skill_names = ("Python automation", "Circuit design")
    harness.resolve.side_effect = [
        rm.EntityResolutionResult(FOUND, (candidate(ADA),)),
        rm.EntityResolutionResult(FOUND, (candidate(GRACE),)),
        rm.EntityResolutionResult(rm.EntityResolutionStatus.AMBIGUOUS, tuple(map(candidate, identities))),
        rm.EntityResolutionResult(FOUND, (candidate(identities[selection]),)),
    ]
    harness.operations[SKILLS].side_effect = [
        rm.EmployeeSkillsResult(rm.LookupStatus.FOUND, candidate(identity).summary, (
            rm.EmployeeSkill(f"S-{i}", name, "Technical", "expert", 3.0,
                             rm.EdgeEvidence(identity, "HAS_SKILL", rm.EntityIdentity("Skill", f"S-{i}"))),
        ))
        for i, (identity, name) in enumerate(zip(identities, skill_names), 1)
    ]

    def skill_ref(index):
        payload = harness.exchanges[0].steps[index + 1][1].payload
        return next(row["evidence_ref"] for row in payload["records"] if row["collection"] == "skills")

    def finish(_, result, __):
        selected_result = harness.exchanges[0].steps[selection + 1][1]
        assert result.payload == {
            "status": "duplicate_retrieval",
            "confirmed_name": "Ada Ng",
            "reused_evidence_ref": selected_result.payload["records"][0]["evidence_ref"],
        }
        call = terminal(citation=skill_ref(1 - selection), excerpts=not separate_skills)
        if separate_skills:
            call.arguments["statements"][0]["text"] = f"Ada Ng has {skill_names[1 - selection]}"
        return call

    chat = harness.chat([
        retrieve(ADA.business_id), retrieve(GRACE.business_id, call_id="second"),
        retrieve("Ada Ng", kind="full_name", call_id="name"), finish,
    ])
    question = (
        'Skills for EMP-000001, EMP-000002 and employee "Ada Ng"?'
        if separate_skills else 'Projects for EMP-000001 and EMP-000002 and skills for employee "Ada Ng"?'
    )
    output = chat.ask(question, harness.reply(str(selection + 1)))
    selected_header = f"Ada Ng ({identities[selection].business_id})"
    other_header = f"Employee ({identities[1 - selection].business_id})"
    sections = output.removeprefix("Partial answer\n").split("\n\n")
    selected_section = next(section for section in sections if section.startswith(selected_header + "\n"))
    assert skill_names[selection] in selected_section
    assert f"[{skill_ref(selection)}]" in selected_section
    assert skill_names[1 - selection] not in selected_section
    assert f"Ada Ng has {skill_names[1 - selection]}" not in output
    if separate_skills:
        other_section = next(section for section in sections if section.startswith(other_header + "\n"))
        assert skill_names[1 - selection] in other_section
        assert f"[{skill_ref(1 - selection)}]" in other_section
    else:
        assert skill_names[1 - selection] not in output
        assert skill_ref(1 - selection) not in output
    assert [entry.args[1] for entry in harness.operations[SKILLS].call_args_list] == [
        ADA.business_id, GRACE.business_id,
    ]


def test_mixed_question_without_reused_name_renders_both_topics(harness, observed_questions):
    refs = []

    def finish(declarations, result, _):
        assert "Current mode is normal" in declarations[0].description
        skills = harness.exchanges[0].steps[1][1]
        refs.extend(item.payload["records"][0]["evidence_ref"] for item in (skills, result))
        call = terminal(citation=refs[0])
        call.arguments["statements"][0]["evidence_refs"] = refs
        return call

    chat = harness.chat([
        retrieve(ADA.business_id), retrieve(GRACE.business_id, name=PROJECTS, call_id="projects"), finish,
    ], max_requests=3)
    output = chat.ask("Skills for EMP-000001 and projects for EMP-000002?", unexpected_reply)
    assert_complete_evidence(output)
    assert f"No skills recorded. [{refs[0]}]" in output
    assert f"No assignments recorded. [{refs[1]}]" in output
    question, = observed_questions
    assert not question.reused_names


def test_reused_name_keeps_separately_requested_project_evidence(harness):
    def finish(_, result, __):
        assert result.payload["confirmed_name"] == "Ada Ng"
        return terminal()

    chat = harness.chat([
        retrieve(ADA.business_id), retrieve(GRACE.business_id, name=PROJECTS, call_id="projects"),
        retrieve("Ada Ng", kind="full_name", call_id="name"), finish,
    ], max_requests=4)
    output = chat.ask("Skills for EMP-000001 and Ada Ng and projects for EMP-000002?", harness.reply("1"))
    assert output.startswith("Ada Ng (EMP-000001)\n")
    assert "\n\nEmployee (EMP-000002)\n" in output
    for step in (1, 2):
        ref = harness.exchanges[0].steps[step][1].payload["records"][0]["evidence_ref"]
        assert f"[{ref}]" in output


@pytest.mark.parametrize("project_omission", [None, "rejected", "truncated"])
def test_reused_name_keeps_department_project_coverage_separate_from_membership(
    harness, monkeypatch, project_omission,
):
    department = rm.EntityIdentity("Department", "DEP-000001")
    tool = "get_department_organization"
    issues = [rm.DataIssue(rm.IssueCode.LEADER_MEMBERSHIP_MISMATCH, 1)]
    if project_omission == "rejected":
        issues.append(rm.DataIssue(rm.IssueCode.MALFORMED_PROPERTIES, 1))
    operation = Mock(return_value=rm.DepartmentOrganizationResult(
        rm.LookupStatus.FOUND, rm.DepartmentSummary(department.business_id, "Operations"),
        rm.DepartmentLeader(candidate(GRACE).summary, rm.EdgeEvidence(GRACE, "LEADS", department)),
        issues=tuple(issues),
        projects_truncated=project_omission == "truncated",
        rejected_collections=frozenset({"projects"}) if project_omission == "rejected" else frozenset(),
    ))
    label, _, description = chatbot.tools._RETRIEVAL[tool]
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, tool, (label, operation, description))

    def finish(declarations, result, _):
        assert result.payload["status"] == "duplicate_retrieval"
        mode = "normal" if project_omission is None else "excerpts"
        assert f"Current mode is {mode}" in declarations[-1].description
        return terminal()

    chat = harness.chat([
        retrieve(ADA.business_id), retrieve(department.business_id, name=tool, call_id="department"),
        retrieve("Ada Ng", kind="full_name", call_id="alias"), finish,
    ])
    output = chat.ask("Skills for EMP-000001 and Ada Ng, and projects for DEP-000001?", harness.reply("1"))
    ref = harness.exchanges[0].steps[2][1].payload["records"][0]["evidence_ref"]
    assert output.startswith("Partial answer") == (project_omission is not None)
    if project_omission is None:
        assert f"No projects recorded. [{ref}]" in output
    else:
        assert f"Evidence for projects is incomplete. [{ref}]" in output
        assert "No projects recorded" not in output
    assert "leader_membership_mismatch" not in output
    assert GRACE.business_id not in output
    operation.assert_called_once_with(harness, department.business_id)


def test_duplicate_of_read_without_citations_does_not_bind_name(harness, observed_questions, zero_row_projection):
    zero_row_projection()

    def finish(_, result, __):
        assert result.payload == {"status": "duplicate_retrieval"}
        original = harness.exchanges[0].steps[1][1]
        return terminal(result=original, excerpts=True)

    chat = harness.chat([
        retrieve(GRACE.business_id, name=PROJECTS), retrieve(ADA.business_id, call_id="skills"),
        retrieve("Ada Ng", kind="full_name", call_id="name"), finish,
    ], max_requests=4)
    output = chat.ask("Projects for EMP-000002 and skills for EMP-000001 and Ada Ng?", harness.reply("1"))
    assert output.startswith("Partial answer\n")
    question, = observed_questions
    assert not question.confirmed_names
    assert not question.reused_names


def test_confirmed_duplicate_exceeding_evidence_budget_does_not_bind_name(harness, monkeypatch, observed_questions):
    def propose_name(_, result, __):
        used = len(qa_evidence._encode(result.payload))
        status_bytes = len(qa_evidence._encode({"status": "duplicate_retrieval"}))
        monkeypatch.setattr(qa_evidence, "MAX_QUESTION_BYTES", used + status_bytes)
        return retrieve("Ada Ng", kind="full_name", call_id="name")

    chat = harness.chat([retrieve(ADA.business_id), propose_name], max_requests=3)
    with pytest.raises(chatbot.ChatError, match="work budget"):
        chat.ask("Skills for EMP-000001 and Ada Ng?", harness.reply("1"))
    question, = observed_questions
    assert not question.confirmed_names
    assert not question.reused_names
    assert len(harness.exchanges[0].steps) == 2


def test_late_confirmed_duplicate_delivery_does_not_bind_name(harness, observed_questions):
    def finish(_, result, __):
        assert result.payload["confirmed_name"] == "Ada Ng"
        question, = observed_questions
        assert not question.confirmed_names
        harness.now = chatbot.ACTIVE_SECONDS
        return terminal()

    chat = harness.chat([
        retrieve(ADA.business_id), retrieve("Ada Ng", kind="full_name", call_id="name"), finish,
    ], max_requests=3)
    with pytest.raises(chatbot.ChatError, match="active time limit"):
        chat.ask("Skills for EMP-000001 and Ada Ng?", harness.reply("1"))
    question, = observed_questions
    assert not question.confirmed_names
    assert not question.reused_names


@pytest.mark.parametrize("invalid", [
    retrieve(ADA.business_id, call_id="unexpected"),
    ToolCall("terminal", "submit_answer", {"status": "answered"}),
])
def test_reused_name_still_requires_valid_terminal_tool(harness, monkeypatch, invalid):
    # Exercise Chat's schema check and the Exchange boundary without the scripted provider's own check.
    def request(_, result, __):
        assert result.payload["confirmed_name"] == "Ada Ng"
        return ModelStep(invalid)

    def propose_name(_, result, __):
        monkeypatch.setattr(harness.exchanges[0], "_request", request)
        return retrieve("Ada Ng", kind="full_name", call_id="name")

    chat = harness.chat([retrieve(ADA.business_id), propose_name], max_requests=3)
    with pytest.raises(chatbot.ChatError, match="invalid tool exchange"):
        chat.ask("Skills for EMP-000001 and Ada Ng?", harness.reply("1"))


@pytest.mark.parametrize("violation", ["undelivered", "wrong_mode", "unauthorized_status", "repeated_citation"])
@pytest.mark.parametrize("partial", [False, True])
def test_reused_name_rejects_invalid_terminal_semantics(harness, observed_questions, violation, partial):
    if partial:
        harness.operations[SKILLS].side_effect = None
        harness.operations[SKILLS].return_value = rm.EmployeeSkillsResult(
            rm.LookupStatus.FOUND, candidate(ADA).summary, truncated=True,
        )

    def finish(_, result, __):
        reference = result.payload["reused_evidence_ref"]
        if violation == "undelivered":
            return terminal(citation="not-delivered", excerpts=partial)
        if violation == "wrong_mode":
            return terminal(citation=reference, excerpts=not partial)
        if violation == "unauthorized_status":
            return ToolCall("terminal", "submit_answer", {
                "status": "needs_clarification", "statements": [], "excerpt_refs": [],
            })
        call = terminal(citation=reference, excerpts=partial)
        refs = call.arguments["excerpt_refs"] if partial else call.arguments["statements"][0]["evidence_refs"]
        refs.append(reference)
        return call

    chat = harness.chat([
        retrieve(ADA.business_id), retrieve("Ada Ng", kind="full_name", call_id="name"), finish,
    ])
    chat.focus = (GRACE,)
    with pytest.raises(chatbot.ChatError, match="validated evidence"):
        chat.ask("Skills for EMP-000001 and Ada Ng?", harness.reply("1"))
    question, = observed_questions
    assert not question.confirmed_names
    assert chat.focus == (GRACE,)


@pytest.mark.parametrize("answered", [False, True])
def test_reused_name_preserves_recovery_terminal_contract(harness, monkeypatch, answered):
    reports = "get_direct_reports"
    label, _, description = chatbot.tools._RETRIEVAL[reports]
    fail_read = Mock(side_effect=chatbot.graph.RetrievalError(
        "private diagnostic", category=chatbot.graph.RetrievalErrorCategory.RECOVERABLE_READ,
    ))
    monkeypatch.setitem(chatbot.tools._RETRIEVAL, reports, (label, fail_read, description))

    def finish(declarations, result, _):
        assert [item.name for item in declarations] == ["submit_answer"]
        assert result.payload == {"status": "retrieval_failed"}
        original = harness.exchanges[0].steps[1][1]
        return terminal(result=original, excerpts=True) if answered else terminal()

    chat = harness.chat([
        retrieve(ADA.business_id), retrieve("Ada Ng", kind="full_name", call_id="name"),
        retrieve(ADA.business_id, name=reports, call_id="reports"), finish,
    ])
    chat.focus = (GRACE,)
    text = "Skills for EMP-000001 and Ada Ng, and reports for EMP-000001?"
    if answered:
        output = chat.ask(text, harness.reply("1"))
        assert output.startswith("Partial answer")
        assert chatbot._DATABASE_OMISSION in output
    else:
        with pytest.raises(chatbot.ChatError, match="The graph read failed"):
            chat.ask(text, harness.reply("1"))
    assert chat.focus == (GRACE,)
    fail_read.assert_called_once_with(harness, ADA.business_id)


def test_confirmed_name_cannot_reuse_an_attempted_read(harness, observed_questions):
    def propose_name(_, result, __):
        question, = observed_questions
        question.reads.add((SKILLS, ADA))
        return retrieve("Ada Ng", kind="full_name", call_id="name")

    def finish(declarations, result, _):
        assert result.payload == {"status": "duplicate_retrieval"}
        assert "Current mode is excerpts" in declarations[0].description
        question, = observed_questions
        assert not question.confirmed_names
        assert chatbot._uncovered_work(question, question.delivered)
        original = harness.exchanges[0].steps[1][1]
        return terminal(result=original, excerpts=True)

    chat = harness.chat([retrieve(ADA.business_id, name=PROJECTS), propose_name, finish], max_requests=3)
    output = chat.ask("Projects for EMP-000001 and skills for Ada Ng?", harness.reply("1"))
    assert output.startswith("Partial answer\n")
    assert harness.resolve.call_args.args[2] == ADA.business_id
    assert harness.resolve.call_args.kwargs == {"match_by": "id"}
    harness.operations[SKILLS].assert_not_called()


def test_restart_still_deduplicates_an_already_attempted_corrected_operation(harness):
    harness.resolve.side_effect = [rm.EntityResolutionResult(FOUND, (candidate(GRACE),)),
                                   rm.EntityResolutionResult(rm.EntityResolutionStatus.INDETERMINATE),
                                   rm.EntityResolutionResult(FOUND, (candidate(GRACE),))]
    chat = harness.chat([
        retrieve(GRACE.business_id), retrieve("Ada Ng", kind="full_name", call_id="name"),
    ], [retrieve(GRACE.business_id)])
    with pytest.raises(chatbot.ChatError, match="work budget"):
        chat.ask("Skills of EMP-000002 and Ada Ng?", harness.reply(GRACE.business_id))
    harness.operations[SKILLS].assert_called_once_with(harness, GRACE.business_id)
    assert harness.resolve.call_count == 3 and chat.remaining_requests == 17


def test_revise_is_not_offered_or_accepted_as_an_identity_correction(harness):
    harness.resolve.side_effect = [rm.EntityResolutionResult(rm.EntityResolutionStatus.SEARCH_LIMIT),
                                   rm.EntityResolutionResult(FOUND, (candidate(GRACE),))]
    replies = iter(("/revise Projects of EMP-000002", GRACE.business_id))

    def reply(prompt):
        assert "/revise" not in prompt
        harness.notes.append(prompt)
        return next(replies)

    chat = harness.chat([retrieve("Ada Ng", kind="full_name"), lambda _, result, __: terminal(result=result)])
    assert chat.ask("Skills for Ada Ng?", reply)
    assert harness.notes[1].startswith("Invalid selection.")
    assert len(harness.exchanges) == 1
    harness.operations[SKILLS].assert_called_once_with(harness, GRACE.business_id)


def test_correction_restart_preserves_budgets_and_retires_old_refs(harness, monkeypatch):
    ledgers = []
    original = chatbot.EvidenceLedger

    def ledger(**kwargs):
        value = original(**kwargs)
        ledgers.append((value, kwargs))
        return value

    # The dataclass factory supplies the initial ledger. The restart calls this constructor.
    monkeypatch.setattr(chatbot, "EvidenceLedger", ledger)
    missing = rm.EntityResolutionResult(rm.EntityResolutionStatus.INDETERMINATE)
    harness.resolve.side_effect = [rm.EntityResolutionResult(FOUND, (candidate(PROJECT),)), missing,
                                   rm.EntityResolutionResult(FOUND, (candidate(GRACE),))]

    def fail_with_old_citation(declarations, _, timeout):
        assert [item.name for item in declarations] == ["submit_answer"]
        assert timeout == 5
        old = harness.exchanges[0].steps[1][1].payload["records"][0]["evidence_ref"]
        replacement, kwargs = ledgers[0]
        assert kwargs["spent_bytes"] > 0 and replacement.spent_bytes > kwargs["spent_bytes"]
        assert not replacement.has_citation(old)
        assert "Current mode is excerpts" in declarations[0].description
        return terminal(citation=old, excerpts=True)

    def corrected_request(_, __, ___):
        harness.now = 55
        return retrieve(GRACE.business_id)

    chat = harness.chat([
        retrieve(PROJECT.business_id, name=CONTEXT), retrieve("Ada Ng", kind="full_name", call_id="name"),
    ], [corrected_request, fail_with_old_citation])
    with pytest.raises(chatbot.ChatError, match="validated evidence"):
        chat.ask("What does PRJ-000001 do and what skills does Ada Ng have?", harness.reply(GRACE.business_id))
    assert len(harness.exchanges) == 2 and chat.remaining_requests == 16
    assert GRACE.business_id in harness.contexts[1]
    assert chat.focus == ()


@pytest.mark.parametrize("step_index", [0, 1, 2])
def test_request_limit_stops_without_factual_fallback(harness, step_index):
    script = [retrieve(ADA.business_id), retrieve(ADA.business_id, name=PROJECTS, call_id="second")]
    chat = harness.chat([*script[:step_index], ProviderError("request_limit", hint="secret")], max_requests=3)
    with pytest.raises(chatbot.ChatError, match="serialized request size limit") as error:
        chat.ask("Skills and projects of EMP-000001?", unexpected_reply)
    assert "secret" not in str(error.value)
    assert len(harness.exchanges) == 1 and len(harness.exchanges[0].steps) == step_index + 1
    assert chat.focus == ()


def test_late_terminal_discards_result_and_focus(harness, monkeypatch):
    delivery = Mock(side_effect=chatbot.EvidenceLedger.mark_delivered)
    monkeypatch.setattr(chatbot.EvidenceLedger, "mark_delivered", lambda self, stage: delivery(self, stage))

    def late(_, result, __):
        harness.now = 60
        return terminal(result=result)

    chat = harness.chat([retrieve(ADA.business_id), late])
    chat.focus = (GRACE,)
    with pytest.raises(chatbot.ChatError, match="active time limit"):
        chat.ask("Skills of EMP-000001?", unexpected_reply)
    delivery.assert_not_called()
    assert chat.focus == (GRACE,)


@pytest.mark.parametrize("phase", ["resolution", "retrieval"])
def test_graph_deadline_discards_work_before_staging_or_continuation(harness, monkeypatch, phase):
    operation = harness.resolve if phase == "resolution" else harness.operations[SKILLS]
    original = operation.side_effect

    def finish_late(*args, **kwargs):
        result = original(*args, **kwargs)
        harness.now = 60.0
        return result

    operation.side_effect = finish_late
    stage = Mock(side_effect=AssertionError("Late results must not be staged"))
    monkeypatch.setattr(qa_evidence.EvidenceLedger, "stage_result", stage)
    chat = harness.chat([retrieve(ADA.business_id)])
    chat.focus = (GRACE,)
    with pytest.raises(chatbot.ChatError, match="active time limit"):
        chat.ask("Skills of EMP-000001?", unexpected_reply)
    stage.assert_not_called()
    assert harness.operations[SKILLS].call_count == (phase == "retrieval")
    assert not harness.session_open and len(harness.exchanges[0].steps) == 1
    assert chat.focus == (GRACE,)


@pytest.mark.parametrize("delivered,required", [(False, True), (True, True), (True, False)])
def test_evidence_limit_sends_a_compact_status_only_with_delivered_rows(harness, monkeypatch, delivered, required):
    status_bytes = len('{"status":"evidence_budget_exhausted"}'.encode("utf-8"))

    def read_more(_, result, __):
        used = len(qa_evidence._encode(result.payload))
        monkeypatch.setattr(qa_evidence, "MAX_QUESTION_BYTES", used + status_bytes)
        return retrieve(ADA.business_id, name=PROJECTS, call_id="projects")

    def finish(declarations, result, _):
        assert [item.name for item in declarations] == ["submit_answer"]
        assert result.payload == {"status": "evidence_budget_exhausted"}
        citation = harness.exchanges[0].steps[1][1].payload["records"][0]["evidence_ref"]
        return terminal(citation=citation, excerpts=True)

    script = [retrieve(ADA.business_id)]
    if delivered:
        script.extend([read_more, finish])
    else:
        monkeypatch.setattr(qa_evidence, "MAX_QUESTION_BYTES", status_bytes)
    chat = harness.chat(script)
    text = "Skills and projects for EMP-000001?" if required else "Explain EMP-000001"
    output = chat.ask(text, unexpected_reply)
    if delivered:
        assert output.startswith("Partial answer\n")
        assert ("evidence budget prevented" in output) == required
    else:
        assert output.startswith("The available evidence")
        assert len(harness.exchanges[0].steps) == 1


@pytest.mark.parametrize("question", ["é" * 1025, "\ud800", "   "])
def test_invalid_questions_consume_no_requests(harness, question):
    chat = harness.chat()
    with pytest.raises(chatbot.ChatError, match="2 KiB"):
        chat.ask(question, unexpected_reply)
    assert chat.remaining_requests == 20


@pytest.mark.parametrize("case", ["oversized", "wrong_label", "mismatched_summary", "comparison", "bare_comparison"])
def test_candidate_menu_excludes_unusable_choices(harness, case):
    invalid = {
        "oversized": candidate(rm.EntityIdentity("Employee", "X" * (chatbot.MAX_ID_BYTES + 1))),
        "wrong_label": candidate(PROJECT),
        "mismatched_summary": replace(candidate(ADA), summary=candidate(KATHERINE).summary),
    }.get(case, candidate(ADA))
    def resolve(session, label, reference, *, match_by):
        if match_by == "full_name":
            return rm.EntityResolutionResult(rm.EntityResolutionStatus.AMBIGUOUS, (invalid, candidate(GRACE)))
        return harness.resolve_literal(session, label, reference, match_by=match_by)

    harness.resolve.side_effect = resolve

    def choose(prompt):
        assert invalid.identity.business_id not in prompt
        assert f"1. Ada Ng ({GRACE.business_id})" in prompt
        return "1"

    script = [retrieve("Ada Ng", kind="full_name", call_id="name")]
    question = 'Skills for employee "Ada Ng"'
    if case == "comparison":
        question = 'Compare EMP-000001 and employee "Ada Ng"'
        script.insert(0, retrieve(ADA.business_id))
    elif case == "bare_comparison":
        question = "Compare EMP-000001 and Ada Ng"
        script.append(retrieve(ADA.business_id))
    chat = harness.chat([*script, lambda _, result, __: terminal(result=result)])
    assert_complete_evidence(chat.ask(question, choose))
    harness.operations[SKILLS].assert_any_call(harness, GRACE.business_id)


def test_no_eligible_candidates_does_not_prompt_for_arbitrary_replacement(harness):
    harness.resolve.side_effect = None
    harness.resolve.return_value = rm.EntityResolutionResult(
        rm.EntityResolutionStatus.AMBIGUOUS, (candidate(PROJECT), candidate(rm.EntityIdentity("Employee", " "))),
    )
    chat = harness.chat([retrieve("Ada Ng", kind="full_name")])
    with pytest.raises(chatbot.ChatError, match="not authorized"):
        chat.ask('Skills for employee "Ada Ng"', unexpected_reply)
    harness.operations[SKILLS].assert_not_called()


def test_oversized_resolved_id_never_reaches_specialized_read(harness):
    identifier = rm.EntityIdentity("Employee", "é" * 1025)
    harness.resolve.side_effect = None
    harness.resolve.return_value = rm.EntityResolutionResult(FOUND, (candidate(identifier),))
    chat = harness.chat([retrieve("Ada Ng", kind="full_name")])
    with pytest.raises(chatbot.ChatError, match="resolved target ID exceeds"):
        chat.ask('Skills of employee "Ada Ng"?', unexpected_reply)
    harness.operations[SKILLS].assert_not_called()
