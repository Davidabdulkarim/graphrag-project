"""Command-line entry point for local GraphRAG operations."""

import argparse
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
import logging
import re
import sys
from threading import Lock

from neo4j import GraphDatabase, Session

from graphrag.chatbot import MAX_PROCESS_REQUESTS, MIN_QUESTION_REQUESTS, Chat, ChatError, provider_diagnostic
from graphrag.config import LLMConfigIssue, LLMConfigurationError, Settings, get_settings
from graphrag.constraints import initialize_constraints
from graphrag.identity import ExecutionMode, IdentityError, local_context, require_local_chat
from graphrag.ingestion import DatasetIngestionError, IngestionSummary, ingest_dataset
from graphrag.llm import open_provider
from graphrag.llm.contracts import ProviderError
from graphrag.synthetic_data.config import load_synthetic_data_config
from graphrag.synthetic_data.generator import generate_initial_dataset, initial_counts


_NEO4J_LOG_ORIGINS = (
    "neo4j",
    "neo4j.auth_management",
    "neo4j.io",
    "neo4j.notifications",
    "neo4j.pool",
    "neo4j.session",
)
_database_logging_lock = Lock()
_database_logging_scopes = 0
_database_logging_cleanup = ExitStack()


@contextmanager
def _database_logging() -> Iterator[None]:
    """Mute verified driver origins before handler dispatch during CLI database work."""
    global _database_logging_scopes

    with _database_logging_lock:
        if _database_logging_scopes == 0:
            def drop_driver_record(_record: logging.LogRecord) -> bool:
                return False

            with ExitStack() as setup:
                for name in _NEO4J_LOG_ORIGINS:
                    logger = logging.getLogger(name)
                    setup.callback(logger.removeFilter, drop_driver_record)
                    logger.addFilter(drop_driver_record)

                # Keep the default CLI diagnostic without a separate lastResort
                # message. Configured handlers still receive ingestion records.
                ingestion = logging.getLogger("graphrag.ingestion")
                handler = logging.NullHandler()
                setup.callback(ingestion.removeHandler, handler)
                ingestion.addHandler(handler)
                _database_logging_cleanup.enter_context(setup.pop_all())
        _database_logging_scopes += 1

    try:
        yield
    finally:
        with _database_logging_lock:
            _database_logging_scopes -= 1
            if _database_logging_scopes == 0:
                _database_logging_cleanup.close()


@contextmanager
def _database_session(settings: Settings) -> Iterator[Session]:
    with _database_logging():
        with GraphDatabase.driver(
            settings.neo4j_uri,
            auth=(settings.neo4j_username, settings.neo4j_password.get_secret_value()),
        ) as driver:
            with driver.session(database=settings.neo4j_database) as session:
                yield session


def _connection_success(uri: str) -> str:
    # Display only ordinary Neo4j endpoints. Other URI components may contain secrets.
    if re.fullmatch(
        r"(?:bolt|neo4j)(?:\+s|\+ssc)?://"
        r"(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]+)?/?",
        uri,
    ):
        return f"Connected to Neo4j successfully ({uri})."
    return "Connected to Neo4j successfully."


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
        with _database_session(settings) as session:
            session.run("RETURN 1").consume()
    except Exception as exc:
        print(
            f"Neo4j connection failed ({type(exc).__name__}). "
            "Check the configured URI, credentials, and database availability.",
            file=sys.stderr,
        )
        return 1

    print(_connection_success(settings.neo4j_uri))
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
        with _database_session(settings) as session:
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


def _summary_text(summary: IngestionSummary) -> str:
    return (
        f"Nodes: {summary.nodes_processed} processed, {summary.nodes_created} created\n"
        f"Relationships: {summary.relationships_processed} processed, "
        f"{summary.relationships_created} created"
    )


def _ingestion_failure(error: DatasetIngestionError) -> str:
    # The orchestrator's public message contains only controlled batch metadata.
    message = str(error)
    if error.commit_outcome == "not_started":
        return f"{message}\nNo dataset batches ran."
    if error.commit_outcome == "unknown":
        return (
            f"{message}\nThe failed batch may have committed. "
            "After correcting the problem, replay the same full input."
        )
    return message


def _fail(message: str) -> int:
    print(message, file=sys.stderr)
    return 1


_UNCONFIRMED_IMPORT = (
    "Confirmed progress is unavailable and the transaction outcome may be unknown. "
    "After correcting the problem, replay the same full input."
)


