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
from graphrag.retrieval_validation import (
    RetrievalResult,
    RetrievalSemanticError,
    validate_retrieval_semantics,
)

MAX_RECORDS = 20
MAX_TOOL_BYTES = 4_096
MAX_QUESTION_BYTES = 12_288
MAX_TEXT_BYTES = 256
BUDGET_EXHAUSTED = "evidence_budget_exhausted"

_CITATION_SLOT = "E." + "0" * 22 + ".0000"
_ENTITY_SLOT = "N." + "0" * 22 + ".0000"
_JSON = dict[str, Any]


class EvidenceProjectionError(ValueError):
    """A result cannot be represented in the evidence contract."""


class _UnprojectableIdentity(ValueError):
    pass


def _encode(payload: _JSON) -> bytes:
    try:
        return json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (ValueError, TypeError):
        raise EvidenceProjectionError("Invalid evidence value.") from None


def _identity(identity: rm.EntityIdentity) -> _JSON:
    try:
        size = len(identity.business_id.encode("utf-8"))
    except UnicodeEncodeError:
        raise _UnprojectableIdentity from None
    if not 0 < size <= MAX_TEXT_BYTES:
        raise _UnprojectableIdentity
    return {"label": identity.label, "business_id": identity.business_id, "entity_ref": _ENTITY_SLOT}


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

    @property
    def payload(self) -> _JSON:
        return json.loads(self._encoded)


def prepare_evidence(result: RetrievalResult) -> PreparedEvidence:
    try:
        validate_retrieval_semantics(result)
    except RetrievalSemanticError:
        raise EvidenceProjectionError(
            "Retrieval result contains inconsistent semantic evidence."
        ) from None

    singletons, collections, source_flags = _layout(result)
    application_flags = dict.fromkeys((*singletons, *collections), False)
    records = []
    for collection, item in _ordered_facts(singletons, collections):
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
        "lookup": str(result.lookup),
        "issues": [{"code": str(issue.code), "count": issue.count} for issue in getattr(result, "issues", ())],
        "source_truncated": source_flags,
        "application_truncated": application_flags,
    }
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
    return PreparedEvidence(_encode(payload), candidate_pool, result.rejected_collections)


@dataclass(frozen=True)
class StagedEvidence:
    call_id: str
    name: str
    _encoded: bytes
    diagnostic_omissions: frozenset[str] = frozenset()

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
        if payload.get("termination") == rm.ChainTermination.MISSING_MANAGER:
            collections.add("hops")
        assessment = payload.get("assessment")
        if assessment in (rm.CoverageAssessment.INDETERMINATE, rm.CoverageAssessment.REQUIREMENT_LIMIT):
            collections.update(("requirements", "candidates"))
        return frozenset(collections)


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
        self._citations: dict[str, tuple[_JSON, _JSON]] = {}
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
        self._check_stage(call)
        encoded = _encode({"status": status})
        if len(encoded) <= min(MAX_TOOL_BYTES, self.remaining_bytes):
            self._staged = StagedEvidence(call.id, call.name, encoded)
        return self._staged

    def stage_result(
        self, call: ToolCall, prepared: PreparedEvidence, *, target_corrected: bool = False,
    ) -> StagedEvidence | EvidenceLimit:
        self._check_stage(call)
        metadata = json.loads(prepared._candidate_pool)
        records = metadata.pop("records")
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
        self._staged = StagedEvidence(call.id, call.name, encoded, prepared._diagnostic_omissions)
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
        for row in metadata.pop("records", ()):
            self._citations[row["evidence_ref"]] = (row, metadata)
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

    def excerpts(self, references: tuple[str, ...]) -> tuple[str, ...]:
        if any(ref not in self._citations for ref in references):
            raise EvidenceProjectionError("Excerpt reference is not delivered evidence.")
        selected = set(references)
        return tuple(_excerpt(row, metadata) for ref, (row, metadata) in self._citations.items() if ref in selected)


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


def _excerpt(row: _JSON, metadata: _JSON) -> str:
    caveats = []
    for field in ("termination", "assessment"):
        if metadata.get(field) is not None:
            caveats.append(f"source {field}: {metadata[field]}")
    for field, label in (("source_truncated", "source"), ("application_truncated", "display")):
        truncated = ", ".join(key for key, value in metadata[field].items() if value)
        if truncated:
            caveats.append(f"{label} omissions: {truncated}")
    if row["text_clipped"]:
        caveats.append("text clipped")
    if metadata["issues"]:
        issues = ", ".join(f"{issue['code']} ({issue['count']})" for issue in metadata["issues"])
        caveats.append(f"retrieval issues: {issues}")
    caveat_text = f" ({'; '.join(caveats)})" if caveats else ""
    return f"[{row['evidence_ref']}] {row['collection'].replace('_', ' ')}: {_describe_fact(row['fact'])}{caveat_text}"
