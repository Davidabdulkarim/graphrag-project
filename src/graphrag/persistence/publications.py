"""PostgreSQL selector for trusted synthetic target adapters (ADR 0013)."""

from collections.abc import Callable, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, replace
from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from graphrag.audit import AuditEventType as Kind, AuditOutcome as Outcome, AuditReason as Reason
from graphrag.governed_ingestion import (
    ActivationOutcome, Attempt, Selection, Target, Verification, _Binding, _BuildWorkflow, _generation,
    _PublicationStorageError, _validation,
)
from graphrag.ingestion import IngestionSummary
from graphrag.publication import Publication, PublicationError, PublicationState as State, _token, _utc

from .lifecycle import LifecycleJournal


@contextmanager
def _storage_errors():
    try:
        yield
    except SQLAlchemyError:
        raise _PublicationStorageError() from None


def _publication(row) -> Publication:
    fields = {name: row[name] for name in Publication.__dataclass_fields__}
    fields["state"] = State(fields["state"])
    return Publication(**fields)


def _require_one(result):
    if result.rowcount != 1:
        raise PublicationError()


class PostgresSource:
    """Reader capability. No SQL snapshot or connection remains open during graph work."""

    def __init__(self, targets: Mapping[str, Target], *, namespace: str, schema_version: str,
                 seed: int, lineage: str, clock: Callable[[], datetime], engine: Engine):
        for value in (namespace, schema_version, lineage):
            _token(value)
        if type(seed) is not int:
            raise PublicationError()
        self._source = (namespace, schema_version, seed, lineage)
        self._clock = clock
        self._engine = engine
        self._bindings = {}
        generations = set()
        for name, target in targets.items():
            _token(name)
            generation = _generation(target)
            if generation in generations:
                raise PublicationError()
            generations.add(generation)
            self._bindings[name] = _Binding(target, generation)

    @contextmanager
    def _transaction(self):
        with _storage_errors(), self._engine.begin() as conn:
            yield conn

    def _binding(self, row) -> _Binding:
        binding = self._bindings.get(row["target_id"])
        if not binding or binding.generation != row["generation"]:
            raise PublicationError()
        return binding

    def _read(self):
        with self._transaction() as conn:
            row = conn.execute(text("SELECT * FROM publication.active WHERE namespace=:ns"),
                               {"ns": self._source[0]}).mappings().one_or_none()
        if row is None:
            return None
        if (row["namespace"], row["schema_version"], row["seed"], row["lineage"]) != self._source:
            raise PublicationError()
        return _publication(row), self._binding(row), row["revision"]

    def current(self):
        record = self._read()
        if record is None:
            return None
        pub, binding, revision = record
        binding.check(sealed=True)
        again = self._read()
        if again is None or again[0] != pub or again[2] != revision:
            raise PublicationError()
        return pub

    def reader_generation(self, publication):
        record = self._read()
        if type(publication) is not Publication or record is None or record[0] != publication:
            raise PublicationError()
        return record[1].generation

    def open_reader(self, publication, generation):
        if self.reader_generation(publication) != generation or self.current() != publication:
            raise PublicationError()
        if not publication.published_at <= _utc(self._clock()) < publication.valid_until:
            raise PublicationError()
        return self._bindings[publication.target_id].target.reader(generation)