def _import_synthetic(synthetic_config: str | None, batch_size: int) -> int:
    try:
        config = load_synthetic_data_config(synthetic_config)
    except Exception:
        return _fail("Synthetic configuration failed. Check the synthetic YAML file.")

    try:
        dataset = generate_initial_dataset(config)
        expected_counts = initial_counts(config)
    except Exception:
        return _fail("Synthetic dataset generation failed. Check the synthetic configuration.")

    try:
        settings = get_settings()
    except Exception:
        return _fail("Application configuration failed. Check config.yml and environment/.env settings.")

    failure: str | None = None
    summary: IngestionSummary | None = None
    constraints_ready = False
    try:
        with _database_session(settings) as session:
            try:
                initialize_constraints(session)
                constraints_ready = True
                summary = ingest_dataset(
                    session, dataset, config.reference_date,
                    expected_counts=expected_counts, batch_size=batch_size,
                )
            except Exception as exc:
                # Save the primary diagnostic before the context managers close.
                if not constraints_ready:
                    failure = (
                        "Neo4j identity constraint initialization or verification failed. "
                        "No dataset batches ran."
                    )
                elif isinstance(exc, DatasetIngestionError):
                    failure = _ingestion_failure(exc)
                else:
                    failure = f"Unexpected dataset ingestion failure. {_UNCONFIRMED_IMPORT}"
    except Exception:
        if failure is None and summary is not None:
            failure = (
                "Ingestion completed, but Neo4j cleanup failed. Confirmed counts:\n"
                f"{_summary_text(summary)}"
            )
        elif failure is None and not constraints_ready:
            failure = (
                "Neo4j connection or session setup failed. "
                "Check application settings and database availability."
            )

    if failure is not None:
        return _fail(failure)
    if summary is None:
        return _fail(f"Dataset ingestion returned no summary. {_UNCONFIRMED_IMPORT}")
    print(_summary_text(summary))
    return 0


_BATCH_SIZE_ERROR = "Batch size must be a positive integer."
_REQUEST_COUNT_ERROR = (
    f"Maximum requests must be an integer from {MIN_QUESTION_REQUESTS} through {MAX_PROCESS_REQUESTS}."
)


class _ChatCommand(Exception):
    pass


def _chat_display(text: str, stream) -> str:
    encoding = getattr(stream, "encoding", None)
    if encoding is None:
        return text
    return text.encode(encoding, errors="backslashreplace").decode(encoding)


def _chat_input(prompt: str) -> str:
    try:
        text = input(_chat_display(prompt, sys.stdout))
    except EOFError:
        raise _ChatCommand("/quit") from None
    command = text.strip()
    if command in {"/cancel", "/reset", "/quit"}:
        raise _ChatCommand(command)
    return text


def _chat(*, mode: ExecutionMode, live: bool, allow_paid: bool, confirm_gemini_free_tier: bool, max_requests: int) -> int:
    try:
        require_local_chat(mode)
    except IdentityError as error:
        return _fail(error.issue.value)
    if not live:
        return _fail("Live model requests require --live.")
    failure = None
    stage = "Provider configuration failed. Check the model settings and authorization flags."
    interrupted = False
    try:
        with ExitStack() as resources:
            try:
                try:
                    provider = resources.enter_context(open_provider(
                        live=live, allow_paid=allow_paid, confirm_gemini_free_tier=confirm_gemini_free_tier,
                    ))
                except LLMConfigurationError as error:
                    if isinstance(error.issue, LLMConfigIssue):
                        return _fail(error.issue.value)
                    raise
                stage = "Chat database setup failed. Check the application settings and database availability."
                settings = get_settings()
                resources.enter_context(_database_logging())
                driver = resources.enter_context(GraphDatabase.driver(
                    settings.neo4j_uri,
                    auth=(settings.neo4j_username, settings.neo4j_password.get_secret_value()),
                    connection_timeout=2.0, connection_acquisition_timeout=3.0, max_transaction_retry_time=0.0,
                ))

                def session():
                    return driver.session(database=settings.neo4j_database)

                stage = "Chat failed."
                chat = Chat(provider, session, context_factory=local_context, max_requests=max_requests)
                while chat.remaining_requests >= MIN_QUESTION_REQUESTS:
                    try:
                        question = _chat_input("Question (/cancel, /reset, /quit): ")
                        if question.strip():
                            print(_chat_display(chat.ask(question, _chat_input), sys.stdout))
                    except _ChatCommand as command:
                        if command.args[0] == "/quit":
                            break
                        if command.args[0] == "/reset":
                            chat.reset()
                    except ChatError as error:
                        print(_chat_display(str(error), sys.stderr), file=sys.stderr)
                else:
                    print("There is insufficient request budget for another question.", file=sys.stderr)
            except KeyboardInterrupt:
                interrupted = True
            except ProviderError as error:
                failure = provider_diagnostic(error)
            except Exception:
                failure = stage
    except KeyboardInterrupt:
        interrupted = True
    except Exception:
        if failure is None and not interrupted:
            failure = "Chat resource cleanup failed."
    if failure is not None:
        return _fail(failure)
    return 130 if interrupted else 0


