"""Command-line entry point for local GraphRAG operations."""

import argparse
import sys

from neo4j import GraphDatabase

from graphrag.config import get_settings


def check_database() -> int:
    """Verify that Neo4j is reachable and credentials are accepted."""

    settings = get_settings()
    try:
        with GraphDatabase.driver(
            settings.neo4j_uri,
            auth=(settings.neo4j_username, settings.neo4j_password.get_secret_value()),
        ) as driver:
            with driver.session(database=settings.neo4j_database) as session:
                session.run("RETURN 1").consume()
    except Exception as exc:
        print(f"Neo4j connection failed: {exc}", file=sys.stderr)
        return 1

    print(f"Connected to Neo4j successfully ({settings.neo4j_uri}).")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="graphrag", description="Graph-first GraphRAG CLI")
    parser.add_argument("command", choices=["check-db"], help="Operation to run")
    args = parser.parse_args()

    if args.command == "check-db":
        raise SystemExit(check_database())


if __name__ == "__main__":
    main()
