"""Command-line entry point for local GraphRAG operations."""

import argparse
import sys

from neo4j import GraphDatabase

from graphrag.config import get_settings
from graphrag.constraints import initialize_constraints


def check_database() -> int:
    """Verify that Neo4j is reachable and credentials are accepted."""

    try:
        settings = get_settings()
    except Exception as exc:
        print(
            f"Configuration error ({type(exc).__name__}). "
            "Check config.yml and environment/.env settings.",
            file=sys.stderr,
        )
        return 1

    try:
        with GraphDatabase.driver(
            settings.neo4j_uri,
            auth=(settings.neo4j_username, settings.neo4j_password.get_secret_value()),
        ) as driver:
            with driver.session(database=settings.neo4j_database) as session:
                session.run("RETURN 1").consume()
    except Exception as exc:
        print(
            f"Neo4j connection failed ({type(exc).__name__}). "
            "Check the configured URI, credentials, and database availability.",
            file=sys.stderr,
        )
        return 1

    print(f"Connected to Neo4j successfully ({settings.neo4j_uri}).")
    return 0


def init_constraints() -> int:
    """Create and verify uniqueness constraints for mapped entity identities."""

    try:
        settings = get_settings()
    except Exception as exc:
        print(
            f"Configuration error ({type(exc).__name__}). "
            "Check config.yml and environment/.env settings.",
            file=sys.stderr,
        )
        return 1

    try:
        with GraphDatabase.driver(
            settings.neo4j_uri,
            auth=(settings.neo4j_username, settings.neo4j_password.get_secret_value()),
        ) as driver:
            with driver.session(database=settings.neo4j_database) as session:
                initialize_constraints(session)
    except Exception as exc:
        print(
            f"Neo4j constraint initialization failed ({type(exc).__name__}). "
            "Check database availability, permissions, and constraint definitions.",
            file=sys.stderr,
        )
        return 1

    print("Neo4j identity constraints initialized and verified.")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="graphrag", description="Graph-first GraphRAG CLI")
    parser.add_argument("command", choices=["check-db", "init-constraints"], help="Operation to run")
    args = parser.parse_args()

    if args.command == "check-db":
        raise SystemExit(check_database())
    if args.command == "init-constraints":
        raise SystemExit(init_constraints())


if __name__ == "__main__":
    main()
