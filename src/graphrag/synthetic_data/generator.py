"""Deterministic initial synthetic dataset and organizational graph generation."""

from dataclasses import dataclass
from datetime import date, timedelta
import random

from faker import Faker

from graphrag.synthetic_data.catalogs import (
    DEPARTMENT_NAMES, INDUSTRIES, JOB_FAMILIES, OFFICE_LOCATIONS, PROJECT_DOMAINS,
    skill_catalog, technology_catalog,
)
from graphrag.synthetic_data.config import SyntheticDataConfig
from graphrag.synthetic_data.schema import (
    Client, Department, Employee, EmploymentStatus, Entity, Office, Project,
    ProjectPriority, ProjectStatus, Relationship, Skill, Technology,
)


@dataclass
class SyntheticDataset:
    """Initial graph records, represented as validated schema objects."""

    entities: list[Entity]
    relationships: list[Relationship]


def initial_counts(config: SyntheticDataConfig) -> dict[str, int]:
    """Calculate per-type Dataset 1 counts from combined configured targets."""
    result = {}
    for field, total in config.counts.model_dump().items():
        result[field] = max(1, int(total * config.initial_entity_fraction + 0.5))
    return result


def validate_catalog_capacity(config: SyntheticDataConfig) -> None:
    """Fail early when the curated catalogs cannot cover final configured counts."""
    capacities = {
        "departments": len(DEPARTMENT_NAMES), "offices": len(OFFICE_LOCATIONS),
        "skills": len(skill_catalog()), "technologies": len(technology_catalog()),
    }
    for key, capacity in capacities.items():
        requested = getattr(config.counts, key)
        if requested > capacity:
            raise ValueError(f"configured {key} count {requested} exceeds curated catalog capacity {capacity}")
    initial = initial_counts(config)
    family_count = len(JOB_FAMILIES)
    if initial["skills"] < family_count:
        raise ValueError(f"initial skill count must cover all {family_count} curated job families")
    if initial["technologies"] < family_count:
        raise ValueError(f"initial technology count must cover all {family_count} curated job families")


def _balanced_catalog(items: tuple[tuple[str, str], ...], count: int) -> list[tuple[str, str]]:
    """Select catalog rows round-robin by category for broad initial coverage."""
    groups: dict[str, list[tuple[str, str]]] = {}
    for item in items:
        groups.setdefault(item[1], []).append(item)
    selected: list[tuple[str, str]] = []
    while len(selected) < count:
        progressed = False
        for group in groups.values():
            if group:
                selected.append(group.pop(0))
                progressed = True
                if len(selected) == count:
                    break
        if not progressed:
            break
    return selected


