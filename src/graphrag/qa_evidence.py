"""Provider-neutral evidence projection, selection, and question-local references."""

from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date
from itertools import repeat, zip_longest
import json
from secrets import token_urlsafe
from typing import Any, Literal

from graphrag.llm.contracts import ToolCall, ToolResult
from graphrag import retrieval_models as rm
from graphrag.authorization import projections as scoped
from graphrag.authorization.contracts import ApprovedSummary, HistoricalSummary, InformationClass, Operation
from graphrag.retrieval_validation import (
    RetrievalResult,
    RetrievalSemanticError,
    validate_retrieval_semantics,
    validate_management_prefix,
    validate_context_edges,
    validate_staffing_edges,
)

MAX_RECORDS = 20
MAX_TOOL_BYTES = 4_096
MAX_QUESTION_BYTES = 12_288
MAX_TEXT_BYTES = 256
BUDGET_EXHAUSTED = "evidence_budget_exhausted"

_CITATION_SLOT = "E." + "0" * 22 + ".0000"
_ENTITY_SLOT = "N." + "0" * 22 + ".0000"
_JSON = dict[str, Any]

_ISSUE_COLLECTIONS = {
    rm.IssueCode.LEADER_MEMBERSHIP_MISMATCH: "members",
    rm.IssueCode.MISSING_ASSIGNMENT: "assignments",
    rm.IssueCode.MISSING_BASE_OFFICE: "office",
    rm.IssueCode.MISSING_DEPARTMENT: "department",
    rm.IssueCode.MISSING_DEPARTMENT_LEADER: "leader",
    rm.IssueCode.MISSING_DEPARTMENT_OFFICE: "offices",
    rm.IssueCode.MISSING_MANAGER: "manager",
    rm.IssueCode.MISSING_MANAGER_ASSIGNMENT: "manager",
    rm.IssueCode.MISSING_OWNER: "owner",
    rm.IssueCode.MISSING_REQUIREMENTS: "requirements",
    rm.IssueCode.MISSING_TECHNOLOGIES_USED: "technologies",
}
_PROJECT_CONTEXT_ABSENCES = frozenset({
    rm.IssueCode.MISSING_REQUIREMENTS,
    rm.IssueCode.MISSING_TECHNOLOGIES_USED,
})


def _issue_matches(code: str, collections: frozenset[str]) -> bool:
    return _ISSUE_COLLECTIONS.get(code) in collections


def _confirmed_absence(code: str, empty_collections: tuple[str, ...]) -> bool:
    return code in _PROJECT_CONTEXT_ABSENCES and _ISSUE_COLLECTIONS[code] in empty_collections


class EvidenceProjectionError(ValueError):
    """A result cannot be represented in the evidence contract."""


class _UnprojectableIdentity(ValueError):
    pass


def _encode(payload: _JSON) -> bytes:
    try:
        return json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (ValueError, TypeError):
        raise EvidenceProjectionError("Invalid evidence value.") from None


def _business_id(value: str) -> str:
    """Omit the entire fact if its identifier cannot be represented exactly."""
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise _UnprojectableIdentity from None
    if not 0 < size <= MAX_TEXT_BYTES:
        raise _UnprojectableIdentity
    return value


def _identity(identity: rm.EntityIdentity) -> _JSON:
    return {"label": identity.label, "business_id": _business_id(identity.business_id), "entity_ref": _ENTITY_SLOT}


def _edge(edge: rm.EdgeEvidence) -> _JSON:
    return {
        "source": _identity(edge.source),
        "relationship_type": edge.relationship_type,
        "target": _identity(edge.target),
    }


def _summary(summary: object, *, anchor: bool = False) -> _JSON:
    match summary:
        case rm.EmployeeSummary(employee_id, first_name, last_name, job_title):
            identity = rm.EntityIdentity("Employee", employee_id)
            fields = {"first_name": first_name, "last_name": last_name, "job_title": job_title}
        case rm.ProjectSummary(project_id, name, status):
            identity = rm.EntityIdentity("Project", project_id)
            fields = {"name": name, "status": str(status)}
        case rm.DepartmentSummary(department_id, name):
            identity = rm.EntityIdentity("Department", department_id)
            fields = {"name": name}
        case rm.OfficeSummary(office_id, name, city, country):
            identity = rm.EntityIdentity("Office", office_id)
            fields = {"name": name, "city": city, "country": country}
        case _:
            raise EvidenceProjectionError("Unsupported evidence summary.")
    if anchor:
        return {"identity": _identity(identity), **fields}
    return fields


