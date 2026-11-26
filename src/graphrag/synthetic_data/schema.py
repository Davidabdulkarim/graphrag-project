"""Typed business entities and relationships for the enterprise graph."""

from datetime import date
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EmploymentStatus(StrEnum):
    ACTIVE = "active"
    ON_LEAVE = "on_leave"
    INACTIVE = "inactive"
    TERMINATED = "terminated"


class ProjectStatus(StrEnum):
    PLANNED = "planned"
    ACTIVE = "active"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class ProjectPriority(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class Proficiency(StrEnum):
    BEGINNER = "beginner"
    INTERMEDIATE = "intermediate"
    ADVANCED = "advanced"
    EXPERT = "expert"


class Employee(StrictModel):
    entity_type: Literal["Employee"] = "Employee"
    employee_id: str = Field(min_length=1)
    first_name: str = Field(min_length=1)
    last_name: str = Field(min_length=1)
    email: str = Field(min_length=3)
    job_title: str = Field(min_length=1)
    hire_date: date
    employment_status: EmploymentStatus
    termination_date: date | None = None

    @model_validator(mode="after")
    def valid_employment_dates(self) -> "Employee":
        if self.termination_date and self.termination_date < self.hire_date:
            raise ValueError("termination_date cannot precede hire_date")
        if self.employment_status == EmploymentStatus.TERMINATED and not self.termination_date:
            raise ValueError("terminated employees require termination_date")
        return self


class Department(StrictModel):
    entity_type: Literal["Department"] = "Department"
    department_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    description: str = Field(min_length=1)


class Project(StrictModel):
    entity_type: Literal["Project"] = "Project"
    project_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    description: str = Field(min_length=1)
    status: ProjectStatus
    priority: ProjectPriority
    start_date: date
    end_date: date
    budget: float = Field(ge=0)
    currency: str = Field(pattern=r"^[A-Z]{3}$")

    @model_validator(mode="after")
    def valid_project_dates(self) -> "Project":
        if self.end_date < self.start_date:
            raise ValueError("end_date cannot precede start_date")
        return self


class Skill(StrictModel):
    entity_type: Literal["Skill"] = "Skill"
    skill_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    category: str = Field(min_length=1)
    description: str = Field(min_length=1)


class Technology(StrictModel):
    entity_type: Literal["Technology"] = "Technology"
    technology_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    category: str = Field(min_length=1)
    description: str = Field(min_length=1)


class Client(StrictModel):
    entity_type: Literal["Client"] = "Client"
    client_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    industry: str = Field(min_length=1)
    country: str = Field(min_length=1)


class Office(StrictModel):
    entity_type: Literal["Office"] = "Office"
    office_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    city: str = Field(min_length=1)
    country: str = Field(min_length=1)


Entity = Annotated[Employee | Department | Project | Skill | Technology | Client | Office, Field(discriminator="entity_type")]


class EmptyProperties(StrictModel):
    pass


class HasSkillProperties(StrictModel):
    proficiency: Proficiency
    years_experience: float = Field(ge=0)


class WorksOnProperties(StrictModel):
    role: str = Field(min_length=1)
    allocation_percentage: float = Field(gt=0, le=100)
    start_date: date
    end_date: date

    @model_validator(mode="after")
    def valid_dates(self) -> "WorksOnProperties":
        if self.end_date < self.start_date:
            raise ValueError("assignment end_date cannot precede start_date")
        return self


class RequiresSkillProperties(StrictModel):
    required_proficiency: Proficiency


class TechnologyExperienceProperties(StrictModel):
    years_experience: float = Field(ge=0)


RelationshipType = Literal[
    "WORKS_IN", "REPORTS_TO", "WORKS_ON", "MANAGES", "LEADS", "HAS_SKILL",
    "BASED_AT", "HAS_EXPERIENCE_WITH", "REQUIRES_SKILL", "USES_TECHNOLOGY",
    "DEPENDS_ON", "DELIVERED_FOR", "OWNS", "LOCATED_AT", "RELATED_TO",
]
EntityType = Literal["Employee", "Department", "Project", "Skill", "Technology", "Client", "Office"]
RelationshipProperties = EmptyProperties | HasSkillProperties | WorksOnProperties | RequiresSkillProperties | TechnologyExperienceProperties

RELATIONSHIP_ENDPOINTS: dict[str, tuple[str, str]] = {
    "WORKS_IN": ("Employee", "Department"), "REPORTS_TO": ("Employee", "Employee"),
    "WORKS_ON": ("Employee", "Project"), "MANAGES": ("Employee", "Project"),
    "LEADS": ("Employee", "Department"), "HAS_SKILL": ("Employee", "Skill"),
    "BASED_AT": ("Employee", "Office"), "HAS_EXPERIENCE_WITH": ("Employee", "Technology"),
    "REQUIRES_SKILL": ("Project", "Skill"), "USES_TECHNOLOGY": ("Project", "Technology"),
    "DEPENDS_ON": ("Project", "Project"), "DELIVERED_FOR": ("Project", "Client"),
    "OWNS": ("Department", "Project"), "LOCATED_AT": ("Department", "Office"),
    "RELATED_TO": ("Skill", "Technology"),
}


class Relationship(StrictModel):
    """A directed edge; identity excludes mutable properties and revision."""

    relationship_type: RelationshipType
    source_type: EntityType
    source_id: str = Field(min_length=1)
    target_type: EntityType
    target_id: str = Field(min_length=1)
    properties: dict = Field(default_factory=dict)
    revision: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def validate_properties(self) -> "Relationship":
        expected_source, expected_target = RELATIONSHIP_ENDPOINTS[self.relationship_type]
        if (self.source_type, self.target_type) != (expected_source, expected_target):
            raise ValueError(f"{self.relationship_type} must connect {expected_source} to {expected_target}")
        property_models: dict[str, type[BaseModel]] = {
            "HAS_SKILL": HasSkillProperties,
            "WORKS_ON": WorksOnProperties,
            "REQUIRES_SKILL": RequiresSkillProperties,
            "HAS_EXPERIENCE_WITH": TechnologyExperienceProperties,
        }
        model = property_models.get(self.relationship_type, EmptyProperties)
        self.properties = model.model_validate(self.properties).model_dump(mode="json")
        return self

    @property
    def identity(self) -> tuple[str, str, str]:
        return (self.source_id, self.relationship_type, self.target_id)