def _project_status_and_dates(index: int, reference: date) -> tuple[ProjectStatus, date, date]:
    """Give projects plausible dates consistent with their lifecycle state."""
    slot = index % 10
    if slot <= 5:
        start = reference + timedelta(days=30 + (index // 8) * 14)
        return ProjectStatus.PLANNED, start, start + timedelta(days=120)
    if slot == 6:
        return ProjectStatus.ACTIVE, reference - timedelta(days=45), reference + timedelta(days=75)
    if slot in (7, 8):
        end = reference - timedelta(days=30 + (index // 8) * 120)
        return ProjectStatus.COMPLETED, end - timedelta(days=120), end
    end = reference - timedelta(days=20 + (index // 8) * 45)
    return ProjectStatus.CANCELLED, end - timedelta(days=90), end


def _assignment_fits(
    employee_id: str, start: date, end: date, allocation: float,
    workloads: dict[str, list[tuple[date, date, float]]],
) -> bool:
    events: list[tuple[date, float]] = [(start, allocation), (end + timedelta(days=1), -allocation)]
    for old_start, old_end, old_allocation in workloads.get(employee_id, []):
        if old_start <= end and start <= old_end:
            events.extend(((max(start, old_start), old_allocation), (min(end, old_end) + timedelta(days=1), -old_allocation)))
    active = 0.0
    for _, change in sorted(events, key=lambda event: (event[0], -event[1])):
        active += change
        if active > 100.000001:
            return False
    return True


def _record_workload(
    employee_id: str, start: date, end: date, allocation: float,
    project_status: ProjectStatus, workloads: dict[str, list[tuple[date, date, float]]],
) -> None:
    # MANAGES has no workload. A cancelled project's WORKS_ON edge is retained
    # as responsibility evidence but is excluded from capacity accounting.
    if project_status != ProjectStatus.CANCELLED:
        workloads.setdefault(employee_id, []).append((start, end, allocation))


def _id(prefix: str, ordinal: int) -> str:
    return f"{prefix}-{ordinal:06d}"


def _sentence(rng: random.Random, subject: str, category: str) -> str:
    options = (
        f"The {subject} team supports {category.lower()} initiatives across the fictional enterprise.",
        f"This group provides {category.lower()} expertise and shared services to internal teams.",
        f"The {subject} function develops reliable capabilities for client and internal work.",
    )
    return rng.choice(options)


def generate_initial_dataset(config: SyntheticDataConfig) -> SyntheticDataset:
    """Generate Dataset 1 deterministically using the configured seed and counts."""
    validate_catalog_capacity(config)
    counts = initial_counts(config)
    employee_count = counts["employees"]
    department_count = counts["departments"]
    office_count = counts["offices"]
    if employee_count < department_count + 1:
        raise ValueError("initial employee count must be at least department count + 1")
    rng = random.Random(config.seed)
    fake = Faker("en_US")
    fake.seed_instance(config.seed)
    entities: list[Entity] = []
    relationships: list[Relationship] = []

    offices = [Office(office_id=_id("OFF", i + 1), name=OFFICE_LOCATIONS[i][0],
                      city=OFFICE_LOCATIONS[i][1], country=OFFICE_LOCATIONS[i][2])
               for i in range(office_count)]
    entities.extend(offices)

    departments = [Department(
        department_id=_id("DEP", i + 1), name=DEPARTMENT_NAMES[i],
        description=_sentence(rng, DEPARTMENT_NAMES[i], DEPARTMENT_NAMES[i]),
    ) for i in range(department_count)]
    entities.extend(departments)

    # Every department operates at one or more offices. Each employee is later
    # assigned only to an office linked to that employee's department.
    department_offices: dict[str, list[Office]] = {}
    for index, department in enumerate(departments):
        linked = [offices[index % office_count]]
        if office_count > 1 and rng.random() < 0.45:
            extra = offices[(index + 1) % office_count]
            linked.append(extra)
        department_offices[department.department_id] = linked
        for office in linked:
            relationships.append(Relationship(
                relationship_type="LOCATED_AT", source_type="Department", source_id=department.department_id,
                target_type="Office", target_id=office.office_id,
            ))

    # Reserve one leader per department, with the CEO leading the first one.
    employee_departments = [0] * department_count
    for index in range(department_count, employee_count):
        employee_departments.append(rng.randrange(department_count))
    # Reorder so employee indices 1..D-1 are department leaders.
    employee_departments = [0] + list(range(1, department_count)) + employee_departments[department_count:]
    if len(employee_departments) > employee_count:
        employee_departments = employee_departments[:employee_count]

    employees: list[Employee] = []
    employee_family: dict[str, int] = {}
    employee_secondary_family: dict[str, int] = {}
    for index in range(employee_count):
        family_index = 4 if index == 0 else (index - 1) % len(JOB_FAMILIES)
        employee_family[_id("EMP", index + 1)] = family_index
        employee_secondary_family[_id("EMP", index + 1)] = (family_index + 1) % len(JOB_FAMILIES)
        if index == 0:
            title = "CEO"
        elif 1 <= index < department_count:
            title = f"{JOB_FAMILIES[family_index].name} Director"
        else:
            title = rng.choice(JOB_FAMILIES[family_index].titles)
        hire_date = config.reference_date - timedelta(days=rng.randint(365, 365 * 18))
        first_name = fake.first_name()
        last_name = fake.last_name()
        employee = Employee(
            employee_id=_id("EMP", index + 1), first_name=first_name, last_name=last_name,
            email=f"{first_name}.{last_name}.{index + 1}@example.invalid".lower(),
            job_title=title, hire_date=hire_date, employment_status=EmploymentStatus.ACTIVE,
        )
        employees.append(employee)
    entities.extend(employees)

    # CEO heads department zero. One reserved manager heads every other department.
    leader_for_department = {index: index for index in range(department_count)}
    for employee_index, employee in enumerate(employees):
        dept_index = employee_departments[employee_index]
        department = departments[dept_index]
        office = rng.choice(department_offices[department.department_id])
        relationships.append(Relationship(
            relationship_type="WORKS_IN", source_type="Employee", source_id=employee.employee_id,
            target_type="Department", target_id=department.department_id,
        ))
        relationships.append(Relationship(
            relationship_type="BASED_AT", source_type="Employee", source_id=employee.employee_id,
            target_type="Office", target_id=office.office_id,
        ))
        if employee_index in leader_for_department.values():
            relationships.append(Relationship(
                relationship_type="LEADS", source_type="Employee", source_id=employee.employee_id,
                target_type="Department", target_id=department.department_id,
            ))
        if employee_index:
            manager_index = 0 if employee_index < department_count else leader_for_department[dept_index]
            if manager_index == employee_index:
                manager_index = 0
            relationships.append(Relationship(
                relationship_type="REPORTS_TO", source_type="Employee", source_id=employee.employee_id,
                target_type="Employee", target_id=employees[manager_index].employee_id,
            ))

    selected_skills = _balanced_catalog(skill_catalog(), counts["skills"])
    selected_technologies = _balanced_catalog(technology_catalog(), counts["technologies"])
    for index, (name, category) in enumerate(selected_skills):
        entities.append(Skill(skill_id=_id("SKL", index + 1), name=name, category=category,
                              description=f"Applied capability in {name.lower()} for professional teams."))
    for index, (name, category) in enumerate(selected_technologies):
        entities.append(Technology(technology_id=_id("TEC", index + 1), name=name, category=category,
                                   description=f"{name} is used in {category.lower()} work."))

    for index in range(counts["clients"]):
        entities.append(Client(
            client_id=_id("CLI", index + 1), name=f"{rng.choice(('Aster', 'Bluehaven', 'Cedarstone', 'Northwind', 'Silverline'))} {index + 1:03d} (Fictional)",
            industry=INDUSTRIES[index % len(INDUSTRIES)], country=OFFICE_LOCATIONS[index % len(OFFICE_LOCATIONS)][2],
        ))

    project_terms = ("Horizon", "Clearwater", "Evergreen", "Waypoint", "Beacon", "Northstar", "Pioneer", "Summit")
    project_domain_by_id: dict[str, int] = {}
    for index in range(counts["projects"]):
        domain_index = index % len(PROJECT_DOMAINS)
        status, start, end = _project_status_and_dates(index, config.reference_date)
        project_id = _id("PRJ", index + 1)
        project_domain_by_id[project_id] = domain_index
        domain = PROJECT_DOMAINS[domain_index]
        entities.append(Project(
            project_id=project_id, name=f"{rng.choice(project_terms)} {domain.name} Initiative {index + 1:03d}",
            description=f"Fictional initiative focused on {domain.focus}, with measurable delivery outcomes.",
            status=status, priority=ProjectPriority.MEDIUM,
            start_date=start, end_date=end, budget=float(rng.randrange(50_000, 2_000_000)), currency="USD",
        ))

    # Competency profiles: core skills come from the employee's job family and
    # an adjacent family, enabling useful cross-functional discovery paths.
    skill_id_by_name = {entity.name: entity.skill_id for entity in entities if isinstance(entity, Skill)}
    technology_id_by_name = {entity.name: entity.technology_id for entity in entities if isinstance(entity, Technology)}
    skills_by_family: dict[int, list[str]] = {index: [] for index in range(len(JOB_FAMILIES))}
    for name, category in selected_skills:
        for family_index, family in enumerate(JOB_FAMILIES):
            if family.name == category:
                skills_by_family[family_index].append(name)
    technologies_by_family: dict[int, list[str]] = {index: [] for index in range(len(JOB_FAMILIES))}
    for name, category in selected_technologies:
        for family_index, family in enumerate(JOB_FAMILIES):
            if family.name == category:
                technologies_by_family[family_index].append(name)
    employee_skill_names: dict[str, set[str]] = {}
    for employee in employees:
        primary = employee_family[employee.employee_id]
        secondary = employee_secondary_family[employee.employee_id]
        eligible = list(dict.fromkeys(skills_by_family[primary] + skills_by_family[secondary]))
        if len(eligible) < 3:
            eligible = [name for name, _ in selected_skills]
        chosen = list(dict.fromkeys(
            skills_by_family[primary][:3] + skills_by_family[secondary][:3]
        ))
        remaining = [name for name in eligible if name not in chosen]
        rng.shuffle(remaining)
        chosen.extend(remaining[:max(0, min(7, len(eligible)) - len(chosen))])
        if len(chosen) < 3:
            raise ValueError("selected skill catalog cannot provide at least three skills per employee")
        employee_skill_names[employee.employee_id] = set(chosen)
        for skill_name in chosen:
            relationships.append(Relationship(
                relationship_type="HAS_SKILL", source_type="Employee", source_id=employee.employee_id,
                target_type="Skill", target_id=skill_id_by_name[skill_name],
                properties={"proficiency": rng.choice(("intermediate", "advanced", "expert")),
                            "years_experience": float(rng.randint(1, min(15, max(1, (config.reference_date - employee.hire_date).days // 365))))},
            ))
        preferred_tech = technologies_by_family[primary] + technologies_by_family[secondary]
        eligible_tech = list(dict.fromkeys(preferred_tech or [name for name, _ in selected_technologies]))
        if not eligible_tech:
            raise ValueError("selected technology catalog cannot provide employee experience")
        rng.shuffle(eligible_tech)
        chosen_tech = set(eligible_tech[:min(3, len(eligible_tech))])
        for technology_name in chosen_tech:
            relationships.append(Relationship(
                relationship_type="HAS_EXPERIENCE_WITH", source_type="Employee", source_id=employee.employee_id,
                target_type="Technology", target_id=technology_id_by_name[technology_name],
                properties={"years_experience": float(rng.randint(1, min(15, max(1, (config.reference_date - employee.hire_date).days // 365))))},
            ))

    # Curated skill-to-technology links provide skill -> technology hops.
    for skill in [entity for entity in entities if isinstance(entity, Skill)]:
        related_family = next((i for i, family in enumerate(JOB_FAMILIES) if family.name == skill.category), None)
        related_names = technologies_by_family.get(related_family, []) if related_family is not None else []
        if not related_names:
            related_names = [name for name, _ in selected_technologies]
        for name in related_names[:2]:
            relationships.append(Relationship(
                relationship_type="RELATED_TO", source_type="Skill", source_id=skill.skill_id,
                target_type="Technology", target_id=technology_id_by_name[name],
            ))

    project_entities = [entity for entity in entities if isinstance(entity, Project)]
    client_entities = [entity for entity in entities if isinstance(entity, Client)]
    employee_by_id = {employee.employee_id: employee for employee in employees}
    department_by_id = {department.department_id: department for department in departments}
    skill_by_family = {index: skills_by_family[index] for index in skills_by_family}
    workloads: dict[str, list[tuple[date, date, float]]] = {}
    sorted_projects = sorted(project_entities, key=lambda item: (item.start_date, item.project_id))
    for project in sorted_projects:
        domain_index = project_domain_by_id[project.project_id]
        domain = PROJECT_DOMAINS[domain_index]
        family_index = next(i for i, family in enumerate(JOB_FAMILIES) if family.name == domain.job_family)
        required_names = [name for name in skill_by_family[family_index] if name in skill_id_by_name][:2]
        if not required_names:
            required_names = [name for name, _ in selected_skills][:min(2, len(selected_skills))]
        if not required_names:
            raise ValueError("project skill requirements need at least one selected skill")
        for name in required_names:
            relationships.append(Relationship(
                relationship_type="REQUIRES_SKILL", source_type="Project", source_id=project.project_id,
                target_type="Skill", target_id=skill_id_by_name[name],
                properties={"required_proficiency": "intermediate"},
            ))
        relevant_tech_names = technologies_by_family[family_index] or [name for name, _ in selected_technologies]
        if not relevant_tech_names:
            raise ValueError("projects require at least one selected technology")
        for name in relevant_tech_names[:min(2, len(relevant_tech_names))]:
            relationships.append(Relationship(
                relationship_type="USES_TECHNOLOGY", source_type="Project", source_id=project.project_id,
                target_type="Technology", target_id=technology_id_by_name[name],
            ))
        # Assign a related department deterministically and give some projects a client.
        owning_department = departments[domain_index % len(departments)]
        relationships.append(Relationship(
            relationship_type="OWNS", source_type="Department", source_id=owning_department.department_id,
            target_type="Project", target_id=project.project_id,
        ))
        if client_entities and int(project.project_id[-6:]) % 2 == 0:
            client = client_entities[(int(project.project_id[-6:]) // 2) % len(client_entities)]
            relationships.append(Relationship(
                relationship_type="DELIVERED_FOR", source_type="Project", source_id=project.project_id,
                target_type="Client", target_id=client.client_id,
            ))

        required_set = set(required_names)
        eligible = [employee for employee in employees
                    if required_set.issubset(employee_skill_names[employee.employee_id])
                    and employee.hire_date <= project.start_date
                    and (employee.termination_date is None or project.end_date <= employee.termination_date)]
        eligible.sort(key=lambda employee: (
            employee_family[employee.employee_id] != family_index,
            len(workloads.get(employee.employee_id, [])), employee.employee_id,
        ))
        chosen: list[tuple[Employee, float, str]] = []
        allocations = (25.0, 30.0, 30.0)
        for role_index, role in enumerate(("Project Manager", "Delivery Specialist", "Domain Specialist")):
            allocation = allocations[role_index]
            candidate = next((employee for employee in eligible
                              if employee.employee_id not in {item[0].employee_id for item in chosen}
                              and _assignment_fits(employee.employee_id, project.start_date, project.end_date,
                                                   allocation, workloads)), None)
            if candidate is None:
                raise ValueError(f"unable to staff project {project.project_id} within workload limits")
            chosen.append((candidate, allocation, role))
            relationships.append(Relationship(
                relationship_type="WORKS_ON", source_type="Employee", source_id=candidate.employee_id,
                target_type="Project", target_id=project.project_id,
                properties={"role": role, "allocation_percentage": allocation,
                            "start_date": project.start_date, "end_date": project.end_date},
            ))
            _record_workload(candidate.employee_id, project.start_date, project.end_date,
                             allocation, project.status, workloads)
        project_manager = chosen[0][0]
        relationships.append(Relationship(
            relationship_type="MANAGES", source_type="Employee", source_id=project_manager.employee_id,
            target_type="Project", target_id=project.project_id,
        ))

    # Dependencies always point from a later project ID to an earlier one,
    # making the generated dependency graph acyclic by construction.
    for index, project in enumerate(project_entities):
        if index >= 2 and index % 3 == 0:
            dependency = project_entities[index - 1]
            relationships.append(Relationship(
                relationship_type="DEPENDS_ON", source_type="Project", source_id=project.project_id,
                target_type="Project", target_id=dependency.project_id,
            ))

    # Validate the generated directed dependency graph after all entity and
    # relationship records have been assembled.
    dataset = SyntheticDataset(entities=entities, relationships=relationships)
    validate_organizational_dataset(dataset, counts)
    validate_project_dataset(dataset, config.reference_date)
    return dataset


def validate_organizational_dataset(dataset: SyntheticDataset, expected_counts: dict[str, int] | None = None) -> None:
    """Validate IDs, references, employee assignments, office coverage, and hierarchy."""
    id_to_entity: dict[str, Entity] = {}
    natural_ids: set[tuple[str, str]] = set()
    for entity in dataset.entities:
        id_field = next(name for name in type(entity).model_fields if name.endswith("_id"))
        entity_id = getattr(entity, id_field)
        key = (entity.entity_type, entity_id)
        if entity_id in id_to_entity or key in natural_ids:
            raise ValueError(f"duplicate entity ID: {entity_id}")
        id_to_entity[entity_id] = entity
        natural_ids.add(key)
    identities: set[tuple[str, str, str]] = set()
    for edge in dataset.relationships:
        if edge.identity in identities:
            raise ValueError(f"duplicate relationship: {edge.identity}")
        identities.add(edge.identity)
        source = id_to_entity.get(edge.source_id)
        target = id_to_entity.get(edge.target_id)
        if source is None or target is None:
            raise ValueError(f"relationship has missing endpoint: {edge.identity}")
        if (source.entity_type, target.entity_type) != (edge.source_type, edge.target_type):
            raise ValueError(f"relationship endpoint type mismatch: {edge.identity}")

    employees = [entity for entity in dataset.entities if isinstance(entity, Employee)]
    departments = [entity for entity in dataset.entities if isinstance(entity, Department)]
    offices = [entity for entity in dataset.entities if isinstance(entity, Office)]
    ceos = [employee for employee in employees if employee.job_title == "CEO"]
    if len(ceos) != 1:
        raise ValueError("dataset must contain exactly one CEO")
    by_employee: dict[str, list[Relationship]] = {employee.employee_id: [] for employee in employees}
    for edge in dataset.relationships:
        if edge.source_type == "Employee":
            by_employee[edge.source_id].append(edge)
    office_ids_by_department: dict[str, set[str]] = {department.department_id: set() for department in departments}
    leaders_by_department: dict[str, list[str]] = {department.department_id: [] for department in departments}
    for edge in dataset.relationships:
        if edge.relationship_type == "LOCATED_AT":
            office_ids_by_department[edge.source_id].add(edge.target_id)
        elif edge.relationship_type == "LEADS":
            leaders_by_department[edge.target_id].append(edge.source_id)
    if set(id_to_entity[edge.target_id].office_id for edge in dataset.relationships if edge.relationship_type == "BASED_AT") - set(o.office_id for o in offices):
        raise ValueError("employee references an unknown office")
    for department in departments:
        if not office_ids_by_department[department.department_id]:
            raise ValueError(f"department {department.department_id} has no office")
        leaders = leaders_by_department[department.department_id]
        if len(leaders) != 1:
            raise ValueError(f"department {department.department_id} must have exactly one leader")
        lead_dept = [e for e in dataset.relationships if e.relationship_type == "WORKS_IN" and e.source_id == leaders[0] and e.target_id == department.department_id]
        if len(lead_dept) != 1:
            raise ValueError("department leader must belong to their department")
    manager_of: dict[str, str] = {}
    for employee in employees:
        edges = by_employee[employee.employee_id]
        works = [edge for edge in edges if edge.relationship_type == "WORKS_IN"]
        bases = [edge for edge in edges if edge.relationship_type == "BASED_AT"]
        reports = [edge for edge in edges if edge.relationship_type == "REPORTS_TO"]
        if len(works) != 1 or len(bases) != 1:
            raise ValueError("every employee must have exactly one department and office")
        if bases[0].target_id not in office_ids_by_department[works[0].target_id]:
            raise ValueError("employee office must be associated with their department")
        if employee == ceos[0]:
            if reports:
                raise ValueError("CEO must not report to another employee")
        else:
            if len(reports) != 1:
                raise ValueError("every non-CEO employee must report to exactly one manager")
            manager_of[employee.employee_id] = reports[0].target_id
    for employee_id in manager_of:
        seen: set[str] = set()
        current = employee_id
        while current in manager_of:
            if current in seen:
                raise ValueError("reporting hierarchy contains a cycle")
            seen.add(current)
            current = manager_of[current]
    if expected_counts:
        type_to_key = {"Employee": "employees", "Department": "departments", "Office": "offices", "Project": "projects", "Skill": "skills", "Technology": "technologies", "Client": "clients"}
        for entity_type, key in type_to_key.items():
            actual = sum(entity.entity_type == entity_type for entity in dataset.entities)
            if actual != expected_counts[key]:
                raise ValueError(f"expected {expected_counts[key]} {key}, found {actual}")


def validate_project_dataset(dataset: SyntheticDataset, reference_date: date) -> None:
    """Validate project ownership, staffing, lifecycle dates, and workload."""
    projects = [entity for entity in dataset.entities if isinstance(entity, Project)]
    employees = {entity.employee_id: entity for entity in dataset.entities if isinstance(entity, Employee)}
    skills = {entity.skill_id for entity in dataset.entities if isinstance(entity, Skill)}
    technologies = {entity.technology_id for entity in dataset.entities if isinstance(entity, Technology)}
    by_project: dict[str, list[Relationship]] = {project.project_id: [] for project in projects}
    by_employee: dict[str, list[Relationship]] = {employee_id: [] for employee_id in employees}
    for edge in dataset.relationships:
        if edge.target_type == "Project" and edge.target_id in by_project:
            by_project[edge.target_id].append(edge)
        if edge.source_type == "Project" and edge.source_id in by_project:
            by_project[edge.source_id].append(edge)
        if edge.source_type == "Employee" and edge.source_id in by_employee:
            by_employee[edge.source_id].append(edge)
    project_by_id = {project.project_id: project for project in projects}
    for project in projects:
        edges = by_project[project.project_id]
        managers = [edge for edge in edges if edge.relationship_type == "MANAGES"]
        owners = [edge for edge in edges if edge.relationship_type == "OWNS"]
        assignments = [edge for edge in edges if edge.relationship_type == "WORKS_ON"]
        requirements = [edge for edge in edges if edge.relationship_type == "REQUIRES_SKILL"]
        technologies_used = [edge for edge in edges if edge.relationship_type == "USES_TECHNOLOGY"]
        if len(managers) != 1 or len(owners) != 1:
            raise ValueError(f"project {project.project_id} must have exactly one manager and owner")
        if not assignments or not requirements or not technologies_used:
            raise ValueError(f"project {project.project_id} needs assignments, skill requirements, and technologies")
        if project.status == ProjectStatus.PLANNED and project.start_date <= reference_date:
            raise ValueError("planned project must start after the reference date")
        if project.status == ProjectStatus.ACTIVE and not (project.start_date <= reference_date <= project.end_date):
            raise ValueError("active project must span the reference date")
        if project.status == ProjectStatus.COMPLETED and project.end_date >= reference_date:
            raise ValueError("completed project must end before the reference date")
        manager_id = managers[0].source_id
        manager_work = [edge for edge in assignments if edge.source_id == manager_id]
        if len(manager_work) != 1:
            raise ValueError("project manager must have exactly one corresponding WORKS_ON relationship")
        if not all(edge.target_id in skills for edge in requirements):
            raise ValueError("project skill requirement references an unknown skill")
        if not all(edge.target_id in technologies for edge in technologies_used):
            raise ValueError("project technology reference is unknown")
        for assignment in assignments:
            employee = employees.get(assignment.source_id)
            if employee is None:
                raise ValueError("project assignment references an unknown employee")
            props = assignment.properties
            assignment_start = date.fromisoformat(props["start_date"])
            assignment_end = date.fromisoformat(props["end_date"])
            if assignment_start < project.start_date or assignment_end > project.end_date:
                raise ValueError("assignment period must be contained within project dates")
            if assignment_start < employee.hire_date:
                raise ValueError("assignment cannot start before employment")
            if employee.termination_date and assignment_end > employee.termination_date:
                raise ValueError("assignment cannot continue after employment")
            if employee.employment_status == EmploymentStatus.TERMINATED and assignment_end > reference_date:
                raise ValueError("terminated employee cannot have a future assignment")

    # Verify project dependencies form a directed acyclic graph.
    dependencies: dict[str, list[str]] = {project.project_id: [] for project in projects}
    for edge in dataset.relationships:
        if edge.relationship_type == "DEPENDS_ON":
            if edge.source_id not in project_by_id or edge.target_id not in project_by_id:
                raise ValueError("project dependency references an unknown project")
            dependencies[edge.source_id].append(edge.target_id)
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(project_id: str) -> None:
        if project_id in visiting:
            raise ValueError("project dependencies contain a cycle")
        if project_id in visited:
            return
        visiting.add(project_id)
        for dependency_id in dependencies[project_id]:
            visit(dependency_id)
        visiting.remove(project_id)
        visited.add(project_id)

    for project_id in dependencies:
        visit(project_id)

    # Only WORKS_ON carries load. MANAGES is deliberately not added here, so a
    # project manager represented by both edges contributes one allocation.
    workloads: dict[str, list[tuple[date, date, float]]] = {}
    for project in projects:
        if project.status == ProjectStatus.CANCELLED:
            continue
        for assignment in by_project[project.project_id]:
            if assignment.relationship_type != "WORKS_ON":
                continue
            employee_id = assignment.source_id
            start = date.fromisoformat(assignment.properties["start_date"])
            end = date.fromisoformat(assignment.properties["end_date"])
            allocation = assignment.properties["allocation_percentage"]
            if not _assignment_fits(employee_id, start, end, allocation, workloads):
                raise ValueError(f"employee {employee_id} exceeds 100% concurrent allocation")
            workloads.setdefault(employee_id, []).append((start, end, allocation))