def _dates(start: date | None, end: date | None) -> _JSON:
    return {
        "start_date": start.isoformat() if start is not None else None,
        "end_date": end.isoformat() if end is not None else None,
    }


def _fact(item: object) -> _JSON:
    match item:
        case (rm.ProjectSummary() as project, scoped.RosterEntry(employee, role)):
            edge = rm.EdgeEvidence(rm.EntityIdentity("Employee", employee.employee_id), "WORKS_ON",
                                   rm.EntityIdentity("Project", project.project_id))
            return {"employee": _summary(employee), "role": role, "edge": _edge(edge)}
        case scoped.Client(identifier, name, industry, country):
            return {"identity": _identity(rm.EntityIdentity("Client", identifier)), "name": name,
                    **{k: v for k, v in (("industry", industry), ("country", country)) if v is not None}}
        case scoped.ProjectContext() as context:
            return {"identity": _identity(rm.EntityIdentity("Project", context.project.project_id)),
                    **{k: v for k, v in (("description", context.description), ("priority", context.priority),
                                         *_dates(context.start_date, context.end_date).items()) if v is not None}}
        case ApprovedSummary(product, _, HistoricalSummary(identifier, name, status)):
            return {"product": product.value, "project_id": _business_id(identifier),
                    "name": name, "status": status.value}
        case ApprovedSummary(product, _, value, skill):
            return {"product": product.value, "value": value,
                    **({"skill_id": _business_id(skill)} if skill is not None else {})}
        case rm.ProjectAssignment(employee, role, allocation, start, end, edge):
            return {"employee": _summary(employee), "role": role, "allocation_percentage": allocation,
                    **_dates(start, end), "edge": _edge(edge)}
        case rm.EmployeeProjectAssignment(project, role, allocation, start, end, edge):
            return {"project": _summary(project), "role": role, "allocation_percentage": allocation,
                    **_dates(start, end), "edge": _edge(edge)}
        case rm.EmployeeSkill(_, name, category, proficiency, years, edge):
            return {"name": name, "category": category, "proficiency": str(proficiency),
                    "years_experience": years, "edge": _edge(edge)}
        case rm.EmployeeTechnology(_, name, category, years, edge):
            return {"name": name, "category": category, "years_experience": years, "edge": _edge(edge)}
        case rm.ProjectOwnership(department, edge) | rm.EmployeeDepartment(department, edge):
            return {"department": _summary(department), "edge": _edge(edge)}
        case (rm.ProjectManagement(employee, edge) | rm.DirectReport(employee, edge)
              | rm.DepartmentLeader(employee, edge) | rm.DepartmentMember(employee, edge)
              | rm.ManagementHop(employee, edge)):
            return {"employee": _summary(employee), "edge": _edge(edge)}
        case rm.EmployeeBaseOffice(office, edge) | rm.DepartmentOffice(office, edge):
            return {"office": _summary(office), "edge": _edge(edge)}
        case rm.DepartmentProject(project, edge) | rm.ProjectDependency(project, edge):
            return {"project": _summary(project), "edge": _edge(edge)}
        case (rm.ProjectSummary() as project, rm.ProjectDetails(description, priority, start, end)):
            return {"identity": _identity(rm.EntityIdentity("Project", project.project_id)),
                    "description": description, "priority": str(priority) if priority is not None else None,
                    **_dates(start, end)}
        case rm.ProjectClient(_, name, industry, country, edge):
            return {"name": name, "industry": industry, "country": country, "edge": _edge(edge)}
        case rm.ProjectTechnology(_, name, category, edge):
            return {"name": name, "category": category, "edge": _edge(edge)}
        case rm.SkillRequirement(_, name, proficiency, edge):
            return {"skill_name": name, "required_proficiency": str(proficiency), "edge": _edge(edge)}
        case (rm.EmployeeSummary() | rm.ProjectSummary() | rm.DepartmentSummary()):
            return _summary(item, anchor=True)
        case (rm.EmployeeSummary() as employee, rm.SkillCoverageEvidence(requirement, proficiency, edge)):
            return {
                "employee": _summary(employee),
                "skill_name": requirement.skill_name,
                "required_proficiency": str(requirement.required_proficiency),
                "recorded_proficiency": str(proficiency),
                "requirement_edge": _edge(requirement.evidence),
                "recorded_edge": _edge(edge),
            }
    raise EvidenceProjectionError("Unsupported evidence record.")


