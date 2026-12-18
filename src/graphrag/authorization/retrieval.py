"""Authorized reads for trusted Python integrations. Never dispatch through local tools."""

from collections.abc import Callable
from dataclasses import replace
from typing import Literal

from graphrag import graph_retriever as graph, retrieval_models as rm
from graphrag.audit import AuditEventType as Kind, AuditOutcome as Outcome, AuditReason as Reason
from graphrag.constraints import IdentityConstraintsError, verify_identity_constraints
from graphrag.identity import ExecutionMode, RequestContext
from graphrag.retrieval_validation import (
    RetrievalSemanticError, validate_management_prefix, validate_retrieval_semantics,
)

from .contracts import (
    AccessDenied, AccessPurpose, AuthoritySource, AuthorizationFacts, AuthorizationRequest,
    InformationClass as C, Operation as Op, _ResourceLimit,
)
from .permissions import LABELS
from .policy import AuthorizationDecision, authorize
from .published import BoundSession, _untimed
from .projections import (
    Client, ProjectContext, Provenance, RecordedMatches, ReportingPath, RosterEntry, ScopedResult, Staffing,
)


_READERS = {
    Op.PROJECTS: graph._employee_projects,
    Op.SKILLS: graph._employee_skills,
    Op.TECHNOLOGIES: graph._employee_technologies,
    Op.CHAIN: graph._management_chain,
    Op.REPORTS: graph._direct_reports,
    Op.ORGANIZATION: graph._employee_organization,
    Op.DEPARTMENT: graph._department_organization,
    Op.STAFFING: graph._project_staffing,
    Op.DEPENDENCIES: graph._project_dependencies,
    Op.CONTEXT: graph._project_context,
    Op.COVERAGE: graph._recorded_skill_coverage,
}


def _project(decision: AuthorizationDecision, result):
    if result.lookup != rm.LookupStatus.FOUND:
        raise AccessDenied()
    op, key = decision.request.operation, decision.request.identifier
    if LABELS[op] == "Project" and result.project.status not in ("active", "planned"):
        raise AccessDenied()
    if op == Op.CHAIN:
        return ReportingPath(result.employee, result.hops, result.termination == rm.ChainTermination.DEPTH_LIMIT)
    if op == Op.COVERAGE:
        if result.assessment != rm.CoverageAssessment.ASSESSED:
            raise AccessDenied()
        return RecordedMatches(result.project, tuple(c.employee for c in result.candidates), result.truncated)
    if op in (Op.STAFFING, Op.CONTEXT):
        owner = result.owner
        if owner and not decision.includes("owner", owner.department.department_id):
            owner = None
        if op == Op.STAFFING:
            manager = result.manager
            if manager and not decision.includes("manager", manager.employee.employee_id):
                manager = None
            assignments = tuple(
                a if decision.relationship_field("assignments", a.employee.employee_id, "allocation_percentage")
                else RosterEntry(a.employee, a.role)
                for a in result.assignments
            )
            return Staffing(result.project, owner, manager, assignments, result.truncated)
        details = result.details
        clients = tuple(Client(c.client_id, c.name, c.industry, c.country) for c in result.clients)
        return ProjectContext(
            result.project, owner, details.description, details.start_date, details.end_date,
            details.priority if decision.field("Project", key, "priority") else None,
            clients, result.technologies, result.requirements, result.clients_truncated,
            result.technologies_truncated, result.requirements_truncated,
        )

    # Diagnostics on the complete graph are private. Singletons must preserve
    # global cardinality validation before their visibility can be determined.
    result = replace(result, issues=(), rejected_collections=frozenset())
    if op == Op.ORGANIZATION:
        if result.department and not decision.includes("department", result.department.department.department_id):
            result = replace(result, department=None)
        if result.office and not decision.includes("office", result.office.office.office_id):
            result = replace(result, office=None)
    if op == Op.DEPARTMENT and result.leader and not decision.includes("leader", result.leader.employee.employee_id):
        result = replace(result, leader=None)
    return result


