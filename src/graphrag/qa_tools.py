"""Specialized QA tool declarations, trusted targeting, and terminal validation."""

from copy import deepcopy
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Protocol

from neo4j import Session

from graphrag import graph_retriever as retrieval
from graphrag import retrieval_models as rm
from graphrag.llm.contracts import SUBMIT_ANSWER, ProviderError, ToolCall, ToolSpec, validate_tool_arguments
from graphrag.qa_evidence import EvidenceLedger, RetrievalResult
from graphrag.authorization.projections import ScopedResult

AnchorLabel = Literal["Employee", "Project", "Department"]
ReferenceKind = Literal["id", "full_name", "entity_ref"]

_RETRIEVAL = {
    "get_employee_projects": ("Employee", retrieval.get_employee_projects, "Read recorded employee project assignments."),
    "get_employee_skills": ("Employee", retrieval.get_employee_skills, "Read recorded employee skills."),
    "get_employee_technologies": (
        "Employee", retrieval.get_employee_technologies, "Read recorded employee technology experience.",
    ),
    "get_management_chain": ("Employee", retrieval.get_management_chain, "Follow the employee's management chain."),
    "get_direct_reports": ("Employee", retrieval.get_direct_reports, "Read an employee's direct reports."),
    "get_employee_organization": (
        "Employee", retrieval.get_employee_organization, "Read the employee's recorded department and base office.",
    ),
    "get_project_staffing": ("Project", retrieval.get_project_staffing, "Read recorded project staffing and ownership."),
    "get_project_dependencies": (
        "Project", retrieval.get_project_dependencies, "Read immediate project prerequisites and dependents.",
    ),
    "get_project_context": (
        "Project", retrieval.get_project_context, "Read project details, ownership, clients, technologies, and requirements.",
    ),
    "get_recorded_skill_coverage": (
        "Project", retrieval.get_recorded_skill_coverage, "Read recorded skill coverage for a project's requirements.",
    ),
    "get_department_organization": (
        "Department", retrieval.get_department_organization, "Read a department's leader, members, offices, and projects.",
    ),
}


def _object(properties: dict) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


_RETRIEVAL_SPECS = {
    name: ToolSpec(name, description, _object({
        "reference_kind": {
            "type": "string",
            "enum": ["id", "entity_ref"] if label == "Department" else ["id", "full_name", "entity_ref"],
            "description": "Use an authorized exact ID, complete name where allowed, or delivered entity reference.",
        },
        "reference": {"type": "string", "description": "The literal reference for the authorized target."},
    }))
    for name, (label, _, description) in _RETRIEVAL.items()
}
RETRIEVAL_TOOLS = deepcopy(tuple(_RETRIEVAL_SPECS.values()))


def retrieval_operations(label: AnchorLabel) -> tuple[str, ...]:
    """Return the specialized operations compatible with an anchor label."""
    return tuple(name for name, (anchor, _, _) in _RETRIEVAL.items() if anchor == label)


class TerminalStatus(StrEnum):
    ANSWERED = "answered"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    NEEDS_CLARIFICATION = "needs_clarification"
    UNSUPPORTED = "unsupported"


class TerminalMode(StrEnum):
    NORMAL = "normal"
    EXCERPTS = "excerpts"


_SUBMIT_SPEC = ToolSpec(
    SUBMIT_ANSWER,
    "Finalize in the application-specified mode. In normal mode use one independently checkable claim "
    "per statement and cite its delivered evidence. In excerpt mode select delivered evidence references "
    "only. Use empty lists for a non-answer.",
    _object({
        "status": {"type": "string", "enum": [status.value for status in TerminalStatus]},
        "statements": {"type": "array", "items": _object({
            "text": {"type": "string"},
            "evidence_refs": {"type": "array", "items": {"type": "string"}},
        })},
        "excerpt_refs": {"type": "array", "items": {"type": "string"}},
    }),
)
SUBMIT_ANSWER_TOOL = deepcopy(_SUBMIT_SPEC)