def _clip_text(fields: _JSON) -> bool:
    clipped = False
    for key, value in fields.items():
        if isinstance(value, dict):
            clipped |= _clip_text(value)
        elif isinstance(value, str):
            try:
                encoded = value.encode("utf-8")
            except UnicodeEncodeError:
                raise EvidenceProjectionError("Invalid evidence text.") from None
            if len(encoded) > MAX_TEXT_BYTES:
                fields[key] = encoded[:MAX_TEXT_BYTES].decode("utf-8", errors="ignore")
                clipped = True
    return clipped


def _layout(result: RetrievalResult) -> tuple[dict[str, object], dict[str, Iterable[object]], dict[str, bool]]:
    """Return ordered singleton facts, collections, and source truncation by collection."""
    match result:
        case rm.EmployeeProjectsResult():
            return {"anchor": result.employee}, {"assignments": result.assignments}, {"assignments": result.truncated}
        case rm.EmployeeSkillsResult():
            return {"anchor": result.employee}, {"skills": result.skills}, {"skills": result.truncated}
        case rm.EmployeeTechnologiesResult():
            return {"anchor": result.employee}, {"technologies": result.technologies}, {
                "technologies": result.truncated}
        case rm.DirectReportsResult():
            return {"anchor": result.manager}, {"reports": result.reports}, {"reports": result.truncated}
        case rm.ManagementChainResult():
            return {"anchor": result.employee}, {"hops": result.hops}, {
                "hops": result.termination == rm.ChainTermination.DEPTH_LIMIT}
        case rm.EmployeeOrganizationResult():
            return {"anchor": result.employee, "department": result.department, "office": result.office}, {}, {}
        case rm.DepartmentOrganizationResult():
            return {"anchor": result.department, "leader": result.leader}, {
                "members": result.members, "offices": result.offices, "projects": result.projects,
            }, {
                "members": result.members_truncated, "offices": result.offices_truncated,
                "projects": result.projects_truncated,
            }
        case rm.ProjectStaffingResult():
            return {"anchor": result.project, "owner": result.owner, "manager": result.manager}, {
                "assignments": result.assignments,
            }, {"assignments": result.truncated}
        case rm.ProjectDependenciesResult():
            return {"anchor": result.project}, {
                "prerequisites": result.prerequisites, "dependents": result.dependents,
            }, {
                "prerequisites": result.prerequisites_truncated, "dependents": result.dependents_truncated,
            }
        case rm.ProjectContextResult():
            details = (result.project, result.details) if result.details is not None else None
            return {"anchor": result.project, "details": details, "owner": result.owner}, {
                "clients": result.clients, "technologies": result.technologies, "requirements": result.requirements,
            }, {
                "clients": result.clients_truncated, "technologies": result.technologies_truncated,
                "requirements": result.requirements_truncated,
            }
        case rm.RecordedSkillCoverageResult():
            proofs = ((candidate.employee, skill) for candidate in result.candidates for skill in candidate.skills)
            return {"anchor": result.project}, {"requirements": result.requirements, "candidates": proofs}, {
                "requirements": result.assessment == rm.CoverageAssessment.REQUIREMENT_LIMIT,
                "candidates": result.truncated,
            }
    raise EvidenceProjectionError("Unsupported retrieval result.")


def _ordered_facts(
    singletons: dict[str, object], collections: dict[str, Iterable[object]],
) -> Iterator[tuple[str, object]]:
    yield from ((key, item) for key, item in singletons.items() if item is not None)
    for row in zip_longest(*(zip(repeat(key), items) for key, items in collections.items())):
        yield from (entry for entry in row if entry is not None)


def _select(metadata: _JSON, records: list[_JSON], limit: int) -> _JSON | None:
    """Select whole records and account for the exact resulting envelope each time."""
    omitted = Counter(row["collection"] for row in records)
    prior = metadata["application_truncated"]
    kept = []

    def envelope() -> _JSON:
        return {
            **metadata,
            "application_truncated": {key: value or omitted[key] > 0 for key, value in prior.items()},
            "records": kept,
        }

    if len(_encode(envelope())) > limit:
        return None
    hops_blocked = False
    for row in records:
        if len(kept) == MAX_RECORDS:
            break
        collection = row["collection"]
        if collection == "hops" and hops_blocked:
            continue
        kept.append(row)
        omitted[collection] -= 1
        if len(_encode(envelope())) > limit:
            kept.pop()
            omitted[collection] += 1
            hops_blocked |= collection == "hops"
    return envelope()