class _SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        if message == f"argument --batch-size: {_BATCH_SIZE_ERROR}":
            diagnostic = _BATCH_SIZE_ERROR
        elif message == f"argument --max-requests: {_REQUEST_COUNT_ERROR}":
            diagnostic = _REQUEST_COUNT_ERROR
        else:
            diagnostic = "Invalid command or arguments. Use --help for usage."
        self.print_usage(sys.stderr)
        self.exit(2, f"{diagnostic}\n")


def _positive_batch_size(value: str) -> int:
    if not value.isascii() or not value.isdecimal():
        raise argparse.ArgumentTypeError(_BATCH_SIZE_ERROR)
    try:
        size = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(_BATCH_SIZE_ERROR) from None
    if size < 1:
        raise argparse.ArgumentTypeError(_BATCH_SIZE_ERROR)
    return size


def _request_count(value: str) -> int:
    if not value.isascii() or not value.isdecimal():
        raise argparse.ArgumentTypeError(_REQUEST_COUNT_ERROR)
    try:
        count = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(_REQUEST_COUNT_ERROR) from None
    if not MIN_QUESTION_REQUESTS <= count <= MAX_PROCESS_REQUESTS:
        raise argparse.ArgumentTypeError(_REQUEST_COUNT_ERROR)
    return count


def main() -> None:
    parser = _SafeArgumentParser(
        prog="graphrag", description="Graph-first GraphRAG CLI", allow_abbrev=False,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check-db", help="Check the Neo4j connection", allow_abbrev=False)
    commands.add_parser(
        "init-constraints", help="Initialize Neo4j identity constraints", allow_abbrev=False,
    )
    chat = commands.add_parser(
        "chat", help="Ask questions in local development mode",
        description="Local development with synthetic data only. No user authentication or access filtering.",
        allow_abbrev=False,
    )
    chat.add_argument("--live", action="store_true", help="Authorize live model requests")
    billing = chat.add_mutually_exclusive_group()
    billing.add_argument("--allow-paid", action="store_true", help="Authorize OpenAI charges")
    billing.add_argument("--confirm-gemini-free-tier", action="store_true", help="Confirm the Gemini key's Free Tier project")
    chat.add_argument(
        "--max-requests", type=_request_count, default=MAX_PROCESS_REQUESTS, metavar="N",
        help=f"Limit attempted model requests for this chat ({MIN_QUESTION_REQUESTS} to {MAX_PROCESS_REQUESTS}, "
        f"default: {MAX_PROCESS_REQUESTS})",
    )
    importer = commands.add_parser(
        "import-synthetic", help="Generate and import Dataset 1", allow_abbrev=False,
    )
    importer.add_argument(
        "--synthetic-config", metavar="PATH", help="Synthetic YAML file (default: synthetic_data.yml)",
    )
    importer.add_argument(
        "--batch-size", metavar="N", type=_positive_batch_size, default=500,
        help="Maximum records per batch (default: 500)",
    )
    args = parser.parse_args()

    if args.command == "check-db":
        raise SystemExit(check_database())
    if args.command == "init-constraints":
        raise SystemExit(init_constraints())
    if args.command == "chat":
        raise SystemExit(_chat(mode=ExecutionMode.LOCAL, live=args.live, allow_paid=args.allow_paid,
                               confirm_gemini_free_tier=args.confirm_gemini_free_tier,
                               max_requests=args.max_requests))
    raise SystemExit(_import_synthetic(args.synthetic_config, args.batch_size))


if __name__ == "__main__":
    main()
