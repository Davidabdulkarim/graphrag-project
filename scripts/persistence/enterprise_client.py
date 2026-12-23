"""Trusted composition for the disposable WP7.7 client. No CLI or live provider."""

from contextlib import ExitStack, contextmanager
from datetime import timedelta
import os

from graph_target import CommunityTarget
from check_login import clock, navigate
from playwright.sync_api import sync_playwright

from graphrag.audit import AuditRecorder, ConfigurationReference
from graphrag.authorization import AccessPurpose, AuthorizationFacts, Operation, PublishedGraph
from graphrag.authorization.contracts import EmploymentStatus, InformationClass
from graphrag.conversation import EnterpriseConversation
from graphrag.database import _database_logging
from graphrag.governance import OfflineScript
from graphrag.identity import AuthenticatedPrincipal, BusinessRole, PrincipalId
from graphrag.llm.contracts import ToolCall
from graphrag.local_login import ISSUER, login
from graphrag.persistence.activity import PostgresAuditJournal
from graphrag.persistence.database import Role, local_pool
from graphrag.persistence.publications import PostgresSource
from graphrag.publication import PublicationError
from graphrag.synthetic_authority import Account, Mandate, SyntheticAuthority

EMPLOYEE = "EMP-000001"
PURPOSE = AccessPurpose.COLLABORATION
NAMESPACE = "wp74"


def fixture_authority():
    """Independent synthetic owner export. No graph lookup or token role mapping."""
    start = clock()
    end = start + timedelta(minutes=5)
    owner = PrincipalId(ISSUER, "00000000-0000-4000-8000-000000000001")
    assignment = AuthenticatedPrincipal(owner, frozenset({BusinessRole.EMPLOYEE}), start, end, EMPLOYEE)
    facts = AuthorizationFacts(owner, PURPOSE, start, end, start.date(), EmploymentStatus.ACTIVE,
                               NAMESPACE, directory=frozenset({EMPLOYEE}),
                               skills=frozenset({"SKL-000005", "SKL-000006"}))
    return SyntheticAuthority(lambda: (Account(assignment, True),),
                              lambda: (Mandate(assignment, facts),), NAMESPACE, clock)


def sign_in(stack, authority, audit):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path="/usr/bin/chromium",
                                             env={"HOME": "/tmp", "PATH": os.environ["PATH"]})
        try:
            session = login(lambda url: navigate(browser, "alice", url), os.environ["CLIENT_PASSWORD"],
                            authority, audit)
            stack.callback(session.close)
            return session
        finally:
            browser.close()


class SealedReader:
    """Expose the read subset of the local test target only after sealing."""

    def __init__(self, target):
        if not target.sealed(target.generation()):
            raise PublicationError()
        self.generation = target.generation
        self.sealed = target.sealed
        self.drained = target.drained
        self.reader = target.reader


@contextmanager
def conversation(authority, reader, writer):
    with ExitStack() as stack:
        stack.enter_context(_database_logging())
        audit = AuditRecorder(PostgresAuditJournal(writer), ConfigurationReference(7, 7))
        session = sign_in(stack, authority, audit)
        targets = {}
        for name in ("a", "b"):
            target = CommunityTarget(name, os.environ[f"GRAPH_{name.upper()}_PASSWORD"], None)
            stack.callback(target.close)
            targets["graph-" + name] = SealedReader(target)
        source = PostgresSource(targets, engine=reader, namespace=NAMESPACE, schema_version="1.0",
                                seed=92, lineage="demo", clock=clock)
        graph = PublishedGraph(source, NAMESPACE, "1.0", audit)
        chat = EnterpriseConversation(identity=session, authority=authority, purpose=PURPOSE, graph=graph,
                                      clock=clock, classify=lambda _: InformationClass.RESTRICTED)
        try:
            yield chat
        finally:
            chat.close()


def ask_skills(chat, *, destination=None):
    def refuse_clarification(_):
        raise RuntimeError("Unexpected clarification.")

    step = ToolCall("read", Operation.SKILLS.value, {"reference_kind": "id", "reference": EMPLOYEE})
    return chat.ask(f"Skills of {EMPLOYEE}?", refuse_clarification, script=OfflineScript((step,), destination))


@contextmanager
def databases():
    with local_pool(Role.READER, os.environ["READER_PASSWORD"]) as reader, local_pool(
            Role.AUDIT_WRITER, os.environ["AUDIT_WRITER_PASSWORD"]) as writer:
        yield reader, writer
