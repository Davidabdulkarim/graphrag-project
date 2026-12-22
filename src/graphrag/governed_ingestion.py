"""Shared build workflow and process-local controller for trusted synthetic integrations."""

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime
from enum import Enum
from threading import Lock
from typing import Protocol
from uuid import UUID, uuid4

from neo4j import Session

from graphrag.audit import AuditEventType as Kind, AuditOutcome as Outcome, AuditReason as Reason, AuditRecorder
from graphrag.constraints import verify_identity_constraints
from graphrag.ingestion import (
    DatasetIngestionError, IngestionSummary, _execute_prepared, _prepare_dataset,
)
from graphrag.publication import Publication, PublicationError, PublicationState as State, ReaderResource, _token, _utc
from graphrag.reconciliation import _Snapshot, _reconcile, _snapshot
from graphrag.synthetic_data.config import EntityCounts
from graphrag.synthetic_data.generator import SyntheticDataset


class Target(Protocol):
    """Trusted resource, not a URI. Every operation must enforce the supplied generation.

    The provider pins one physical generation for the entire session, excludes other
    writers and rejects stale handles. Closing the writer must drain all transactions.
    Sealing is irreversible and survives until the generation is destroyed.
    """

    def generation(self) -> UUID: ...
    def drained(self, generation: UUID) -> bool: ...
    def writer(self, generation: UUID) -> AbstractContextManager[Session]: ...
    def seal(self, generation: UUID) -> None: ...
    def sealed(self, generation: UUID) -> bool: ...
    def verifier(self, generation: UUID) -> AbstractContextManager[Session]:
        """Full read-only visibility including all completed writes."""
        ...

    def reader(self, generation: UUID) -> AbstractContextManager[ReaderResource]:
        """Open a generation-pinned retrieval session with the published reader account."""
        ...


@dataclass(frozen=True, slots=True, kw_only=True)
class BuildSpec:
    target_id: str
    namespace: str
    schema_version: str
    seed: int
    lineage: str
    reference_date: date
    observed_at: datetime
    valid_until: datetime


@dataclass(frozen=True, slots=True)
class Verification:
    publication_id: UUID
    generation: UUID
    input_sha256: str
    nodes: int
    relationships: int
    verified_at: datetime
    version: int = 1


@dataclass(frozen=True, slots=True)
class Candidate:
    publication: Publication
    summary: IngestionSummary
    evidence: Verification


@dataclass(frozen=True, slots=True)
class Attempt:
    """One reserved attempt. Creation counts are local to the attempt."""

    stage: str
    confirmed: IngestionSummary
    evidence: Verification | None
    commit_outcome: str | None
    batch_number: int | None
    record_type: str | None


class BuildError(RuntimeError):
    """Controlled attempt diagnostics. No driver exception or input record is retained."""

    def __init__(self, stage: str, publication_id: UUID | None, confirmed: IngestionSummary,
                 *, retryable: bool = False, ingestion: DatasetIngestionError | None = None):
        super().__init__(f"Governed build failed ({stage}).")
        self.stage = stage
        self.publication_id = publication_id
        self.confirmed = confirmed
        self.retryable = retryable
        self.ingestion = ingestion


@dataclass(frozen=True, slots=True)
class Selection:
    revision: int
    publication: Publication | None


class ActivationOutcome(Enum):
    CONFIRMED = "confirmed"
    UNCHANGED = "unchanged"
    CONFLICT = "conflict"


@dataclass(frozen=True, slots=True)
class _Binding:
    target: Target
    generation: UUID

    def check(self, *, sealed: bool) -> None:
        current = _generation(self.target)
        try:
            if (current == self.generation and self.target.drained(current) is True
                    and self.target.sealed(current) is sealed):
                return
        except Exception:
            pass
        raise PublicationError()

    def verify(self, snapshot: _Snapshot) -> None:
        verified = False
        with self.target.verifier(self.generation) as reader:
            reader.execute_read(verify_identity_constraints)
            reader.execute_read(_reconcile, snapshot)
            verified = True
        self.check(sealed=True)
        if not verified:
            raise PublicationError()