@dataclass(frozen=True)
class PreparedEvidence:
    _encoded: bytes
    _candidate_pool: bytes = field(repr=False)
    _diagnostic_omissions: frozenset[str]
    _empty_collections: tuple[str, ...] = ()

    @property
    def payload(self) -> _JSON:
        return json.loads(self._encoded)


_SCOPED_TYPES = {
    Operation.PROJECTS: rm.EmployeeProjectsResult, Operation.SKILLS: rm.EmployeeSkillsResult,
    Operation.TECHNOLOGIES: rm.EmployeeTechnologiesResult, Operation.ORGANIZATION: rm.EmployeeOrganizationResult,
    Operation.REPORTS: rm.DirectReportsResult, Operation.CHAIN: scoped.ReportingPath,
    Operation.DEPARTMENT: rm.DepartmentOrganizationResult, Operation.STAFFING: scoped.Staffing,
    Operation.CONTEXT: scoped.ProjectContext, Operation.COVERAGE: scoped.RecordedMatches,
    Operation.DEPENDENCIES: rm.ProjectDependenciesResult,
}


def _scoped_layout(response: scoped.ScopedResult):
    value = response.value
    if (type(response.provenance) is not scoped.Provenance
            or type(response.provenance.classification) is not InformationClass
            or type(value) is not _SCOPED_TYPES.get(response.provenance.request.operation)):
        raise EvidenceProjectionError("Unsupported scoped result.")
    request = response.provenance.request
    if isinstance(value, scoped.ReportingPath):
        validate_management_prefix(value.employee, value.hops)
        singles, groups, flags = {"anchor": value.employee}, {"hops": value.hops}, {"hops": value.truncated}
    elif isinstance(value, scoped.Staffing):
        singles = {"anchor": value.project, "owner": value.owner, "manager": value.manager}
        assignments = tuple((value.project, a) if type(a) is scoped.RosterEntry else a for a in value.assignments)
        groups, flags = {"assignments": assignments}, {"assignments": value.truncated}
        if any(type(a) not in (rm.ProjectAssignment, scoped.RosterEntry) or type(a.employee) is not rm.EmployeeSummary
               for a in value.assignments):
            raise EvidenceProjectionError("Invalid roster.")
        validate_staffing_edges(value.project, value.owner, value.manager,
                                tuple(a for a in value.assignments if type(a) is rm.ProjectAssignment))
    elif isinstance(value, scoped.ProjectContext):
        singles = {"anchor": value.project, "details": value, "owner": value.owner}
        groups = {"clients": value.clients, "technologies": value.technologies, "requirements": value.requirements}
        flags = {"clients": value.clients_truncated, "technologies": value.technologies_truncated,
                 "requirements": value.requirements_truncated}
        if any(type(c) is not scoped.Client for c in value.clients):
            raise EvidenceProjectionError("Invalid scoped clients.")
        validate_context_edges(value.project, value.owner, value.technologies, value.requirements)
    elif isinstance(value, scoped.RecordedMatches):
        if any(type(c) is not rm.EmployeeSummary for c in value.candidates):
            raise EvidenceProjectionError("Invalid recorded match.")
        singles, groups, flags = {"anchor": value.project}, {"candidates": value.candidates}, {"candidates": value.truncated}
    else:
        validate_retrieval_semantics(value)
        singles, groups, flags = _layout(value)
    identity = _summary(singles["anchor"], anchor=True)["identity"]
    if (identity["label"], identity["business_id"]) != (request.label, request.identifier):
        raise EvidenceProjectionError("Invalid scoped anchor.")
    if response.summaries:
        if any(type(item) is not ApprovedSummary or item.anchor != request.identifier for item in response.summaries):
            raise EvidenceProjectionError("Invalid summary anchor.")
        groups["summaries"] = response.summaries
        flags["summaries"] = False
    return singles, groups, flags