def _read_anchor(tx, decision):
    op, key = decision.request.operation, decision.request.identifier
    if op == Op.ORGANIZATION:
        result = _READERS[op](tx, key)
    elif op == Op.CONTEXT:
        result = _READERS[op](tx, key, include=decision.includes, client_field=decision.field)
    elif op == Op.CHAIN and key != decision.employee:
        result = graph._management_chain(
            tx, key, include=decision.includes, continue_from=(decision.team | decision.hr).__contains__,
        )
    elif op in (Op.PROJECTS, Op.STAFFING):
        result = _READERS[op](tx, key, include=decision.includes, on_date=decision.facts.business_date)
    elif op in (Op.DEPARTMENT, Op.DEPENDENCIES):
        result = _READERS[op](tx, key, include=decision.includes, current_only=True)
    else:
        result = _READERS[op](tx, key, include=decision.includes)
    try:
        if op == Op.CHAIN and result.lookup == rm.LookupStatus.FOUND and result.termination is None:
            validate_management_prefix(result.employee, result.hops)
        else:
            validate_retrieval_semantics(result)
    except RetrievalSemanticError:
        raise AccessDenied() from None
    return _project(decision, result)


def _classification_floor(decision, result, summaries):
    """Conservative whole-product classification, including contextual sensitivity."""
    op = decision.request.operation
    if op == Op.CONTEXT:
        return C.CONFIDENTIAL if summaries or result.clients or result.priority is not None else C.RESTRICTED
    if summaries or op in (Op.PROJECTS, Op.SKILLS, Op.TECHNOLOGIES, Op.COVERAGE):
        return C.CONFIDENTIAL
    if op in (Op.SUGGEST, Op.RESOLVE):
        if decision.request.label == "Project":
            return C.RESTRICTED
        return (C.INTERNAL if all(c.identity.business_id in decision.facts.directory for c in result.candidates)
                else C.CONFIDENTIAL)
    if op == Op.STAFFING:
        if any(isinstance(a, rm.ProjectAssignment) or a.employee.employee_id not in decision.facts.directory
               for a in result.assignments):
            return C.CONFIDENTIAL
        if result.manager and result.manager.employee.employee_id not in decision.facts.directory:
            return C.CONFIDENTIAL
        return C.RESTRICTED
    if op == Op.ORGANIZATION:
        if decision.request.identifier not in decision.facts.directory:
            return C.CONFIDENTIAL
        if result.department and not decision.published_placement(
            result.employee.employee_id, result.department.department.department_id,
        ):
            return C.CONFIDENTIAL
        return C.RESTRICTED if result.office else C.INTERNAL
    if op == Op.DEPARTMENT:
        if any(not decision.published_placement(member.employee.employee_id, result.department.department_id)
               for member in result.members):
            return C.CONFIDENTIAL
        return C.RESTRICTED if result.projects else C.INTERNAL
    if op == Op.DEPENDENCIES:
        return C.RESTRICTED
    if op in (Op.REPORTS, Op.CHAIN):
        employees = ([result.manager, *(item.employee for item in result.reports)] if op == Op.REPORTS
                     else [result.employee, *(item.manager for item in result.hops)])
        return C.RESTRICTED if all(e.employee_id in decision.facts.directory for e in employees) else C.CONFIDENTIAL
    raise AccessDenied()


def _free_text(op, result):
    if op == Op.CONTEXT and result.description is not None:
        yield result.description
    elif op in (Op.STAFFING, Op.PROJECTS):
        for assignment in result.assignments:
            yield assignment.role


_MAX_READ_ATTEMPTS = 3


class _CheckedRows:
    """Data queries consume iterables only. Keep the driver transaction private."""

    def __init__(self, tx, check_time):
        self._tx = tx
        self._check_time = check_time

    def run(self, query, **params):
        self._check_time()
        rows = self._tx.run(query, **params)
        self._check_time()
        for row in rows:
            self._check_time()
            yield row
            self._check_time()


def _bounded_read(session, operation, work):
    # The driver owns retry scheduling. Each logical read owns its counter.
    attempts = 0

    def attempt(tx):
        nonlocal attempts
        if attempts >= _MAX_READ_ATTEMPTS:
            raise _ResourceLimit()
        attempts += 1
        return work(tx)

    return graph._read(session, operation, attempt)


