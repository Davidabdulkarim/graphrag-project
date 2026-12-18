"""Pure policy decisions. Each purpose admits only its own complete mandates."""

from dataclasses import dataclass
from datetime import datetime

from graphrag.identity import BusinessRole as Role, ExecutionMode, RequestContext
from graphrag.retrieval_models import EntityIdentity
from graphrag.synthetic_data.schema import EmploymentStatus

from .contracts import (
    AccessPurpose as Purpose, ApprovedSummary, AuthorizationFacts, AuthorizationRequest, DenialReason,
    InformationClass as C, Operation as Op, Product,
)
from .permissions import CLASSIFICATION, COLLECTIONS, LABELS


@dataclass(frozen=True, slots=True, repr=False)
class AuthorizationDecision:
    request: AuthorizationRequest
    denial: DenialReason | None
    facts: AuthorizationFacts | None = None
    employee: str | None = None
    members: frozenset[str] = frozenset()
    managed: frozenset[str] = frozenset()
    owned: frozenset[str] = frozenset()
    team: frozenset[str] = frozenset()
    hr: frozenset[str] = frozenset()
    candidates: frozenset[str] = frozenset()
    led: frozenset[str] = frozenset()
    has_employee_role: bool = False

    @property
    def allowed(self) -> bool:
        return self.denial is None and self.facts is not None

    def visible(self, label: str, key: str) -> bool:
        f = self.facts
        if not self.allowed or not key or EntityIdentity(label, key) in f.restricted:
            return False
        if label == "Employee":
            return (key in self.team or key in self.hr or
                    (self.has_employee_role and (key == self.employee or key in f.directory)))
        if label == "Project":
            return key in self.members or key in self.managed or key in self.owned
        if label == "Department" and key in self.led:
            return True
        if label == "Client":
            p = self.request.identifier
            return p in self.managed and all((p, key, field) in f.clients for field in ("client_id", "name"))
        return self.has_employee_role and key in {
            "Department": f.departments, "Office": f.offices, "Technology": f.technologies, "Skill": f.skills,
        }.get(label, ())

    def population(self) -> frozenset[str]:
        if not self.allowed or self.request.operation not in (Op.RESOLVE, Op.SUGGEST):
            return frozenset()
        if self.request.label == "Project":
            return self.members | self.managed | self.owned
        ids = self.team | self.hr
        if self.has_employee_role:
            ids |= self.facts.directory
        if self.employee:
            ids |= {self.employee}
        return frozenset(key for key in ids if self.visible("Employee", key))

    def catalog_link(self, skill: str, technology: str) -> bool:
        """RELATED_TO ceiling only. No current retrieval operation returns this edge."""
        return self.visible("Skill", skill) and self.visible("Technology", technology)

    def field(self, label: str, key: str, name: str) -> bool:
        """Field ceiling. Consumers must also require operation and link eligibility."""
        if name == "entity_type":
            return self.visible(label, key)
        level = CLASSIFICATION.get((label, name))
        if level is None or not self.visible(label, key):
            return False
        if label == "Employee":
            if name == "termination_date":
                return key in self.hr and key in self.facts.termination_cases
            return level == C.INTERNAL or key == self.employee or key in self.hr
        if label == "Project":
            return level == C.RESTRICTED or (name == "priority" and (key in self.managed or key in self.owned))
        if label == "Client":
            return (self.request.identifier, key, name) in self.facts.clients
        return True

    def relationship_field(self, collection: str, endpoint: str, name: str) -> bool:
        """Only named properties on an eligible edge may contribute to a projection."""
        op = self.request.operation
        edge = COLLECTIONS.get(op, {}).get(collection)
        if (edge, name) not in CLASSIFICATION or not self.includes(collection, endpoint):
            return False
        if edge != "WORKS_ON" or name == "role":
            return True
        if op == Op.STAFFING:
            return self.detailed_assignment(endpoint, self.request.identifier)
        return self.detailed_assignment(self.request.identifier, endpoint)

    def detailed_assignment(self, employee: str, project: str) -> bool:
        op = self.request.operation
        if op == Op.STAFFING and project == self.request.identifier:
            return (self.includes("assignments", employee) and self.visible("Project", project)
                    and (employee == self.employee or project in self.managed))
        if op == Op.PROJECTS and employee == self.request.identifier:
            # Employee projects always return full assignments, including dates and allocation.
            return self.includes("assignments", project)
        return False

    def published_placement(self, employee: str, department: str) -> bool:
        return self.allowed and employee in self.facts.directory and department in self.facts.departments

    def includes(self, collection: str, key: str) -> bool:
        """Eligible related endpoint for the requested anchor, before user-visible ranking."""
        op, anchor = self.request.operation, self.request.identifier
        if not self.allowed or not key:
            return False
        if op == Op.COVERAGE and collection == "candidates":
            return key in self.candidates
        edge = COLLECTIONS.get(op, {}).get(collection)
        if edge == "WORKS_IN":
            employee, department = (anchor, key) if op == Op.ORGANIZATION else (key, anchor)
            if not self.visible("Employee", employee) or not self.visible("Department", department):
                return False
            # Department rosters are limited to published employee identities.
            if op == Op.DEPARTMENT and employee not in self.facts.directory:
                return False
            return (
                (self.has_employee_role and self.published_placement(employee, department))
                or (department in self.led and (department, employee) in self.facts.supervised)
                or employee in self.hr
            )
        if edge == "OWNS":
            department, project = (anchor, key) if op == Op.DEPARTMENT else (key, anchor)
            if not self.visible("Department", department) or not self.visible("Project", project):
                return False
            return (project in self.members or project in self.managed
                    or (department in self.led and (department, project) in self.facts.owned))
        if edge == "WORKS_ON":
            if op == Op.STAFFING:
                return (anchor in self.managed or anchor in self.members) and self.visible("Employee", key)
            if not self.visible("Project", key) or not self.visible("Employee", anchor):
                return False
            if anchor == self.employee or key in self.managed:
                return True
            # Membership grants roster access only. Bind both mandates to the same department.
            return key in self.owned and anchor in self.team and any(
                (department, anchor) in self.facts.supervised and (department, key) in self.facts.owned
                for department in self.led
            )
        if edge == "REPORTS_TO":
            if not self.visible("Employee", key):
                return False
            if key in self.team or key in self.hr:
                return True
            # SELF applies to the starting employee of an upward chain.
            return op == Op.CHAIN and (anchor == self.employee or key in self.facts.directory)
        if edge == "DEPENDS_ON":
            pair = (key, anchor) if collection == "dependents" else (anchor, key)
            return self.visible("Project", key) and pair in self.facts.dependencies
        if edge == "BASED_AT":
            return (anchor == self.employee or anchor in self.team or anchor in self.hr) and self.visible("Office", key)
        if edge is None:
            return False
        if edge == "LEADS":
            return (self.has_employee_role and anchor in self.facts.departments
                    and key in self.facts.directory and self.visible("Employee", key))
        if edge == "LOCATED_AT":
            return anchor in self.facts.departments and self.visible("Office", key)
        label = {
            "MANAGES": "Employee",
            "HAS_SKILL": "Skill", "HAS_EXPERIENCE_WITH": "Technology",
            "REQUIRES_SKILL": "Skill", "USES_TECHNOLOGY": "Technology", "DELIVERED_FOR": "Client",
        }.get(edge)
        return bool(label and self.visible(label, key))

    def product(self, product: Product) -> bool:
        """Owner approval for products requiring separate aggregate/retention rules."""
        key = self.request.identifier
        if not self.allowed or not key or (product, key) not in self.facts.products:
            return False
        return {
            Product.WORKLOAD: self.request.operation == Op.PROJECTS and key in self.team,
            Product.STAFFING_TOTAL: self.request.operation == Op.STAFFING and key in self.owned,
            Product.SKILL_DISTRIBUTION: self.request.operation == Op.DEPARTMENT and key in self.facts.led
            and any(d == key and e in self.team for d, e in self.facts.supervised),
            Product.HISTORY: self.request.operation == Op.PROJECTS and key == self.employee,
        }.get(product, False)

    def summaries(self) -> tuple[ApprovedSummary, ...]:
        if not self.allowed:
            return ()
        selected = []
        for item in self.facts.summaries:
            if item.anchor != self.request.identifier or not self.product(item.product):
                continue
            if item.skill_id and not self.visible("Skill", item.skill_id):
                continue
            if (item.product is Product.HISTORY
                    and EntityIdentity("Project", item.value.project_id) in self.facts.restricted):
                continue
            selected.append(item)
        return tuple(sorted(selected, key=lambda s: (
            s.product, s.skill_id or "", s.value.project_id if s.product is Product.HISTORY else "",
        )))