def prepare_evidence(result: RetrievalResult | scoped.ScopedResult) -> PreparedEvidence:
    limited = isinstance(result, scoped.ScopedResult)
    try:
        if limited:
            singletons, collections, source_flags = _scoped_layout(result)
        else:
            validate_retrieval_semantics(result)
            singletons, collections, source_flags = _layout(result)
    except (RetrievalSemanticError, _UnprojectableIdentity):
        raise EvidenceProjectionError(
            "Retrieval result contains inconsistent semantic evidence."
        ) from None

    application_flags = dict.fromkeys((*singletons, *collections), False)
    records = []
    nonempty = set()
    for collection, item in _ordered_facts(singletons, collections):
        nonempty.add(collection)
        if collection == "hops" and application_flags[collection]:
            continue
        try:
            fact = _fact(item)
        except _UnprojectableIdentity:
            application_flags[collection] = True
            continue
        records.append({
            "collection": collection, "evidence_ref": _CITATION_SLOT,
            "fact": fact, "text_clipped": _clip_text(fact),
        })
    metadata = {
        "lookup": str(rm.LookupStatus.FOUND if limited else result.lookup),
        "issues": [{"code": str(issue.code), "count": issue.count} for issue in getattr(result, "issues", ())],
        "source_truncated": source_flags,
        "application_truncated": application_flags,
    }
    if limited:
        metadata["scope"] = "authorized_view_only"
    if isinstance(result, rm.ManagementChainResult):
        metadata["termination"] = result.termination.value if result.termination is not None else None
    if isinstance(result, rm.RecordedSkillCoverageResult):
        metadata["assessment"] = result.assessment.value if result.assessment is not None else None
    payload = _select(metadata, records, MAX_TOOL_BYTES)
    if payload is None:
        raise EvidenceProjectionError("Mandatory evidence metadata exceeds the per-tool budget.")
    # Keep the pre-selection flags and reference slots for an independent delivery selection.
    candidate_pool = _encode({**metadata, "records": records})
    for ordinal, row in enumerate(payload["records"], 1):
        row["evidence_ref"] = f"P.{ordinal:04d}"
    if limited:
        # A scoped empty collection cannot prove that the underlying graph is empty.
        return PreparedEvidence(_encode(payload), candidate_pool, frozenset())
    empty_collections = ()
    unscoped_issue = not result.rejected_collections and any(
        issue["code"] not in _ISSUE_COLLECTIONS for issue in metadata["issues"]
    )
    if (
        result.lookup == rm.LookupStatus.FOUND
        and metadata.get("termination", rm.ChainTermination.REACHED_CEO) == rm.ChainTermination.REACHED_CEO
        and metadata.get("assessment", rm.CoverageAssessment.ASSESSED) == rm.CoverageAssessment.ASSESSED
    ):
        empty_collections = tuple(
            key for key in collections
            if key not in nonempty and key not in result.rejected_collections and not source_flags.get(key)
            and (not unscoped_issue or (
                key == "candidates" and isinstance(result, rm.RecordedSkillCoverageResult)
            ))
            and not any(
                _ISSUE_COLLECTIONS.get(issue["code"]) == key
                and not (isinstance(result, rm.ProjectContextResult) and issue["code"] in _PROJECT_CONTEXT_ABSENCES)
                for issue in metadata["issues"]
            )
        )
    return PreparedEvidence(_encode(payload), candidate_pool, result.rejected_collections, empty_collections)


@dataclass(frozen=True)
class EvidenceView:
    citations: tuple[str, ...]
    anchor_ref: str | None
    display_name: str | None
    empty_collections: tuple[str, ...]
    missing_collections: tuple[str, ...]
    covered_collections: frozenset[str]