class AuthorizedGraphRetriever:
    """One trusted request and purpose. Acquire a fresh snapshot on each attempt."""

    def __init__(self, session: BoundSession, *, context: RequestContext, source: AuthoritySource,
                 purpose: AccessPurpose,
                 classify: Callable[[str], C | None] | None = None):
        if (type(context) is not RequestContext or context.mode is not ExecutionMode.ENTERPRISE
                or type(purpose) is not AccessPurpose or type(session) is not BoundSession):
            raise AccessDenied()
        self._bound = session
        if session._binding.request_id is not None and context.request_id != session._binding.request_id:
            raise AccessDenied()
        self._session = session._resource.session
        self._clock = session._binding.clock
        self._publication = session._binding.publication

        def schema(tx):
            session.check()
            verify_identity_constraints(tx)

        session.check()
        try:
            _bounded_read(self._session, "Authorization schema verification", schema)
        except IdentityConstraintsError:
            raise AccessDenied() from None
        session.check()
        self._context = context
        self._source = source
        self._purpose = purpose
        self._classify = classify

    def _run(self, request, work):
        binding = self._bound._binding
        with binding.graph.audit.record(
            Kind.RETRIEVAL, conversation_id=binding.conversation_id, request_id=self._context.request_id,
            publication_id=self._publication.publication_id, operation=request.operation, purpose=self._purpose,
        ) as event:
            try:
                result = self._execute(request, work, event)
            except _ResourceLimit:
                event.finish(Outcome.DENIED, Reason.RESOURCE_LIMIT)
                raise
            except AccessDenied:
                if event.event.outcome is Outcome.UNKNOWN:
                    event.finish(Outcome.DENIED, Reason.PUBLICATION if binding._invalid.is_set() else Reason.SCOPE)
                raise
            except graph.RetrievalError:
                event.finish(Outcome.FAILED, Reason.DATABASE)
                raise
            event.finish(Outcome.SUCCESS, classification=result.provenance.classification)
        # The completed read is distinct from permission to return its evidence.
        try:
            self._bound.check()
            if not self._context.created_at <= self._clock() < result.provenance.valid_until:
                raise AccessDenied()
        except Exception as error:
            with binding.graph.audit.record(
                Kind.RELEASE_BLOCKED, conversation_id=binding.conversation_id,
                request_id=self._context.request_id, publication_id=self._publication.publication_id,
                purpose=self._purpose,
            ) as blocked:
                if isinstance(error, _ResourceLimit):
                    blocked.finish(Outcome.DENIED, Reason.RESOURCE_LIMIT)
                    raise
                blocked.finish(Outcome.DENIED, Reason.PUBLICATION if binding._invalid.is_set() else Reason.AUTHORITY)
            raise AccessDenied() from None
        return result

    def _execute(self, request, work, event):
        def checked(facts):
            self._bound.check()
            now = self._clock()
            if (type(facts) is not AuthorizationFacts or facts.namespace != self._publication.namespace
                    or not self._publication.published_at <= now < self._publication.valid_until):
                event.finish(Outcome.DENIED, Reason.AUTHORITY)
                raise AccessDenied()
            decision = authorize(self._context, request, facts, now=now)
            if not decision.allowed:
                event.finish(Outcome.DENIED, Reason(decision.denial.value))
                raise AccessDenied()
            # Recheck the windows after potentially expensive population filtering
            # before using this decision for a query, classification or release.
            now = self._clock()
            self._bound._binding.check_time()
            if not self._context.created_at <= now < self._context.principal.valid_until:
                event.finish(Outcome.DENIED, Reason.IDENTITY)
                raise AccessDenied()
            if not self._publication.published_at <= now < self._publication.valid_until:
                event.finish(Outcome.DENIED, Reason.PUBLICATION)
                raise AccessDenied()
            if not facts.valid_from <= now < facts.valid_until:
                event.finish(Outcome.DENIED, Reason.AUTHORITY)
                raise AccessDenied()
            return decision

        def attempt(tx):
            self._bound.check()
            try:
                facts = self._source.snapshot(self._context, request)
            except _ResourceLimit:
                raise
            except Exception:
                event.finish(Outcome.DENIED, Reason.AUTHORITY)
                raise AccessDenied() from None
            decision = checked(facts)
            check_time = self._bound._binding.check_time
            result = work(tx if check_time is _untimed else _CheckedRows(tx, check_time), decision)
            checked(facts)
            return decision, result

        self._bound.check()
        decision, result = _bounded_read(self._session, "Authorized retrieval", attempt)
        checked(decision.facts)
        summaries = decision.summaries()
        classification = _classification_floor(decision, result, summaries)
        # Classify only projected text outside the retry loop. A prior callback may have taken time.
        for text in _free_text(request.operation, result):
            if self._classify is None:
                classification = C.HIGHLY_CONFIDENTIAL
                break
            checked(decision.facts)
            try:
                level = self._classify(text)
            except Exception:
                raise AccessDenied() from None
            if type(level) is not C:
                raise AccessDenied()
            classification = max(classification, level)
        # Transaction completion and classification can outlast the grant.
        checked(decision.facts)
        provenance = Provenance(
            request, classification, self._publication.publication_id,
            min(decision.facts.valid_until, self._context.principal.valid_until, self._publication.valid_until),
        )
        return ScopedResult(result, summaries, provenance)

    def _anchor(self, op, key):
        graph._validate_id(key, "business ID")
        return self._run(AuthorizationRequest(op, self._purpose, LABELS[op], key), _read_anchor)

    def resolve_entity(
        self, entity_type: Literal["Employee", "Project"], value: str, *, match_by: Literal["id", "full_name"],
    ) -> ScopedResult[rm.EntityResolutionResult]:
        graph._validate_resolution_type(entity_type)
        if match_by == "full_name":
            return self._search(Op.RESOLVE, entity_type, value)
        if match_by != "id":
            raise ValueError("Unsupported matching mode.")
        graph._validate_id(value, "business ID")

        def exact(tx, decision):
            result = graph._resolve_exact_id(tx, entity_type, value)
            if result.status != rm.EntityResolutionStatus.FOUND:
                raise AccessDenied()
            if entity_type == "Project" and result.candidates[0].summary.status not in ("active", "planned"):
                raise AccessDenied()
            return result

        return self._run(AuthorizationRequest(Op.RESOLVE, self._purpose, entity_type, value), exact)

    def suggest_entities(
        self, entity_type: Literal["Employee", "Project"], text: str,
    ) -> ScopedResult[rm.EntitySuggestionsResult]:
        graph._validate_resolution_type(entity_type)
        return self._search(Op.SUGGEST, entity_type, text)

    def _search(self, op, label, value):
        query = graph._validate_name(value)
        if op == Op.SUGGEST and sum(map(len, query)) < 2:
            raise ValueError("Name suggestions require at least two non-whitespace characters.")

        def search(tx, decision):
            reader = graph._suggest_by_name if op == Op.SUGGEST else graph._resolve_full_name
            result = reader(tx, label, query, eligible=decision.population())
            return replace(result, issues=())

        return self._run(AuthorizationRequest(op, self._purpose, label), search)

    def get_employee_projects(self, employee_id: str) -> ScopedResult[rm.EmployeeProjectsResult]:
        return self._anchor(Op.PROJECTS, employee_id)

    def get_employee_skills(self, employee_id: str) -> ScopedResult[rm.EmployeeSkillsResult]:
        return self._anchor(Op.SKILLS, employee_id)

    def get_employee_technologies(self, employee_id: str) -> ScopedResult[rm.EmployeeTechnologiesResult]:
        return self._anchor(Op.TECHNOLOGIES, employee_id)

    def get_management_chain(self, employee_id: str) -> ScopedResult[ReportingPath]:
        return self._anchor(Op.CHAIN, employee_id)

    def get_direct_reports(self, employee_id: str) -> ScopedResult[rm.DirectReportsResult]:
        return self._anchor(Op.REPORTS, employee_id)

    def get_employee_organization(self, employee_id: str) -> ScopedResult[rm.EmployeeOrganizationResult]:
        return self._anchor(Op.ORGANIZATION, employee_id)

    def get_department_organization(self, department_id: str) -> ScopedResult[rm.DepartmentOrganizationResult]:
        return self._anchor(Op.DEPARTMENT, department_id)

    def get_project_staffing(self, project_id: str) -> ScopedResult[Staffing]:
        return self._anchor(Op.STAFFING, project_id)

    def get_project_dependencies(self, project_id: str) -> ScopedResult[rm.ProjectDependenciesResult]:
        return self._anchor(Op.DEPENDENCIES, project_id)

    def get_project_context(self, project_id: str) -> ScopedResult[ProjectContext]:
        return self._anchor(Op.CONTEXT, project_id)

    def get_recorded_skill_coverage(self, project_id: str) -> ScopedResult[RecordedMatches]:
        return self._anchor(Op.COVERAGE, project_id)