def has_purpose_role(roles: frozenset[Role], purpose: Purpose) -> bool:
    """Necessary business role only. Resource grants still require current facts."""
    required = {
        Purpose.COLLABORATION: Role.EMPLOYEE,
        Purpose.DELIVERY: Role.PROJECT_MANAGER,
        Purpose.PERSONNEL: Role.DEPARTMENT_MANAGER,
        Purpose.HR: Role.HR_SPECIALIST,
    }
    return type(purpose) is Purpose and required.get(purpose) in roles


def authorize(context: RequestContext, request: AuthorizationRequest, facts: AuthorizationFacts,
              *, now: datetime) -> AuthorizationDecision:
    def deny(reason=DenialReason.SCOPE):
        return AuthorizationDecision(request, reason)

    if (type(context) is not RequestContext or context.mode is not ExecutionMode.ENTERPRISE
            or type(now) is not datetime or now.utcoffset() is None
            or not context.created_at <= now < context.principal.valid_until):
        return deny(DenialReason.IDENTITY)
    principal = context.principal
    if (type(request) is not AuthorizationRequest or type(request.operation) is not Op
            or type(request.purpose) is not Purpose or type(request.label) is not str):
        return deny()
    if (type(facts) is not AuthorizationFacts or facts.identity != principal.identity
            or facts.purpose is not request.purpose or not facts.valid_from <= now < facts.valid_until
            or not (facts.status is EmploymentStatus.ACTIVE or
                    (facts.status is EmploymentStatus.ON_LEAVE and facts.leave_approved))):
        return deny(DenialReason.AUTHORITY)

    roles = principal.roles
    if not has_purpose_role(roles, request.purpose):
        return deny()
    has_employee_role = Role.EMPLOYEE in roles
    employee = principal.employee_id if has_employee_role else None
    pm = request.purpose is Purpose.DELIVERY
    dm = request.purpose is Purpose.PERSONNEL
    hr = request.purpose is Purpose.HR

    def permitted(label, key):
        return EntityIdentity(label, key) not in facts.restricted

    # Reuse the immutable set within this decision when no restriction can apply.
    current = (frozenset(p for p in facts.current_projects if permitted("Project", p))
               if facts.restricted else facts.current_projects)
    members = frozenset(a.project for a in facts.memberships
                        if employee and a.start <= facts.business_date <= a.end) & current
    managed = facts.managed & current if pm else frozenset()
    led = frozenset(d for d in facts.led if dm and permitted("Department", d))
    owned = frozenset(p for d, p in facts.owned if d in led) & current
    team = frozenset(e for d, e in facts.supervised if d in led and permitted("Employee", e))
    population = facts.hr_population if hr else frozenset()
    op, key = request.operation, request.identifier
    candidates = frozenset(
        e for p, e in facts.candidates if p == key and e in facts.directory and permitted("Employee", e)
        and (p in managed or (p in owned and e in team))
    )
    decision = AuthorizationDecision(
        request, None, facts, employee=employee, members=members, managed=managed,
        owned=owned, team=team, hr=population, candidates=candidates, led=led,
        has_employee_role=has_employee_role,
    )
    if op in (Op.RESOLVE, Op.SUGGEST):
        if request.label not in ("Employee", "Project") or (key is not None and
                (type(key) is not str or not decision.visible(request.label, key))):
            return deny()
        return decision
    if type(key) is not str or LABELS.get(op) != request.label:
        return deny()
    if not decision.visible(request.label, key):
        return deny()
    if op == Op.PROJECTS and not (key == employee or key in team or managed):
        return deny()
    if op in (Op.SKILLS, Op.TECHNOLOGIES) and not (key == employee or key in team):
        return deny()
    if op == Op.CHAIN and not (key == employee or key in team or key in population):
        return deny()
    if op == Op.REPORTS and not (key in team or key in population or (dm and key == employee and team)):
        return deny()
    if op == Op.COVERAGE and not candidates:
        return deny()
    return decision
