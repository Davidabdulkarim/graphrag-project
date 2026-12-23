"""Question-local publication selection and short-lived read capabilities."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from threading import Event
from typing import Protocol
from uuid import UUID

from graphrag.publication import Publication, PublicationSource, ReaderResource, require_publication
from graphrag.audit import AuditEventType as Kind, AuditOutcome as Outcome, AuditReason as Reason, AuditRecorder

from .contracts import AccessDenied, _ResourceLimit


def _untimed() -> None:
    """Standalone published reads have no conversation clock."""


class PublishedSource(PublicationSource, Protocol):
    """Trusted adapter. current() verifies continuity and writer exclusion on every lookup."""

    def reader_generation(self, publication: Publication) -> UUID: ...
    def open_reader(self, publication: Publication, generation: UUID) -> AbstractContextManager[ReaderResource]:
        """Pin the selected generation for the entire session, including managed retries."""
        ...


@dataclass(frozen=True, slots=True, repr=False)
class PublishedGraph:
    source: PublishedSource
    namespace: str
    schema_version: str
    audit: AuditRecorder

    def __post_init__(self):
        if type(self.audit) is not AuditRecorder:
            raise ValueError("Missing publication audit recorder.")

    def bind(self, *, clock: Callable[[], datetime], request_id: UUID | None = None,
             conversation_id: UUID | None = None) -> "PublicationBinding":
        return self._bind(clock, request_id, conversation_id, _untimed)

    def _bind(self, clock, request_id, conversation_id, check_time):
        check_time()
        with self.audit.record(Kind.BIND, request_id=request_id, conversation_id=conversation_id) as event:
            try:
                binding = self._select(clock, request_id, conversation_id, check_time)
            except _ResourceLimit:
                event.finish(Outcome.DENIED, Reason.RESOURCE_LIMIT)
                raise
            except AccessDenied:
                event.finish(Outcome.DENIED, Reason.PUBLICATION)
                raise
            event.finish(Outcome.SUCCESS, publication_id=binding.publication.publication_id)
            return binding

    def _select(self, clock, request_id, conversation_id, check_time):
        try:
            check_time()
            publication = require_publication(
                self.source, namespace=self.namespace, schema_version=self.schema_version, clock=clock,
            )
            check_time()
            generation = self.source.reader_generation(publication)
            binding = PublicationBinding(self, publication, generation, clock, request_id, conversation_id,
                                         check_time=check_time)
            binding.check()
            return binding
        except _ResourceLimit:
            raise
        except Exception:
            pass
        raise AccessDenied()


@dataclass(frozen=True, slots=True, repr=False)
class PublicationBinding:
    """A failed continuity check ends this question, even if the source recovers."""

    graph: PublishedGraph
    publication: Publication
    generation: UUID
    clock: Callable[[], datetime]
    request_id: UUID | None
    conversation_id: UUID | None
    _invalid: Event = field(default_factory=Event, init=False, compare=False)
    check_time: Callable[[], None] = field(default=_untimed, compare=False, kw_only=True)

    def release_denial(self, error: Exception) -> Reason:
        """Report the failed check without re-reading a potentially changed selector."""
        if isinstance(error, _ResourceLimit):
            return Reason.RESOURCE_LIMIT
        return Reason.PUBLICATION if self._invalid.is_set() else Reason.AUTHORITY

    def check(self) -> None:
        self.check_time()
        if (self._invalid.is_set() or type(self.publication) is not Publication
                or type(self.generation) is not UUID or not self.generation.int):
            raise AccessDenied()
        try:
            generation = self.graph.source.reader_generation(self.publication)
            self.check_time()
            if type(generation) is UUID and generation == self.generation:
                require_publication(
                    self.graph.source, namespace=self.graph.namespace, schema_version=self.graph.schema_version,
                    clock=self.clock, pinned=self.publication,
                )
                self.check_time()
                if not self._invalid.is_set():
                    return
        except _ResourceLimit:
            raise
        except Exception:
            pass
        self._invalid.set()
        raise AccessDenied()

    @contextmanager
    def session(self) -> Iterator["BoundSession"]:
        with self.graph.audit.record(Kind.SESSION, request_id=self.request_id, conversation_id=self.conversation_id,
                                     publication_id=self.publication.publication_id) as event:
            try:
                with self._open() as bound:
                    yield bound
            except _ResourceLimit:
                event.finish(Outcome.DENIED, Reason.RESOURCE_LIMIT)
                raise
            except AccessDenied:
                if self._invalid.is_set():
                    event.finish(Outcome.DENIED, Reason.PUBLICATION)
                else:
                    event.finish(Outcome.DENIED, Reason.SCOPE)
                raise
            event.finish(Outcome.SUCCESS)
        self.check()

    @contextmanager
    def _open(self) -> Iterator["BoundSession"]:
        self.check()
        primary = None
        bound = None
        try:
            with self.graph.source.open_reader(self.publication, self.generation) as resource:
                if (type(resource) is not ReaderResource or type(resource.generation) is not UUID
                        or resource.generation != self.generation or resource.session is None):
                    raise AccessDenied()
                self.check()
                bound = BoundSession(self, resource, _ISSUER)
                try:
                    yield bound
                except BaseException as error:
                    primary = error
                    raise
                finally:
                    bound._closed = True
        except Exception as error:
            if primary is not None and not isinstance(primary, Exception):
                raise primary
            if isinstance(error, _ResourceLimit) and primary is None:
                raise
            if error is primary:
                try:
                    self.check()
                except _ResourceLimit:
                    # Preserve the original timeout through successful adapter cleanup.
                    if not isinstance(primary, _ResourceLimit):
                        raise
                raise
        else:
            if primary is not None and not isinstance(primary, Exception):
                raise primary
            # A suppressing adapter must not allow partial-answer recovery.
            if bound is not None and primary is None:
                self.check()
                return
        self._invalid.set()
        raise AccessDenied()


_ISSUER = object()


class BoundSession:
    """Issued only for the lifetime of PublicationBinding.session()."""

    __slots__ = ("_binding", "_resource", "_closed")

    def __init__(self, binding: PublicationBinding, resource: ReaderResource, issuer: object):
        if issuer is not _ISSUER:
            raise AccessDenied()
        self._binding = binding
        self._resource = resource
        self._closed = False

    def __reduce__(self):
        # A copied session would retain its own open flag after the original closed.
        raise TypeError("Bound sessions cannot be copied or serialized.")

    def check(self) -> None:
        if self._closed or self._resource.generation != self._binding.generation:
            raise AccessDenied()
        self._binding.check()