class ToolValidationError(ValueError):
    """A tool call failed application validation."""


@dataclass(frozen=True)
class TargetIntent:
    """A target independently authorized by the caller for one retrieval tool."""

    tool: str
    label: AnchorLabel
    reference_kind: ReferenceKind
    reference: str


def _arguments(call: ToolCall, spec: ToolSpec) -> dict:
    try:
        if type(call.id) is not str or not call.id.strip():
            raise ValueError
        call.id.encode("utf-8")
        return validate_tool_arguments(call.name, call.arguments, (spec,))
    except (ProviderError, ValueError):
        raise ToolValidationError("Invalid tool call.") from None


def suggest_targets(
    session: Session, label: Literal["Employee", "Project"], text: str,
) -> rm.EntitySuggestionsResult:
    """Return choices to the application for explicit user selection."""
    try:
        return retrieval.suggest_entities(session, label, text)
    except ValueError:
        raise ToolValidationError("Invalid suggestion reference.") from None


def candidate_matches(candidate: rm.EntityCandidate, label: str) -> bool:
    """Require the displayed profile and the selectable identity to describe the same entity."""
    identity = candidate.identity
    if identity.label != label:
        return False
    summary = candidate.summary
    if label == "Employee" and isinstance(summary, rm.EmployeeSummary):
        return summary.employee_id == identity.business_id
    return label == "Project" and isinstance(summary, rm.ProjectSummary) and summary.project_id == identity.business_id


def confirm_choice(
    tool: str,
    result: rm.EntitySuggestionsResult | rm.EntityResolutionResult,
    selection: rm.EntityIdentity,
) -> TargetIntent:
    """Bind the user's explicit selection to an exact ID for the requested tool."""
    if (
        tool not in _RETRIEVAL
        or result.status not in (
            rm.EntitySuggestionsStatus.SUGGESTIONS, rm.EntityResolutionStatus.AMBIGUOUS,
            rm.EntityResolutionStatus.FOUND,
        )
        or (result.status == rm.EntityResolutionStatus.FOUND and len(result.candidates) != 1)
        or _RETRIEVAL[tool][0] != selection.label
        or not any(
            candidate.identity == selection and candidate_matches(candidate, selection.label)
            for candidate in result.candidates
        )
    ):
        raise ToolValidationError("Selection is not an available target.")
    return TargetIntent(tool, selection.label, "id", selection.business_id)


def retrieval_target(call: ToolCall) -> TargetIntent:
    """Parse a requested target without authorizing it."""
    if type(call.name) is not str or call.name not in _RETRIEVAL:
        raise ToolValidationError("Unknown retrieval tool.")
    args = _arguments(call, _RETRIEVAL_SPECS[call.name])
    return TargetIntent(call.name, _RETRIEVAL[call.name][0], args["reference_kind"], args["reference"])


def _validate_retrieval_identity(
    result: RetrievalResult,
    expected: rm.EntityIdentity,
) -> None:
    """Verify that a successful retrieval belongs to the authorized identity."""
    if result.lookup != rm.LookupStatus.FOUND:
        return

    actual: rm.EntityIdentity | None = None

    if isinstance(result, rm.DirectReportsResult):
        if result.manager is not None:
            actual = rm.EntityIdentity(
                "Employee", result.manager.employee_id
            )
    elif isinstance(result, (
        rm.EmployeeProjectsResult,
        rm.EmployeeSkillsResult,
        rm.EmployeeTechnologiesResult,
        rm.ManagementChainResult,
        rm.EmployeeOrganizationResult,
    )):
        if result.employee is not None:
            actual = rm.EntityIdentity(
                "Employee", result.employee.employee_id
            )
    elif isinstance(result, (
        rm.ProjectStaffingResult,
        rm.ProjectDependenciesResult,
        rm.ProjectContextResult,
        rm.RecordedSkillCoverageResult,
    )):
        if result.project is not None:
            actual = rm.EntityIdentity(
                "Project", result.project.project_id
            )
    elif isinstance(result, rm.DepartmentOrganizationResult):
        if result.department is not None:
            actual = rm.EntityIdentity(
                "Department", result.department.department_id
            )

    if actual != expected:
        raise ToolValidationError(
            "Retrieval result conflicts with the authorized identity."
        )