@dataclass(frozen=True)
class StagedEvidence:
    call_id: str
    name: str
    _encoded: bytes
    diagnostic_omissions: frozenset[str] = frozenset()
    empty_collections: tuple[str, ...] = ()

    @property
    def result(self) -> ToolResult:
        return ToolResult(self.call_id, self.name, json.loads(self._encoded))

    @property
    def size(self) -> int:
        return len(self._encoded)

    @property
    def entity_references(self) -> frozenset[str]:
        return frozenset(
            fields["entity_ref"]
            for row in self.result.payload.get("records", ())
            for fields in _identities(row["fact"])
        )

    @property
    def omitted_collections(self) -> frozenset[str]:
        """Expose omission signals for the caller's question-specific relevance decision."""
        payload = self.result.payload
        collections = set(self.diagnostic_omissions)
        collections.update(
            key for field in ("source_truncated", "application_truncated")
            for key, omitted in payload.get(field, {}).items() if omitted
        )
        collections.update(row["collection"] for row in payload.get("records", ()) if row["text_clipped"])
        if payload.get("termination") not in (None, rm.ChainTermination.REACHED_CEO):
            collections.add("hops")
        assessment = payload.get("assessment")
        if assessment in (rm.CoverageAssessment.INDETERMINATE, rm.CoverageAssessment.REQUIREMENT_LIMIT):
            collections.update(("requirements", "candidates"))
        return frozenset(collections)

    @property
    def topic_omissions(self) -> frozenset[str]:
        known = {
            _ISSUE_COLLECTIONS[issue["code"]]
            for issue in self.result.payload.get("issues", ()) if issue["code"] in _ISSUE_COLLECTIONS
            and not _confirmed_absence(issue["code"], self.empty_collections)
        }
        return self.omitted_collections | known

    def evidence_view(
        self, *, anchor: rm.EntityIdentity, collections: frozenset[str] | None = None,
    ) -> EvidenceView:
        rows = self.result.payload.get("records", ())
        anchor_ref = None
        name = None
        for row in rows:
            if row["collection"] != "anchor":
                continue
            fact = row["fact"]
            identity = fact["identity"]
            if (identity["label"], identity["business_id"]) != (anchor.label, anchor.business_id):
                continue
            anchor_ref = row["evidence_ref"]
            if not row["text_clipped"]:
                if anchor.label == "Employee":
                    name = f"{fact['first_name']} {fact['last_name']}".strip()
                else:
                    name = fact["name"].strip()
            break
        selected = tuple(row for row in rows if collections is None or row["collection"] in collections)
        omitted = self.topic_omissions
        empty = tuple(
            key for key in self.empty_collections
            if anchor_ref is not None and key not in omitted and (collections is None or key in collections)
        )
        supported = frozenset(row["collection"] for row in selected).union(empty)
        missing = () if collections is None else tuple(sorted(collections - supported))
        return EvidenceView(
            tuple(row["evidence_ref"] for row in selected), anchor_ref, name or None, empty, missing, supported - omitted,
        )


@dataclass(frozen=True)
class EvidenceLimit:
    prepared: PreparedEvidence
    status_result: StagedEvidence | None
    reason: str = BUDGET_EXHAUSTED


def _identities(value: _JSON) -> Iterator[_JSON]:
    if set(value) == {"label", "business_id", "entity_ref"}:
        yield value
        return
    for child in value.values():
        if isinstance(child, dict):
            yield from _identities(child)