class PostgresController(_BuildWorkflow, PostgresSource):
    """Single builder per namespace. Incomplete builds block takeover after a crash."""

    def __init__(self, targets, *, audit: LifecycleJournal, **settings):
        if type(audit) is not LifecycleJournal:
            raise PublicationError()
        super().__init__(targets, engine=audit.engine, **settings)
        self._audit = audit

    @contextmanager
    def _change_transaction(self, event):
        # Checkout and BEGIN cannot have changed publication state. Keep the
        # transaction open past validation so writes and COMMIT stay uncertain.
        with ExitStack() as transaction:
            with _validation(event):
                conn = transaction.enter_context(self._transaction())
            yield conn

    def _stream(self, conn, *, lock=False):
        query = "SELECT * FROM publication.stream WHERE namespace=:ns"
        row = conn.execute(text(query + (" FOR UPDATE" if lock else " FOR SHARE")),
                           {"ns": self._source[0]}).mappings().one_or_none()
        if row and (row["namespace"], row["schema_version"], row["seed"], row["lineage"]) != self._source:
            raise PublicationError()
        return row

    def _build_row(self, conn, key, *, lock=False):
        if type(key) is not UUID:
            raise PublicationError()
        query = "SELECT * FROM publication.build WHERE namespace=:ns AND publication_id=:id"
        row = conn.execute(text(query + (" FOR UPDATE" if lock else "")),
                           {"ns": self._source[0], "id": key}).mappings().one_or_none()
        if row is None:
            raise PublicationError()
        return row

    def publication(self, publication_id):
        with self._transaction() as conn:
            self._stream(conn)
            return _publication(self._build_row(conn, publication_id))

    def selection(self):
        with self._transaction() as conn:
            stream = self._stream(conn)
            if stream is None:
                return Selection(0, None)
            active = conn.execute(text("SELECT * FROM publication.active WHERE namespace=:ns"),
                                  {"ns": self._source[0]}).mappings().one_or_none()
            return Selection(stream["revision"], _publication(active) if active else None)

    def attempts(self, publication_id):
        with self._transaction() as conn:
            self._stream(conn)
            self._build_row(conn, publication_id)
            attempts = conn.execute(text("""
                SELECT a.*, v.generation, v.input_sha256, v.nodes, v.relationships, v.verified_at, v.version
                FROM ingestion.attempt a LEFT JOIN ingestion.verification v USING (event_id)
                WHERE a.publication_id=:id AND a.stage <> 'reserved' ORDER BY a.sequence
            """), {"id": publication_id}).mappings()
            return tuple(Attempt(
                a["stage"], IngestionSummary(**{k: a[k] for k in IngestionSummary.__dataclass_fields__}),
                Verification(publication_id, a["generation"], a["input_sha256"], a["nodes"],
                             a["relationships"], a["verified_at"], a["version"])
                if a["verified_at"] is not None else None,
                a["commit_outcome"], a["batch_number"], a["record_type"],
            ) for a in attempts)

    def _reserve(self, publication, replay, event, verification):
        data = asdict(publication)
        data.update(seed=self._source[2], lineage=self._source[3], owner=event.event.event_id,
                    verify=verification.event.event_id, generation=self._bindings[publication.target_id].generation)
        writes = False
        with self._transaction() as conn:
            conn.execute(text("""
                INSERT INTO publication.stream(namespace,schema_version,seed,lineage)
                VALUES (:namespace,:schema_version,:seed,:lineage) ON CONFLICT DO NOTHING
            """), data)
            self._stream(conn, lock=True)
            if replay:
                row = self._build_row(conn, publication.publication_id, lock=True)
                self._binding(row)
                if not row["retryable"] or _publication(row) != replace(publication, state=State.FAILED):
                    raise PublicationError()
                writes = row["writes_started"]
                conn.execute(text("""
                    UPDATE publication.build SET state='building', retryable=false, owner_event=:owner
                    WHERE publication_id=:publication_id
                """), data)
            else:
                conn.execute(text("""
                    INSERT INTO publication.build(publication_id, namespace, target_id, schema_version,
                        generation, input_sha256, reference_date, observed_at, valid_until, state, owner_event)
                    VALUES (:publication_id,:namespace,:target_id,:schema_version,:generation,
                            :input_sha256,:reference_date,:observed_at,:valid_until,'building',:owner)
                """), data)
            conn.execute(text("""
                INSERT INTO ingestion.attempt(publication_id,event_id,verify_event)
                VALUES (:publication_id,:owner,:verify)
            """), data)
            # From here even a lost reservation acknowledgement can leave an
            # owned attempt. Neither admission may close outside finalization.
            event.require_transaction()
            verification.require_transaction()
        return writes

    def _verifying(self, pub, event):
        with self._transaction() as conn:
            _require_one(conn.execute(text("""
                UPDATE publication.build SET state='verifying'
                WHERE publication_id=:id AND owner_event=:owner AND state='building'
            """), {"id": pub.publication_id, "owner": event.event.event_id}))

    def _finish_build(self, build, attempt, event, verification):
        evidence = build.evidence
        data = dict(id=build.publication.publication_id, owner=event.event.event_id,
                    state=build.publication.state.value, retry=build.retryable, writes=build.writes_started,
                    verified=build.publication.verified_at, nodes=evidence.nodes if evidence else None,
                    edges=evidence.relationships if evidence else None, stage=attempt.stage,
                    outcome=attempt.commit_outcome, batch=attempt.batch_number, record=attempt.record_type,
                    **asdict(attempt.confirmed))
        with self._transaction() as conn:
            _require_one(conn.execute(text("""
                UPDATE publication.build SET state=:state,retryable=:retry,writes_started=:writes,
                    verified_at=:verified,nodes=:nodes,relationships=:edges
                WHERE publication_id=:id AND owner_event=:owner AND state IN ('building','verifying')
            """), data))
            _require_one(conn.execute(text("""
                UPDATE ingestion.attempt SET stage=:stage,nodes_processed=:nodes_processed,
                    nodes_created=:nodes_created,relationships_processed=:relationships_processed,
                    relationships_created=:relationships_created,commit_outcome=:outcome,
                    batch_number=:batch,record_type=:record
                WHERE event_id=:owner AND stage='reserved'
            """), data))
            if evidence:
                conn.execute(text("""
                    INSERT INTO ingestion.verification
                        (event_id,generation,input_sha256,nodes,relationships,verified_at,version)
                    VALUES (:owner,:generation,:input_sha256,:nodes,:relationships,:verified_at,:version)
                """), dict(owner=event.event.event_id, **asdict(evidence)))
                verification.finish(Outcome.SUCCESS)
                event.finish(Outcome.SUCCESS)
            verification.complete_in(conn)
            event.complete_in(conn)

    def interrupted(self) -> tuple[UUID, UUID] | None:
        """Return the outstanding owner for operator investigation, never a lease."""
        with self._transaction() as conn:
            self._stream(conn)
            row = conn.execute(text("""
                SELECT publication_id, owner_event FROM publication.build
                WHERE namespace=:ns AND state IN ('building','verifying')
            """), {"ns": self._source[0]}).one_or_none()
            return (row.publication_id, row.owner_event) if row else None

    def quarantine(self, publication_id: UUID, *, owner_event: UUID) -> None:
        """Abandon a drained, irreversibly sealed generation. Never transfer its ownership."""
        if type(owner_event) is not UUID or type(publication_id) is not UUID:
            raise PublicationError()
        with self._audit.record(Kind.RECONCILE, publication_id=publication_id) as event:
            event.finish(Outcome.UNKNOWN, Reason.PUBLICATION)
            with _validation(event), self._transaction() as conn:
                self._stream(conn)
                row = self._build_row(conn, publication_id)
            if row["owner_event"] != owner_event or row["state"] not in ("building", "verifying"):
                event.finish(Outcome.DENIED, Reason.PUBLICATION)
                raise PublicationError()
            with _validation(event):
                self._binding(row).check(sealed=True)
            with self._change_transaction(event) as conn:
                with _validation(event), _storage_errors():
                    self._stream(conn, lock=True)
                _require_one(conn.execute(text("""
                    UPDATE publication.build SET state='failed', retryable=false
                    WHERE publication_id=:id AND owner_event=:owner AND state IN ('building','verifying')
                """), {"id": publication_id, "owner": owner_event}))
                _require_one(conn.execute(text("""
                    UPDATE ingestion.attempt SET stage='quarantined', commit_outcome='unknown',
                        nodes_processed=0,nodes_created=0,relationships_processed=0,relationships_created=0
                    WHERE event_id=:owner AND stage='reserved'
                """), {"owner": owner_event}))
                event.finish(Outcome.SUCCESS, Reason.PUBLICATION)
                event.complete_in(conn)

    def activate(self, publication_id: UUID, *, expected_revision: int, attempt_id: UUID) -> Publication:
        """The caller must retain a fresh attempt ID before issuing this change."""
        self._validate_change(publication_id, expected_revision)
        if type(attempt_id) is not UUID or not attempt_id.int:
            raise PublicationError()
        with self._audit.record(Kind.ACTIVATE, publication_id=publication_id,
                                expected_revision=expected_revision, attempt_id=attempt_id) as event:
            event.finish(Outcome.UNKNOWN, Reason.PUBLICATION)
            with _validation(event), self._transaction() as conn:
                stream = self._stream(conn)
                row = self._build_row(conn, publication_id)
                if stream is None or stream["revision"] != expected_revision or row["state"] != State.VERIFIED:
                    raise PublicationError()
                pub = _publication(row)
            try:
                self._binding(row).check(sealed=True)
            except PublicationError:
                # A failed continuity check permanently consumes the verification.
                with self._change_transaction(event) as conn:
                    conn.execute(text("""
                        UPDATE publication.build SET state='failed',verified_at=NULL
                        WHERE publication_id=:id AND state='verified'
                    """), {"id": publication_id})
                    event.finish(Outcome.DENIED, Reason.PUBLICATION)
                    event.complete_in(conn)
                raise
            return self._select(pub, expected_revision, event)

    def withdraw(self, *, expected_revision: int) -> None:
        if type(expected_revision) is not int or expected_revision < 0:
            raise PublicationError()
        with self._audit.record(Kind.WITHDRAW, expected_revision=expected_revision) as event:
            event.finish(Outcome.UNKNOWN, Reason.PUBLICATION)
            self._select(None, expected_revision, event)

    def _select(self, pub, revision, event):
        # No graph I/O under the stream lock. An exception on commit must leave
        # the admission unknown or the entire new revision and final event.
        with self._change_transaction(event) as conn:
            # Translate locked reads before validation exits. Never include
            # the following writes or their commit in this classification.
            with _validation(event), _storage_errors():
                stream = self._stream(conn, lock=True)
                if stream is None or stream["revision"] != revision:
                    raise PublicationError()
                if pub is not None:
                    row = self._build_row(conn, pub.publication_id, lock=True)
                    self._binding(row)
                    if _publication(row) != pub:
                        raise PublicationError()
            data = dict(ns=self._source[0], expected=revision,
                        event=event.event.event_id if event.pending else None)
            old = conn.execute(text("""
                UPDATE publication.build SET state='retired'
                WHERE namespace=:ns AND state='published' RETURNING publication_id
            """), data).scalar_one_or_none()
            if pub is None:
                if old is None:
                    event.finish(Outcome.DENIED, Reason.PUBLICATION)
                    raise PublicationError()
                active = None
                key = old
            else:
                key = pub.publication_id
                with _validation(event):
                    active = replace(pub, state=State.PUBLISHED, published_at=self._fresh(pub))
                _require_one(conn.execute(text("""
                    UPDATE publication.build SET state='published', published_at=:now
                    WHERE publication_id=:id AND state='verified'
                """), {"id": key, "now": active.published_at}))
            _require_one(conn.execute(text("""
                UPDATE publication.stream SET revision=revision+1,last_event=:event
                WHERE namespace=:ns AND revision=:expected
            """), data))
            event.finish(Outcome.SUCCESS, publication_id=key, revision=revision + 1)
            event.complete_in(conn)
        return active

    def reconcile_activation(self, publication_id: UUID, *, expected_revision: int,
                             attempt_id: UUID) -> ActivationOutcome:
        self._validate_change(publication_id, expected_revision)
        if type(attempt_id) is not UUID or not attempt_id.int:
            raise PublicationError()
        with self._audit.record(Kind.RECONCILE, publication_id=publication_id,
                                expected_revision=expected_revision) as event:
            with _validation(event), self._transaction() as conn:
                stream = self._stream(conn)
                revision = stream["revision"] if stream else 0
                state = conn.execute(text("""
                    SELECT state FROM publication.build WHERE namespace=:ns AND publication_id=:id
                """), {"ns": self._source[0], "id": publication_id}).scalar_one_or_none()
            result = ActivationOutcome.CONFLICT
            if (revision == expected_revision + 1 and state == State.PUBLISHED
                    and stream["last_event"] == attempt_id):
                result = ActivationOutcome.CONFIRMED
            elif stream is not None and revision == expected_revision and state == State.VERIFIED:
                result = ActivationOutcome.UNCHANGED
            event.finish(Outcome.SUCCESS, Reason(result.value), revision=revision)
            return result