class QuestionReader(Protocol):
    def resolve(self, label: str, reference: str, *, match_by: str) -> rm.EntityResolutionResult: ...
    def suggest(self, label: str, text: str) -> rm.EntitySuggestionsResult: ...
    def read(self, tool: str, identifier: str) -> RetrievalResult | ScopedResult: ...


@dataclass(frozen=True)
class LocalReader:
    session: Session

    def resolve(self, label, reference, *, match_by):
        return retrieval.resolve_entity(self.session, label, reference, match_by=match_by)

    def suggest(self, label, text):
        return suggest_targets(self.session, label, text)

    def read(self, tool, identifier):
        return _RETRIEVAL[tool][1](self.session, identifier)


def dispatch_retrieval(
    session: Session, call: ToolCall, *, intent: TargetIntent | None, evidence: EvidenceLedger,
    resolve: Callable[..., rm.EntityResolutionResult] | None = None,
    before_read: Callable[[rm.EntityIdentity], None] | None = None,
    reader: QuestionReader | None = None,
) -> RetrievalResult | rm.EntityResolutionResult | ScopedResult:
    """Dispatch an authorized target or return its unresolved identity result."""
    target = retrieval_target(call)
    if target != intent:
        raise ToolValidationError("The retrieval target is not authorized.")
    if reader is None:
        reader = LocalReader(session)
    label, kind, reference = target.label, target.reference_kind, target.reference
    if kind == "entity_ref":
        identity = evidence.resolve_entity_ref(reference)
        if identity is None or identity.label != label:
            raise ToolValidationError("Invalid delivered entity reference.")
        kind, reference = "id", identity.business_id
    if label == "Department":
        try:
            retrieval._validate_id(reference, "department_id")
        except ValueError:
            raise ToolValidationError("Invalid retrieval reference.") from None
    else:
        try:
            resolved = (resolve(session, label, reference, match_by=kind) if resolve is not None
                        else reader.resolve(label, reference, match_by=kind))
        except ValueError:
            raise ToolValidationError("Invalid retrieval reference.") from None
        if resolved.status != rm.EntityResolutionStatus.FOUND:
            return resolved
        if len(resolved.candidates) != 1 or not candidate_matches(resolved.candidates[0], label):
            raise ToolValidationError("Invalid resolved identity.")
        if kind == "id" and resolved.candidates[0].identity.business_id != reference:
            raise ToolValidationError("Invalid resolved identity.")
        reference = resolved.candidates[0].identity.business_id

    expected = rm.EntityIdentity(label, reference)
    if before_read is not None:
        before_read(expected)

    result = reader.read(call.name, reference)
    if isinstance(result, ScopedResult):
        source = result.provenance
        if source is None or (source.request.operation.value, source.request.label, source.request.identifier) != (
            call.name, expected.label, expected.business_id,
        ):
            raise ToolValidationError("Invalid scoped retrieval.")
    else:
        _validate_retrieval_identity(result, expected)
    return result


@dataclass(frozen=True)
class TerminalContext:
    mode: TerminalMode
    clarification_required: bool = False
    outside_capabilities: bool = False

    @classmethod
    def from_omission_relevance(cls, relevant: bool | None) -> "TerminalContext":
        """Use excerpts for relevant or uncertain omissions as assessed by the caller."""
        return cls(TerminalMode.NORMAL if relevant is False else TerminalMode.EXCERPTS)


@dataclass(frozen=True)
class AnswerStatement:
    text: str
    evidence_refs: tuple[str, ...]


