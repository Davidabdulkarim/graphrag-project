"""Closed inventory of business fields and relationship endpoints."""

from .contracts import InformationClass as C, Operation as Op

FIELDS = {
    "Employee": {C.INTERNAL: "employee_id first_name last_name job_title",
                 C.CONFIDENTIAL: "email hire_date employment_status", C.HIGHLY_CONFIDENTIAL: "termination_date"},
    "Project": {C.RESTRICTED: "project_id name status description start_date end_date",
                C.CONFIDENTIAL: "priority", C.HIGHLY_CONFIDENTIAL: "budget currency"},
    "Department": {C.INTERNAL: "department_id name description"},
    "Office": {C.INTERNAL: "office_id name city country"},
    "Skill": {C.INTERNAL: "skill_id name category description"},
    "Technology": {C.INTERNAL: "technology_id name category description"},
    "Client": {C.CONFIDENTIAL: "client_id name industry country"},
    "WORKS_ON": {C.RESTRICTED: "role", C.CONFIDENTIAL: "allocation_percentage start_date end_date"},
    "HAS_SKILL": {C.CONFIDENTIAL: "proficiency years_experience"},
    "HAS_EXPERIENCE_WITH": {C.CONFIDENTIAL: "years_experience"},
    "REQUIRES_SKILL": {C.RESTRICTED: "required_proficiency"},
}
CLASSIFICATION = {(label, field): level for label, groups in FIELDS.items()
                  for level, names in groups.items() for field in names.split()}

RELATION_CLASSES = {
    **dict.fromkeys(("WORKS_IN", "LEADS", "LOCATED_AT", "RELATED_TO"), C.INTERNAL),
    **dict.fromkeys(("REPORTS_TO", "WORKS_ON", "MANAGES", "BASED_AT", "REQUIRES_SKILL",
                     "USES_TECHNOLOGY", "DEPENDS_ON", "OWNS"), C.RESTRICTED),
    **dict.fromkeys(("HAS_SKILL", "HAS_EXPERIENCE_WITH", "DELIVERED_FOR"), C.CONFIDENTIAL),
}

# Collection names are internal retrieval selectors. Singles are checked after
# global cardinality validation. Dependencies are stored in their original direction.
COLLECTIONS = {
    Op.PROJECTS: {"assignments": "WORKS_ON"},
    Op.SKILLS: {"skills": "HAS_SKILL"},
    Op.TECHNOLOGIES: {"technologies": "HAS_EXPERIENCE_WITH"},
    Op.CHAIN: {"hops": "REPORTS_TO"},
    Op.REPORTS: {"reports": "REPORTS_TO"},
    Op.ORGANIZATION: {"department": "WORKS_IN", "office": "BASED_AT"},
    Op.DEPARTMENT: {"leader": "LEADS", "members": "WORKS_IN", "offices": "LOCATED_AT", "projects": "OWNS"},
    Op.STAFFING: {"owner": "OWNS", "manager": "MANAGES", "assignments": "WORKS_ON"},
    Op.DEPENDENCIES: {"prerequisites": "DEPENDS_ON", "dependents": "DEPENDS_ON"},
    Op.CONTEXT: {"owner": "OWNS", "technologies": "USES_TECHNOLOGY", "clients": "DELIVERED_FOR",
                 "requirements": "REQUIRES_SKILL"},
    Op.COVERAGE: {"requirements": "REQUIRES_SKILL"},
}
LABELS = {
    **{op: "Employee" for op in (Op.PROJECTS, Op.SKILLS, Op.TECHNOLOGIES, Op.CHAIN, Op.REPORTS, Op.ORGANIZATION)},
    **{op: "Project" for op in (Op.STAFFING, Op.CONTEXT, Op.DEPENDENCIES, Op.COVERAGE)},
    Op.DEPARTMENT: "Department",
}