class EvidenceLedger:
    """Track one question's immutable staged payloads and confirmed delivery."""

    def __init__(self, *, spent_bytes: int = 0) -> None:
        if not 0 <= spent_bytes <= MAX_QUESTION_BYTES:
            raise EvidenceProjectionError("Invalid evidence budget.")
        self._question = token_urlsafe(16)
        self._submitted: dict[str, StagedEvidence] = {}
        self._delivered: set[str] = set()
        self._citations: dict[str, tuple[_JSON, _JSON, frozenset[str]]] = {}
        self._entities: dict[str, rm.EntityIdentity] = {}
        self._entity_refs: dict[rm.EntityIdentity, str] = {}
        self._staged: StagedEvidence | None = None
        self._pending: StagedEvidence | None = None
        self._used_bytes = spent_bytes

    @property
    def spent_bytes(self) -> int:
        return self._used_bytes

    @property
    def remaining_bytes(self) -> int:
        return MAX_QUESTION_BYTES - self._used_bytes

    @property
    def has_delivered_evidence(self) -> bool:
        return bool(self._citations)

    def _check_stage(self, call: ToolCall) -> None:
        if self._staged is not None or self._pending is not None or call.id in self._submitted:
            raise EvidenceProjectionError("An evidence result is already outstanding or submitted.")

    def stage_status(
        self, call: ToolCall,
        status: Literal["evidence_budget_exhausted", "work_limit", "duplicate_retrieval", "retrieval_failed"],
    ) -> StagedEvidence | None:
        return self._stage_status(call, {"status": status})

    def stage_confirmed_duplicate(
        self, call: ToolCall, *, requested_name: str, target: rm.EntityIdentity, evidence: EvidenceView,
    ) -> StagedEvidence | None:
        payload = {
            "status": "duplicate_retrieval",
            "reused_evidence_ref": evidence.citations[0],
        }
        if evidence.display_name is None:
            payload["confirmed_target_id"] = target.business_id
        else:
            payload["confirmed_name"] = evidence.display_name
        if requested_name != evidence.display_name:
            payload["requested_name"] = requested_name
        return self._stage_status(call, payload)

    def _stage_status(self, call: ToolCall, payload: _JSON) -> StagedEvidence | None:
        self._check_stage(call)
        encoded = _encode(payload)
        if len(encoded) <= min(MAX_TOOL_BYTES, self.remaining_bytes):
            self._staged = StagedEvidence(call.id, call.name, encoded)
        return self._staged

    def stage_result(
        self, call: ToolCall, prepared: PreparedEvidence, *, target_corrected: bool = False,
        collections: frozenset[str] | None = None,
    ) -> StagedEvidence | EvidenceLimit:
        self._check_stage(call)
        metadata = json.loads(prepared._candidate_pool)
        records = metadata.pop("records")
        omissions = prepared._diagnostic_omissions
        empty = prepared._empty_collections
        if collections is not None:
            # Select from the full validated pool before either delivery budget is applied.
            allowed = collections | {"anchor"}
            records = [row for row in records if row["collection"] in allowed]
            for field in ("source_truncated", "application_truncated"):
                metadata[field] = {key: value for key, value in metadata[field].items() if key in allowed}
            metadata["issues"] = [
                issue for issue in metadata["issues"]
                if issue["code"] not in _ISSUE_COLLECTIONS or _issue_matches(issue["code"], allowed)
            ]
            omissions = omissions & allowed
            empty = tuple(key for key in empty if key in collections)
        if target_corrected:
            metadata["target_corrected"] = True
        limit = min(MAX_TOOL_BYTES, self.remaining_bytes)
        payload = _select(metadata, records, limit)
        if payload is None:
            return EvidenceLimit(prepared, self.stage_status(call, BUDGET_EXHAUSTED))

        entity_refs = dict(self._entity_refs)
        for ordinal, row in enumerate(payload["records"], len(self._citations) + 1):
            row["evidence_ref"] = f"E.{self._question}.{ordinal:04d}"
            for fields in _identities(row["fact"]):
                identity = rm.EntityIdentity(fields["label"], fields["business_id"])
                if identity not in entity_refs:
                    entity_refs[identity] = f"N.{self._question}.{len(entity_refs) + 1:04d}"
                fields["entity_ref"] = entity_refs[identity]
        encoded = _encode(payload)
        if len(encoded) > limit:
            raise EvidenceProjectionError("Final evidence exceeds the payload budget.")
        self._staged = StagedEvidence(
            call.id, call.name, encoded, omissions, empty,
        )
        return self._staged

    def mark_submitted(self, staged: StagedEvidence) -> None:
        if self._submitted.get(staged.call_id) is staged:
            return
        if staged is not self._staged:
            raise EvidenceProjectionError("Result does not belong to this evidence stage.")
        self._submitted[staged.call_id] = staged
        self._used_bytes += staged.size
        self._pending = staged
        self._staged = None

    def mark_delivered(self, staged: StagedEvidence) -> None:
        if self._submitted.get(staged.call_id) is staged and staged.call_id in self._delivered:
            return
        if self._pending is not staged:
            raise EvidenceProjectionError("Result was not submitted for delivery.")
        metadata = staged.result.payload
        # Keep confirmed absences available to scoped excerpts without changing the tool payload.
        metadata["confirmed_empty"] = staged.empty_collections
        for row in metadata.pop("records", ()):
            self._citations[row["evidence_ref"]] = (row, metadata, staged.diagnostic_omissions)
            for fields in _identities(row["fact"]):
                identity = rm.EntityIdentity(fields["label"], fields["business_id"])
                self._entities[fields["entity_ref"]] = identity
                self._entity_refs[identity] = fields["entity_ref"]
        self._delivered.add(staged.call_id)
        self._pending = None

    def resolve_entity_ref(self, reference: str) -> rm.EntityIdentity | None:
        return self._entities.get(reference)

    def has_citation(self, reference: str) -> bool:
        return reference in self._citations

    def delivered_evidence(
        self, call_id: str, *, anchor: rm.EntityIdentity, collections: frozenset[str] | None = None,
    ) -> EvidenceView | None:
        if call_id not in self._delivered:
            return None
        return self._submitted[call_id].evidence_view(anchor=anchor, collections=collections)

    def cited_identities(
        self, references: Iterable[str], *, related_to: rm.EntityIdentity | None = None,
    ) -> frozenset[rm.EntityIdentity]:
        identities: set[rm.EntityIdentity] = set()
        for ref in references:
            row = self._citations[ref][0]
            row_identities = {
                rm.EntityIdentity(fields["label"], fields["business_id"])
                for fields in _identities(row["fact"])
            }
            if related_to is None or related_to in row_identities:
                identities.update(row_identities)
        return frozenset(identities)

    def excerpts(
        self, references: tuple[str, ...], *, collections: frozenset[str] | None = None,
    ) -> tuple[str, ...]:
        return tuple(line for _, line in self.cited_excerpts(references, collections=collections))

    def collection_caveats(self, anchor_ref: str, collection: str) -> str:
        """Retain scoped diagnostics when a collection has no row of its own."""
        _, metadata, rejected = self._citations[anchor_ref]
        return _caveat_text(metadata, collections=frozenset({collection}), rejected=rejected)

    def cited_excerpts(
        self, references: tuple[str, ...], *, collections: frozenset[str] | None = None,
    ) -> tuple[tuple[str, str], ...]:
        """Return formatted records with their reference, in delivery order."""
        if any(ref not in self._citations for ref in references):
            raise EvidenceProjectionError("Excerpt reference is not delivered evidence.")
        selected = set(references)
        return tuple(
            (ref, _excerpt(row, metadata, collections=collections, rejected=rejected))
            for ref, (row, metadata, rejected) in self._citations.items() if ref in selected
        )