@dataclass(frozen=True)
class ValidatedSubmission:
    status: TerminalStatus
    mode: TerminalMode
    statements: tuple[AnswerStatement, ...] = ()
    excerpts: tuple[str, ...] = ()
    excerpt_refs: tuple[str, ...] = ()

    @classmethod
    def from_statements(cls, statements: tuple[AnswerStatement, ...], evidence: EvidenceLedger) -> "ValidatedSubmission":
        # Citations select records. The provider's prose has no independent factual validation.
        refs = tuple(dict.fromkeys(ref for statement in statements for ref in statement.evidence_refs))
        return cls(TerminalStatus.ANSWERED, TerminalMode.NORMAL, statements, excerpts=evidence.excerpts(refs))


def _citations(references: list[str], evidence: EvidenceLedger) -> tuple[str, ...]:
    if (
        not references or len(set(references)) != len(references)
        or any(not evidence.has_citation(ref) for ref in references)
    ):
        raise ToolValidationError("Invalid delivered evidence citations.")
    return tuple(references)


def validate_submission(
    call: ToolCall, evidence: EvidenceLedger, *, context: TerminalContext,
) -> ValidatedSubmission:
    args = _arguments(call, _SUBMIT_SPEC)
    status = TerminalStatus(args["status"])
    statements, excerpt_refs = args["statements"], args["excerpt_refs"]
    mode = context.mode
    if mode not in (TerminalMode.NORMAL, TerminalMode.EXCERPTS):
        raise ToolValidationError("Invalid terminal mode.")

    if mode == TerminalMode.EXCERPTS:
        if (
            statements or status not in (TerminalStatus.ANSWERED, TerminalStatus.INSUFFICIENT_EVIDENCE)
            or (status == TerminalStatus.ANSWERED and (context.clarification_required or context.outside_capabilities))
        ):
            raise ToolValidationError("Invalid excerpt submission.")
        if status == TerminalStatus.ANSWERED:
            references = _citations(excerpt_refs, evidence)
            return ValidatedSubmission(status, mode, excerpts=evidence.excerpts(references), excerpt_refs=references)
    elif status == TerminalStatus.ANSWERED:
        if (
            not statements or excerpt_refs or context.clarification_required or context.outside_capabilities
            or any(not statement["text"].strip() for statement in statements)
        ):
            raise ToolValidationError("Invalid answer statements.")
        validated = tuple(
            AnswerStatement(statement["text"], _citations(statement["evidence_refs"], evidence))
            for statement in statements
        )
        return ValidatedSubmission.from_statements(validated, evidence)

    if statements or excerpt_refs:
        raise ToolValidationError("A non-answer cannot contain factual output.")
    if (
        (status == TerminalStatus.NEEDS_CLARIFICATION and not context.clarification_required)
        or (status == TerminalStatus.UNSUPPORTED and not context.outside_capabilities)
    ):
        raise ToolValidationError("Terminal status lacks caller authorization.")
    return ValidatedSubmission(status, mode)


def render_partial(submission: ValidatedSubmission) -> str:
    if submission.mode != TerminalMode.EXCERPTS or submission.status != TerminalStatus.ANSWERED or not submission.excerpts:
        raise ToolValidationError("Submission does not contain validated excerpts.")
    return "Partial answer\n" + "\n".join(f"- {excerpt}" for excerpt in submission.excerpts)


def render_submission(submission: ValidatedSubmission) -> str:
    if submission.status == TerminalStatus.ANSWERED:
        if submission.mode == TerminalMode.EXCERPTS:
            return render_partial(submission)
        if not submission.excerpts:
            raise ToolValidationError("Missing evidence for answer.")
        return "\n".join(f"- {line}" for line in submission.excerpts)
    return {
        TerminalStatus.INSUFFICIENT_EVIDENCE: "The available evidence is insufficient to answer the question.",
        TerminalStatus.NEEDS_CLARIFICATION: "Please clarify the intended target or request.",
        TerminalStatus.UNSUPPORTED: "That request is outside the available retrieval capabilities.",
    }[submission.status]
