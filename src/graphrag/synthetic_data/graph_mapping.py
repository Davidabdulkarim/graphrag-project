"""Mapping from validated synthetic records to graph identities and endpoints."""

from collections.abc import Sequence

from graphrag.synthetic_data.schema import (
    RELATIONSHIP_ENDPOINTS,
    Client,
    Department,
    Employee,
    Entity,
    Office,
    Project,
    Relationship,
    Skill,
    Technology,
)
# Entity type names are also the Neo4j node labels. Keep identifier selection
# explicit so schema changes cannot silently alter persisted graph identity.
ENTITY_ID_FIELDS: dict[str, str] = {
    "Employee": "employee_id",
    "Department": "department_id",
    "Project": "project_id",
    "Skill": "skill_id",
    "Technology": "technology_id",
    "Client": "client_id",
    "Office": "office_id",
}

ENTITY_MODELS: dict[str, type[Entity]] = {
    "Employee": Employee,
    "Department": Department,
    "Project": Project,
    "Skill": Skill,
    "Technology": Technology,
    "Client": Client,
    "Office": Office,
}

RELATIONSHIP_TYPES = frozenset(RELATIONSHIP_ENDPOINTS)


def entity_identity(entity: Entity) -> tuple[str, str]:
    """Return the label-scoped stable identity used for graph nodes."""

    try:
        id_field = ENTITY_ID_FIELDS[entity.entity_type]
    except KeyError as exc:
        raise ValueError(f"unmapped entity type: {entity.entity_type}") from exc
    return entity.entity_type, getattr(entity, id_field)


def validate_entity_identities(entities: Sequence[Entity]) -> dict[tuple[str, str], Entity]:
    """Reject duplicate identities and raw IDs, returning entities by identity."""

    entities_by_identity: dict[tuple[str, str], Entity] = {}
    identities_by_raw_id: dict[str, tuple[str, str]] = {}
    for entity in entities:
        identity = entity_identity(entity)
        if identity in entities_by_identity:
            raise ValueError(f"duplicate entity identity: {identity}")
        previous_identity = identities_by_raw_id.get(identity[1])
        if previous_identity is not None:
            raise ValueError(f"duplicate entity ID: {identity[1]}")
        entities_by_identity[identity] = entity
        identities_by_raw_id[identity[1]] = identity
    return entities_by_identity


def validate_graph_references(
    entities: list[Entity], relationships: list[Relationship],
) -> None:
    """Reject duplicate graph identities and edges with invalid endpoints."""

    entities_by_identity = validate_entity_identities(entities)

    relationship_identities: set[tuple[str, str, str]] = set()
    for relationship in relationships:
        rel_type = relationship.relationship_type
        expected_endpoints = RELATIONSHIP_ENDPOINTS.get(rel_type)
        if expected_endpoints is None or rel_type not in RELATIONSHIP_TYPES:
            raise ValueError(f"unmapped relationship type: {rel_type}")
        declared_endpoints = (relationship.source_type, relationship.target_type)
        if declared_endpoints != expected_endpoints:
            raise ValueError(
                f"{rel_type} must connect {expected_endpoints[0]} to {expected_endpoints[1]}"
            )

        identity = relationship.identity
        if identity in relationship_identities:
            raise ValueError(f"duplicate relationship: {identity}")
        relationship_identities.add(identity)

        source_identity = (relationship.source_type, relationship.source_id)
        target_identity = (relationship.target_type, relationship.target_id)
        if source_identity not in entities_by_identity or target_identity not in entities_by_identity:
            raise ValueError(f"relationship has missing endpoint: {identity}")