def display_text(value: str) -> str:
    # A CLI can show evidence without interpreting terminal control characters.
    return "".join(char if char.isprintable() else f"\\u{ord(char):04x}" for char in value)


def _describe_fact(fields: _JSON) -> str:
    if set(fields) == {"label", "business_id", "entity_ref"}:
        return f"{fields['label']} {display_text(fields['business_id'])}"
    if set(fields) == {"source", "relationship_type", "target"}:
        return (f"{_describe_fact(fields['source'])} —{fields['relationship_type']}→ "
                f"{_describe_fact(fields['target'])}")
    return "; ".join(
        f"{key.replace('_', ' ')}: {_describe_fact(value) if isinstance(value, dict) else display_text(str(value))}"
        for key, value in fields.items() if value is not None
    )


def _excerpt(
    row: _JSON, metadata: _JSON, *, collections: frozenset[str] | None, rejected: frozenset[str],
) -> str:
    caveats = _caveat_text(metadata, collections=collections, rejected=rejected, clipped=row["text_clipped"])
    return f"[{row['evidence_ref']}] {row['collection'].replace('_', ' ')}: {_describe_fact(row['fact'])}{caveats}"


def _caveat_text(
    metadata: _JSON, *, collections: frozenset[str] | None, rejected: frozenset[str], clipped: bool = False,
) -> str:
    caveats = []
    if metadata.get("scope") == "authorized_view_only":
        caveats.append("authorized view only")
    for field, topics in (("termination", {"hops"}), ("assessment", {"requirements", "candidates"})):
        if metadata.get(field) is not None and (collections is None or topics & collections):
            caveats.append(f"source {field}: {metadata[field]}")
    for field, label in (("source_truncated", "source"), ("application_truncated", "display")):
        truncated = ", ".join(
            key for key, value in metadata[field].items() if value and (collections is None or key in collections)
        )
        if truncated:
            caveats.append(f"{label} omissions: {truncated}")
    if clipped:
        caveats.append("text clipped")
    relevant_rejections = rejected if collections is None else collections & rejected
    if relevant_rejections:
        caveats.append(f"source rejected records: {', '.join(sorted(relevant_rejections))}")
    issues = ", ".join(
        f"{issue['code']} ({issue['count']})" for issue in metadata["issues"]
        if (collections is None or _issue_matches(issue["code"], collections))
        and not _confirmed_absence(issue["code"], metadata["confirmed_empty"])
    )
    if issues:
        caveats.append(f"retrieval issues: {issues}")
    return f" ({'; '.join(caveats)})" if caveats else ""