def _generation(target: Target) -> UUID:
    try:
        generation = target.generation()
        if type(generation) is UUID and generation.int:
            return generation
    except Exception:
        pass
    raise PublicationError()


@dataclass(frozen=True, slots=True)
class _Build:
    publication: Publication
    retryable: bool = False
    evidence: Verification | None = None
    writes_started: bool = False


def _safe_failure(exc: DatasetIngestionError) -> DatasetIngestionError:
    return DatasetIngestionError(
        stage=exc.stage, failure_category=exc.failure_category, confirmed=exc.confirmed,
        record_type=exc.record_type, batch_number=exc.batch_number, commit_outcome=exc.commit_outcome,
    )


class _PublicationStorageError(PublicationError):
    """Keep the public diagnostic while distinguishing unavailable storage internally."""


@contextmanager
def _validation(event):
    """Use only for validation and read-only lookups, never an uncertain mutation."""
    try:
        yield
    except _PublicationStorageError:
        event.finish(Outcome.FAILED, Reason.DATABASE)
        raise
    except PublicationError:
        event.finish(Outcome.DENIED, Reason.PUBLICATION)
        raise


class _BuildWorkflow:
    """Shared preflight, ingestion, seal and exact reconciliation for both stores."""

    @staticmethod
    def _validate_change(publication_id, revision):
        if (type(publication_id) is not UUID or not publication_id.int
                or type(revision) is not int or revision < 0):
            raise PublicationError()

    def build_candidate(self, dataset: SyntheticDataset, spec: BuildSpec, *,
                        expected_counts: dict[str, int], batch_size: int = 500) -> Candidate:
        return self._run(dataset, spec, expected_counts, batch_size)

    def replay_candidate(self, publication_id: UUID, dataset: SyntheticDataset, spec: BuildSpec, *,
                         expected_counts: dict[str, int], batch_size: int = 500) -> Candidate:
        if type(publication_id) is not UUID or not publication_id.int:
            raise PublicationError()
        return self._run(dataset, spec, expected_counts, batch_size, replay_id=publication_id)

    def rebuild_retired(self, publication_id: UUID, target_id: str, dataset: SyntheticDataset, *,
                        expected_counts: dict[str, int], batch_size: int = 500) -> Candidate:
        """Rebuild approved content on a new target with its original source deadline."""
        if type(publication_id) is not UUID or not publication_id.int:
            raise PublicationError()
        with self._audit.record(Kind.REBUILD, previous_id=publication_id) as event:
            with _validation(event):
                old = self.publication(publication_id)
                if old.state is not State.RETIRED:
                    raise PublicationError()
            spec = BuildSpec(target_id=target_id, namespace=old.namespace, schema_version=old.schema_version,
                             seed=self._source[2], lineage=self._source[3], reference_date=old.reference_date,
                             observed_at=old.observed_at, valid_until=old.valid_until)
            return self._attempt(event, dataset, spec, expected_counts, batch_size, None, old.input_sha256)

    def _run(self, dataset: SyntheticDataset, spec: BuildSpec, counts: dict[str, int],
             batch_size: int, *, replay_id: UUID | None = None) -> Candidate:
        kind = Kind.REPLAY if replay_id else Kind.BUILD
        with self._audit.record(kind, publication_id=replay_id) as event:
            return self._attempt(event, dataset, spec, counts, batch_size, replay_id, None)

    def _attempt(self, event, dataset, spec, counts, batch_size, replay_id, original_digest):
        # Reserve both outcomes before opening a writer. Early failures skip verification.
        with self._audit.record(Kind.VERIFY) as verification:
            verification.finish(Outcome.CANCELLED)
            candidate = self._build(dataset, spec, counts, batch_size, replay_id, original_digest,
                                    event, verification)
            event.finish(Outcome.SUCCESS)
            return candidate

    def _build(self, dataset, spec, counts, batch_size, replay_id, original_digest, event, verification):
        stage = "preflight"
        summary = IngestionSummary()
        reserved = False
        failure = None
        writer_error = None
        retryable = False
        result = None
        try:
            if (type(spec) is not BuildSpec or type(spec.seed) is not int
                    or type(spec.lineage) is not str
                    or (spec.namespace, spec.schema_version, spec.seed, spec.lineage) != self._source
                    or type(counts) is not dict or counts.keys() != EntityCounts.model_fields.keys()
                    or any(type(n) is not int or n <= 0 for n in counts.values())):
                raise PublicationError()
            nodes, edges = _prepare_dataset(dataset, spec.reference_date, counts.copy(), batch_size)
            snapshot = _snapshot(nodes, edges)
            pub = Publication(
                publication_id=replay_id or uuid4(), target_id=spec.target_id, namespace=spec.namespace,
                schema_version=spec.schema_version, input_sha256=snapshot.digest(), state=State.BUILDING,
                reference_date=spec.reference_date, observed_at=spec.observed_at, valid_until=spec.valid_until,
            )
            if original_digest is not None and pub.input_sha256 != original_digest:
                raise PublicationError()
            self._fresh(pub)
            stage = "reservation"
            binding = self._bindings[pub.target_id]
            writes_started = self._reserve(pub, replay_id is not None, event, verification)
            reserved = True
            key = pub.publication_id
            event.finish(Outcome.UNKNOWN, publication_id=key)
            verification.finish(Outcome.CANCELLED, publication_id=key)
            stage = "target"
            binding.check(sealed=False)
            with binding.target.writer(binding.generation) as writer:
                try:
                    stage = "schema"
                    writer.execute_read(verify_identity_constraints)
                    stage = "contents"
                    if not writes_started:
                        writer.execute_read(_reconcile, _Snapshot((), ()))
                    else:
                        writer.execute_read(_reconcile, snapshot, partial=True)
                    stage = "target"
                    if _generation(binding.target) != binding.generation:
                        raise PublicationError()
                    self._fresh(pub)
                    stage = "ingestion"
                    writes_started = True
                    summary = _execute_prepared(writer, nodes, edges, batch_size)
                except BaseException as exc:
                    # Only propagation of this exact error preserves the original stage.
                    writer_error = exc
                    if stage == "ingestion" and isinstance(exc, DatasetIngestionError):
                        failure = _safe_failure(exc)
                        summary = failure.confirmed
                    raise
                stage = "cleanup"
            if writer_error is not None:  # The writer suppressed the failure.
                stage = "cleanup"
                raise PublicationError()
            stage = "seal"
            binding.check(sealed=False)
            binding.target.seal(binding.generation)
            binding.check(sealed=True)
            stage = "verification"
            verification.finish(Outcome.UNKNOWN)
            pub = replace(pub, state=State.VERIFYING)
            self._verifying(pub, event)
            binding.verify(snapshot)
            now = self._fresh(pub)
            evidence = Verification(key, binding.generation, pub.input_sha256,
                                    len(snapshot.nodes), len(snapshot.edges), now)
            pub = replace(pub, state=State.VERIFIED, verified_at=now)
            result = Candidate(pub, summary, evidence)
            verification.finish(Outcome.SUCCESS)
            return result
        except Exception as exc:
            if writer_error is not None and exc is not writer_error:
                stage = "cleanup"
            # Classify once, before transactional finalization obscures the cause.
            reason = Reason.SCHEMA if stage == "schema" else Reason.PUBLICATION
            if failure is not None or isinstance(exc, _PublicationStorageError):
                reason = Reason.DATABASE
            event.finish(Outcome.FAILED, reason)
            if verification.event.outcome is Outcome.UNKNOWN:
                verification.finish(Outcome.FAILED)
            batch_failure = stage == "ingestion" and failure is not None and failure.failure_category == "database"
            if reserved and (stage == "schema" or batch_failure):
                try:
                    binding.check(sealed=False)
                    self._fresh(pub)
                    retryable = True
                except Exception:
                    pass
        finally:
            if reserved:
                if result is not None:
                    stage = "verified"
                build = (_Build(pub, evidence=result.evidence) if result is not None else
                         _Build(replace(pub, state=State.FAILED, verified_at=None),
                                retryable=retryable, writes_started=writes_started))
                attempt = Attempt(stage, summary, build.evidence, failure.commit_outcome if failure else None,
                                  failure.batch_number if failure else None,
                                  failure.record_type if failure else None)
                self._finish_build(build, attempt, event, verification)
        raise BuildError(stage, key if reserved else None, summary, retryable=retryable, ingestion=failure)

    def _fresh(self, pub: Publication) -> datetime:
        try:
            now = _utc(self._clock())
            if pub.observed_at <= now < pub.valid_until:
                return now
        except Exception:
            pass
        raise PublicationError()


