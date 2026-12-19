"""Neo4j schema constraints derived from the graph identity mapping."""

from neo4j import ManagedTransaction, Session

from graphrag.synthetic_data.graph_mapping import ENTITY_ID_FIELDS


def constraint_name(label: str, property_name: str) -> str:
    """Return the stable name used for an entity identity constraint."""

    return f"uq_{label.lower()}_{property_name.lower()}"


class IdentityConstraintsError(RuntimeError):
    """The database does not have the required entity identity constraints."""


def verify_identity_constraints(session: Session | ManagedTransaction) -> None:
    """Verify required uniqueness constraints without changing the database."""
    expected: dict[str, tuple[str, str]] = {}
    for label, property_name in ENTITY_ID_FIELDS.items():
        name = constraint_name(label, property_name)
        expected[name] = (label, property_name)

    records = session.run("SHOW CONSTRAINTS").data()
    found = {
        record["name"]: record
        for record in records
        if record.get("name") in expected
    }
    for name, (label, property_name) in expected.items():
        record = found.get(name)
        if record is None:
            raise IdentityConstraintsError(f"Neo4j constraint verification failed: missing {name}")
        if (
            record.get("type") != "UNIQUENESS"
            or record.get("labelsOrTypes") != [label]
            or record.get("properties") != [property_name]
        ):
            raise IdentityConstraintsError(
                f"Neo4j constraint verification failed: {name} has unexpected definition"
            )


def initialize_constraints(session: Session) -> None:
    """Create and verify uniqueness constraints for all mapped entity types."""
    for label, property_name in ENTITY_ID_FIELDS.items():
        name = constraint_name(label, property_name)
        session.run(
            f"CREATE CONSTRAINT {name} IF NOT EXISTS "
            f"FOR (n:{label}) REQUIRE n.{property_name} IS UNIQUE"
        ).consume()
    verify_identity_constraints(session)
