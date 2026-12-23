"""Isolated browser integration."""

from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import sys
from time import monotonic, sleep

import pytest
from playwright.sync_api import sync_playwright

from graphrag.audit import AuditRecorder, ConfigurationReference
from graphrag.authorization.contracts import (
    AccessDenied, AccessPurpose, AuthorizationFacts, AuthorizationRequest, EmploymentStatus, Operation,
)
from graphrag.conversation import ConversationError
from graphrag.identity import AuthenticatedPrincipal, BusinessRole, IdentityError, PrincipalId, enterprise_context
from graphrag.local_login import CALLBACK, ISSUER, login
from graphrag.persistence.activity import PostgresAuditJournal
from graphrag.persistence.database import Role, local_pool
from graphrag.synthetic_authority import Account, Mandate, SyntheticAuthority

READY = Path("/tmp/ready")
RESUME = Path("/tmp/resume")
FAILED = Path("/tmp/failed")


def wait(path):
    deadline = monotonic() + 85
    while not path.exists():
        if monotonic() >= deadline or FAILED.exists():
            raise SystemExit("Browser synchronization failed.")
        sleep(0.2)


def clock():
    return datetime.now(UTC)


def navigate(browser, user, url):
    page = browser.new_page()
    redirects = []

    def submit(route):
        response = route.fetch(max_redirects=0)
        if response.status in (302, 303):
            target = response.headers.get("location", "")
            if target.startswith(CALLBACK + "?"):
                redirects.append(target)
            route.fulfill(status=200, body="Done")
        else:
            route.fulfill(response=response)

    try:
        # Consume the issuer's redirect before Chromium tries to contact loopback.
        page.route(ISSUER + "/login-actions/authenticate**", submit)
        page.goto(url)
        assert page.url.startswith(ISSUER + "/")
        page.locator("#username").fill(user)
        page.locator("#password").fill(os.environ[user.upper() + "_PASSWORD"])
        page.locator("#kc-login").click()
        if not redirects:
            if page.locator("#input-error").count():
                raise ValueError()
            if page.locator("#kc-update-profile-form").count():
                raise PermissionError()
            raise RuntimeError()
        callback, = redirects
        return callback
    finally:
        page.context.close()


def check():
    from test_enterprise_conversation import environment, script, unexpected

    start = clock()
    end = start + timedelta(minutes=5)
    accounts = tuple(Account(AuthenticatedPrincipal(
        PrincipalId(ISSUER, f"00000000-0000-4000-8000-00000000000{i}"),
        frozenset({BusinessRole.EMPLOYEE}), start, end, f"EMP-{i:06}"), True) for i in (1, 2))
    purpose = AccessPurpose.COLLABORATION
    owner = accounts[0].assignment
    facts = AuthorizationFacts(owner.identity, purpose, start, end, start.date(),
                               EmploymentStatus.ACTIVE, "synthetic")
    mandates = (Mandate(owner, facts),)
    authority = SyntheticAuthority(lambda: accounts, lambda: mandates, "synthetic", clock)
    with ExitStack() as stack:
        writer = stack.enter_context(local_pool(Role.AUDIT_WRITER, os.environ["AUDIT_WRITER_PASSWORD"]))
        audit = AuditRecorder(PostgresAuditJournal(writer), ConfigurationReference(7, 6))
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(executable_path="/usr/bin/chromium",
                                             env={"HOME": "/tmp", "PATH": os.environ["PATH"]})
        stack.callback(browser.close)

        def sign_in(user):
            session = login(lambda url: navigate(browser, user, url), os.environ["CLIENT_PASSWORD"],
                            authority, audit)
            stack.callback(session.close)
            return session

        alice = sign_in("alice")
        bob = sign_in("bob")
        context = enterprise_context(alice)
        assert context.principal.identity == owner.identity
        assert bob.current_principal().identity == accounts[1].assignment.identity
        request = AuthorizationRequest(Operation.SKILLS, purpose, "Employee", owner.employee_id)
        assert authority.snapshot(context, request).identity == owner.identity
        mandates = ()
        with pytest.raises(AccessDenied):
            authority.snapshot(context, request)

        class BoundSession:
            current = alice

            def current_principal(self):
                return self.current.current_principal()

        binding = BoundSession()
        chat, _, _, tx, _ = environment(identity=binding, authority=authority, clock=clock, audit=audit)
        chat.reset()
        binding.current = bob
        read = script(Operation.SKILLS, owner.employee_id)
        for action in (chat.reset, chat.close, lambda: chat.ask("Skills?", unexpected, script=read)):
            with pytest.raises(ConversationError):
                action()
        binding.current = alice
        chat.reset()
        READY.touch()
        wait(RESUME)
        with pytest.raises(IdentityError):
            alice.current_principal()
        with pytest.raises(ConversationError):
            chat.reset()
        assert bob.current_principal().identity == accounts[1].assignment.identity
        assert not tx.run.called


if __name__ == "__main__":
    if sys.argv[1:] == ["wait"]:
        wait(READY)
    elif sys.argv[1:] == ["resume"]:
        RESUME.touch()
    elif sys.argv[1:] == ["abort"]:
        FAILED.touch()
    else:
        try:
            check()
        except BaseException as exc:
            FAILED.touch()
            # No browser URLs, credentials, assertion bodies or error text in runner diagnostics.
            lines = []
            while exc:
                lines.append(type(exc).__name__)
                claim = getattr(exc, "claim", None)
                if isinstance(exc, KeyError):
                    claim = exc.args[0]
                if claim in ("iss", "azp", "aud", "sub", "exp", "nonce", "sid", "at_hash", "client_id"):
                    lines.append(claim)
                tb = exc.__traceback__
                while tb:
                    lines.append(str(tb.tb_lineno))
                    tb = tb.tb_next
                exc = exc.__context__
            raise SystemExit(f"Browser check failed ({','.join(lines)}).") from None
