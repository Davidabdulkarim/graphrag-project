"""Disposable Community target only. The host runner owns exclusive volume transitions."""

from contextlib import contextmanager
from functools import wraps
import re
from threading import Lock
from uuid import NAMESPACE_URL, uuid5

from neo4j import GraphDatabase, READ_ACCESS
from neo4j.exceptions import Neo4jError

from graphrag.constraints import initialize_constraints
from graphrag.publication import PublicationError, ReaderResource


def store_id(tx):
    record = tx.run("CALL db.info() YIELD id, name RETURN id, name").single(strict=True)
    value = record["id"]
    if record["name"] != "neo4j" or type(value) is not str or not re.fullmatch("[0-9A-Fa-f]{64}", value):
        raise PublicationError()
    return value.upper()


def _pin(session, expected):
    if store_id(session) != expected:
        raise PublicationError()


class _Reader:
    """Check inside every managed callback, including retries. Preserve driver timeouts."""

    def __init__(self, session, expected):
        self._session = session
        self._expected = expected

    def execute_read(self, operation, *args, **kwargs):
        @wraps(operation)
        def checked(tx, *parameters, **options):
            _pin(tx, self._expected)
            return operation(tx, *parameters, **options)

        return self._session.execute_read(checked, *args, **kwargs)


class _Writer(_Reader):
    def execute_write(self, operation, *args, **kwargs):
        @wraps(operation)
        def checked(tx, *parameters, **options):
            _pin(tx, self._expected)
            return operation(tx, *parameters, **options)

        return self._session.execute_write(checked, *args, **kwargs)


class CommunityTarget:
    """Local test boundary. No Docker API, user-supplied URI or production configuration."""

    def __init__(self, name, password, restart):
        if name not in ("a", "b") or not password:
            raise PublicationError()
        self._name = name
        self._password = password
        self._restart = restart
        self._gate = Lock()
        self._driver = self._connect()
        try:
            with self._driver.session(database="neo4j") as session:
                self._store = store_id(session)
            self._sealed = self._mode() == "read-only"
        except BaseException:
            self.close()
            raise
        self._generation = uuid5(NAMESPACE_URL, "neo4j:db.info:" + self._store)

    def _connect(self):
        return GraphDatabase.driver(
            f"bolt://graph-{self._name}:7687", auth=("neo4j", self._password),
            connection_timeout=3, connection_acquisition_timeout=5,
            max_transaction_retry_time=0, max_connection_pool_size=5,
        )

    def close(self):
        self._driver.close()

    def _mode(self):
        with self._driver.session(database="system") as session:
            mode = session.run("SHOW DATABASE neo4j YIELD access RETURN access").single(strict=True)["access"]
        if mode not in ("read-write", "read-only"):
            raise PublicationError()
        return mode

    def generation(self):
        with self._driver.session(database="neo4j") as session:
            _pin(session, self._store)
        return self._generation

    def _require(self, generation):
        if self.generation() != generation:
            raise PublicationError()

    def drained(self, generation):
        self._require(generation)
        if self._gate.locked():
            return False
        if self._sealed:
            # Writer server was stopped. Reads on the new server can overlap.
            return self._mode() == "read-only"
        with self._driver.session(database="system") as session:
            return session.run(
                "SHOW TRANSACTIONS YIELD database WHERE database = 'neo4j' RETURN count(*) AS n"
            ).single(strict=True)["n"] == 0

    def sealed(self, generation):
        self._require(generation)
        if (self._mode() == "read-only") != self._sealed:
            raise PublicationError()
        return self._sealed

    @contextmanager
    def _exclusive(self, generation):
        if not self.drained(generation) or self.sealed(generation) or not self._gate.acquire(False):
            raise PublicationError()
        try:
            yield
        finally:
            self._gate.release()

    def schema(self):
        with self._exclusive(self._generation), self._driver.session(database="neo4j") as session:
            _pin(session, self._store)
            initialize_constraints(session)

    @contextmanager
    def writer(self, generation):
        with self._exclusive(generation), self._driver.session(database="neo4j") as session:
            yield _Writer(session, self._store)

    def seal(self, generation):
        with self._exclusive(generation):
            self.close()
            self._restart(self._name)
            self._driver = self._connect()
            self._require(generation)
            if self._mode() != "read-only":
                raise PublicationError()
            # Require a server-side write denial, independent of read routing.
            with self._driver.session(database="neo4j") as session:
                try:
                    with session.begin_transaction() as tx:
                        tx.run("CREATE (:WriteProbe)").consume()
                        tx.rollback()
                except Neo4jError as exc:
                    if exc.code != "Neo.ClientError.General.WriteOnReadOnlyAccessDatabase":
                        print(f"Unexpected write refusal: {exc.code}", flush=True)
                        raise
                else:
                    raise PublicationError()
            self._sealed = True

    @contextmanager
    def verifier(self, generation):
        if not self.sealed(generation):
            raise PublicationError()
        with self._driver.session(database="neo4j", default_access_mode=READ_ACCESS) as session:
            _pin(session, self._store)
            yield _Reader(session, self._store)
        if not self.sealed(generation):
            raise PublicationError()

    @contextmanager
    def reader(self, generation):
        with self.verifier(generation) as session:
            yield ReaderResource(generation, session)
