"""Synthetic published reader for already-owned mock or isolated Neo4j test sessions."""

from contextlib import ExitStack, contextmanager
from datetime import timedelta
from uuid import uuid4
from weakref import finalize

from graphrag.authorization import AuthorizedGraphRetriever, PublishedGraph
from graphrag.audit import AuditRecorder, ConfigurationReference, InMemoryAuditJournal
from graphrag.publication import Publication, PublicationState, ReaderResource


class TestSource:
    __test__ = False

    def __init__(self, session, start):
        self.session = session
        self.generation = uuid4()
        self.active = Publication(
            publication_id=uuid4(), namespace="synthetic", target_id="test-graph", schema_version="1.0",
            input_sha256="ab" * 32, reference_date=start.date(), observed_at=start, verified_at=start,
            published_at=start, valid_until=start + timedelta(days=1), state=PublicationState.PUBLISHED,
        )
        self.journal = InMemoryAuditJournal(10000)
        self.graph = PublishedGraph(self, "synthetic", "1.0", AuditRecorder(self.journal, ConfigurationReference(1, 1)))

    def current(self):
        return self.active

    def reader_generation(self, publication):
        return self.generation

    @contextmanager
    def open_reader(self, publication, generation):
        yield ReaderResource(self.generation, self.session)


def fixture_reader(session, *, clock, context, **options):
    """Existing tests own the underlying session. Keep its capability for the reader's lifetime."""
    graph = TestSource(session, context.created_at).graph
    with ExitStack() as stack:
        bound = stack.enter_context(graph.bind(clock=clock, request_id=context.request_id).session())
        api = AuthorizedGraphRetriever(bound, context=context, **options)
        finalize(api, stack.pop_all().close)
        return api