class OfflineController(_BuildWorkflow):
    """One trusted identity population, one selection stream, one build at a time."""

    def __init__(self, targets: Mapping[str, Target], *, namespace: str, schema_version: str,
                 seed: int, lineage: str, clock: Callable[[], datetime], audit: AuditRecorder):
        if type(audit) is not AuditRecorder:
            raise PublicationError()
        self._audit = audit
        for key in (namespace, schema_version, lineage):
            _token(key)
        if type(seed) is not int:
            raise PublicationError()
        self._source = (namespace, schema_version, seed, lineage)
        self._clock = clock
        self._lock = Lock()
        self._bindings: dict[str, _Binding] = {}
        generations = set()
        for name, target in targets.items():
            _token(name)
            generation = _generation(target)
            if generation in generations:
                raise PublicationError()
            generations.add(generation)
            self._bindings[name] = _Binding(target, generation)
        self._state: tuple[dict[UUID, _Build], Selection] = ({}, Selection(0, None))
        self._attempts: dict[UUID, list[Attempt]] = {}
        self._busy = False

    @property
    def _builds(self) -> dict[UUID, _Build]:
        return self._state[0]

    @property
    def _selection(self) -> Selection:
        return self._state[1]

    def selection(self) -> Selection:
        """Authoritative reconciliation, including expired selections and withdrawals."""
        with self._lock:
            return self._selection

    def current(self) -> Publication | None:
        selection = self.selection()
        if selection.publication is not None:
            self._bindings[selection.publication.target_id].check(sealed=True)
            if self.selection() != selection:
                raise PublicationError()
        return selection.publication

    def reader_generation(self, publication: Publication) -> UUID:
        """Resolve only the current selection. current() also checks the physical seal."""
        with self._lock:
            if type(publication) is not Publication or self._selection.publication != publication:
                raise PublicationError()
            return self._bindings[publication.target_id].generation

    def open_reader(self, publication: Publication, generation: UUID) -> AbstractContextManager[ReaderResource]:
        if self.reader_generation(publication) != generation or self.current() != publication:
            raise PublicationError()
        self._fresh(publication)
        return self._bindings[publication.target_id].target.reader(generation)

    def publication(self, publication_id: UUID) -> Publication:
        with self._lock:
            if type(publication_id) is not UUID or publication_id not in self._builds:
                raise PublicationError()
            return self._builds[publication_id].publication

    def attempts(self, publication_id: UUID) -> tuple[Attempt, ...]:
        """Return completed attempts only, in reservation order."""
        with self._lock:
            if type(publication_id) is not UUID or publication_id not in self._builds:
                raise PublicationError()
            return tuple(self._attempts.get(publication_id, ()))

    def reconcile_activation(self, publication_id: UUID, *, expected_revision: int) -> ActivationOutcome:
        """Resolve a lost acknowledgement. Never select or retry anything here."""
        self._validate_change(publication_id, expected_revision)
        with self._audit.record(Kind.RECONCILE, publication_id=publication_id,
                                expected_revision=expected_revision) as event:
            with self._lock:
                selection = self._selection
                build = self._builds.get(publication_id)
            if (selection.revision == expected_revision + 1 and selection.publication is not None
                    and selection.publication.publication_id == publication_id):
                result = ActivationOutcome.CONFIRMED
            elif (selection.revision == expected_revision and build is not None
                  and build.publication.state is State.VERIFIED):
                result = ActivationOutcome.UNCHANGED
            else:
                result = ActivationOutcome.CONFLICT
            event.finish(Outcome.SUCCESS, Reason(result.value), revision=selection.revision)
            return result

    def _reserve(self, publication: Publication, replay: bool, event, verification) -> bool:
        key = publication.publication_id
        writes_started = False
        with self._lock:
            if self._busy:
                raise PublicationError()
            if replay:
                old = self._builds[key]
                if not old.retryable or old.publication != replace(publication, state=State.FAILED):
                    raise PublicationError()
                writes_started = old.writes_started
            elif key in self._builds or any(
                b.publication.target_id == publication.target_id for b in self._builds.values()
            ):
                raise PublicationError()
            self._builds[key] = _Build(publication)
            self._busy = True
            return writes_started

    def _verifying(self, pub, event):
        with self._lock:
            self._builds[pub.publication_id] = _Build(pub)

    def _finish_build(self, build, attempt, event, verification):
        key = build.publication.publication_id
        with self._lock:
            self._builds[key] = build
            self._attempts.setdefault(key, []).append(attempt)
            self._busy = False

    def _require_sealed(self, pub: Publication) -> None:
        """Invalidate the evidence permanently if continuity cannot be established."""
        try:
            self._bindings[pub.target_id].check(sealed=True)
            return
        except Exception:
            pass
        with self._lock:
            build = self._builds[pub.publication_id]
            if build.publication.state is State.VERIFIED:
                failed = replace(pub, state=State.FAILED, verified_at=None)
                self._builds[pub.publication_id] = _Build(failed)
        raise PublicationError()

    def activate(self, publication_id: UUID, *, expected_revision: int) -> Publication:
        """Compare and swap. No external callbacks run inside the control lock except the clock."""
        self._validate_change(publication_id, expected_revision)
        with self._audit.record(Kind.ACTIVATE, publication_id=publication_id,
                                expected_revision=expected_revision) as event:
            event.finish(Outcome.UNKNOWN, Reason.PUBLICATION)
            try:
                active = self._activate(publication_id, expected_revision)
            except PublicationError:
                event.finish(Outcome.DENIED, Reason.PUBLICATION)
                raise
            event.finish(Outcome.SUCCESS, revision=expected_revision + 1)
            return active

    def _activate(self, publication_id: UUID, expected_revision: int) -> Publication:
        with self._lock:
            self._check_revision(expected_revision)
            build = self._builds.get(publication_id) if type(publication_id) is UUID else None
        if build is None or build.publication.state is not State.VERIFIED or build.evidence is None:
            raise PublicationError()
        pub = build.publication
        binding = self._bindings[pub.target_id]
        if build.evidence.generation != binding.generation:
            raise PublicationError()
        self._require_sealed(pub)
        with self._lock:
            if self._builds[publication_id] is not build:
                raise PublicationError()
            self._check_revision(expected_revision)
            active = replace(pub, state=State.PUBLISHED, published_at=self._fresh(pub))
            self._select(active)
            return active

    def withdraw(self, *, expected_revision: int) -> None:
        if type(expected_revision) is not int or expected_revision < 0:
            raise PublicationError()
        with self._audit.record(Kind.WITHDRAW, expected_revision=expected_revision) as event:
            event.finish(Outcome.UNKNOWN, Reason.PUBLICATION)
            try:
                with self._lock:
                    self._check_revision(expected_revision)
                    prior = self._selection.publication
                    if prior is None:
                        raise PublicationError()
                    self._select(None)
            except PublicationError:
                event.finish(Outcome.DENIED, Reason.PUBLICATION)
                raise
            event.finish(Outcome.SUCCESS, publication_id=prior.publication_id, revision=expected_revision + 1)

    def _check_revision(self, revision: int) -> None:
        if type(revision) is not int or self._selection.revision != revision:
            raise PublicationError()

    def _select(self, active: Publication | None) -> None:
        previous = self._selection.publication
        updated = self._builds.copy()
        if previous is not None:
            old = updated[previous.publication_id]
            updated[previous.publication_id] = replace(old, publication=replace(previous, state=State.RETIRED))
        if active is not None:
            updated[active.publication_id] = replace(updated[active.publication_id], publication=active)
        # A lost acknowledgement must leave either the entire prior or entire new selection.
        self._state = updated, Selection(self._selection.revision + 1, active)
