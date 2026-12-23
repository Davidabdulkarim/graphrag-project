"""Signed synthetic assertions and failure paths without network access."""

from base64 import urlsafe_b64encode
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from time import time
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest.mock import Mock

import pytest

jwt = pytest.importorskip("jwt")
pytest.importorskip("httpx")
from cryptography.hazmat.primitives.asymmetric import rsa

from graphrag import local_login as oidc
from graphrag.audit import (
    AuditOutcome, AuditRecorder, AuditUnavailable, ConfigurationReference, InMemoryAuditJournal,
)
from graphrag.identity import AuthenticatedPrincipal, BusinessRole, IdentityError, PrincipalId
from graphrag.synthetic_authority import Account, SyntheticAuthority


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class Flow:
    def __init__(self, key):
        self.key = key
        self.journal = InMemoryAuditJournal(8)
        self.audit = AuditRecorder(self.journal, ConfigurationReference(7, 6))
        self.authority = Mock()
        self.now = datetime.now(UTC)
        self.authority.account.return_value = AuthenticatedPrincipal(
            PrincipalId(oidc.ISSUER, "alice"), frozenset({BusinessRole.EMPLOYEE}),
            self.now - timedelta(seconds=5), self.now + timedelta(minutes=10), "EMP-000001")
        self.active = dict(active=True, iss=oidc.ISSUER, client_id=oidc.CLIENT,
                           sub="alice", sid="session", exp=int(time()) + 240)
        self.override = {}
        self.http = Mock()
        self.http.stream.side_effect = self.stream
        self.http.post.side_effect = self.post
        jwk = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
        self.http.get.return_value = self.response({"keys": [dict(jwk, kid="id", alg="RS256", use="sig")]})

    @staticmethod
    def response(data):
        result = Mock(status_code=200, headers={})
        result.iter_raw.return_value = [json.dumps(data).encode()]
        return result

    def stream(self, method, url, *, headers, **options):
        assert headers == {"Accept-Encoding": "identity"}
        request = {"GET": self.http.get, "POST": self.http.post}[method]
        return nullcontext(request(url, **options))

    def browser(self, url):
        self.params = parse_qs(urlsplit(url).query)
        self.redirect = oidc.CALLBACK + "?" + urlencode(dict(
            state=self.params["state"][0], code="code", iss=oidc.ISSUER))
        return self.redirect

    def post(self, url, *, auth, data):
        assert auth == (oidc.CLIENT, "private")
        if url == oidc.ENDPOINT + "/token/introspect":
            assert data == {"token": "access"}
            return self.response(self.active)
        assert url == oidc.ENDPOINT + "/token" and data["code"] == "code"
        assert data["redirect_uri"] == oidc.CALLBACK
        assert self.params["code_challenge_method"] == ["S256"]
        challenge = urlsafe_b64encode(sha256(data["code_verifier"].encode()).digest()).decode().rstrip("=")
        assert self.params["code_challenge"] == [challenge]
        claims = dict(iss=oidc.ISSUER, sub="alice", aud=oidc.CLIENT, azp=oidc.CLIENT,
                      iat=int(time()), exp=int(time()) + 300, nonce=self.params["nonce"][0],
                      sid="session", roles=["hr_specialist"], employee_id="forged",
                      at_hash=oidc._b64(sha256(b"access").digest()[:16]))
        claims.update(self.override)
        signed = jwt.encode(claims, self.key, algorithm="RS256", headers={"kid": "id"})
        return self.response(dict(id_token=signed, access_token="access"))

    def login(self, browser=None):
        return oidc.login(browser or self.browser, "private", self.authority, self.audit)


@pytest.fixture
def flow(key, monkeypatch):
    fixture = Flow(key)
    monkeypatch.setattr(oidc.httpx, "Client", Mock(return_value=fixture.http))
    return fixture


def test_binding_and_fresh_introspection(flow):
    session = flow.login()
    principal = session.current_principal()
    assert principal.employee_id == "EMP-000001" and principal.roles == {BusinessRole.EMPLOYEE}
    assert principal.valid_until.timestamp() == flow.active["exp"]
    assert flow.http.post.call_count == 3
    assert flow.journal.snapshot()[0].outcome is AuditOutcome.SUCCESS
    session.close()
    with pytest.raises(IdentityError):
        session.current_principal()
    assert flow.http.post.call_count == 3


@pytest.mark.parametrize("change", [
    {"iss": "other"}, {"aud": "other"}, {"aud": [oidc.CLIENT, "other"]}, {"azp": "other"},
    {"nonce": "wrong"}, {"sub": ""}, {"sub": "bob"}, {"at_hash": "wrong"}, {"sid": "other"},
    {"exp": 1}, {"iat": 9999999999}, {"exp": 9999999999}, {"exp": "1"}, {"nbf": 9999999999},
])
def test_bad_claims_never_open_session(flow, change):
    flow.override.update(change)
    with pytest.raises(IdentityError) as failure:
        flow.login()
    assert "private" not in str(failure.value)
    assert flow.journal.snapshot()[0].outcome is AuditOutcome.DENIED
    flow.http.close.assert_called_once()


@pytest.mark.parametrize("revoked", [False, True])
def test_signed_idp_role_cannot_replace_owner_roles(flow, revoked):
    assigned = flow.authority.account.return_value
    empty = replace(assigned, roles=frozenset())
    accounts = Mock(return_value=(Account(assigned if revoked else empty, True),))
    flow.authority = SyntheticAuthority(accounts, lambda: (), "synthetic", lambda: flow.now)
    if revoked:
        session = flow.login()
        accounts.return_value = (Account(empty, True),)
        with pytest.raises(IdentityError):
            session.current_principal()
        accounts.return_value = (Account(assigned, True),)
        with pytest.raises(IdentityError):
            session.current_principal()
        assert flow.journal.snapshot()[0].outcome is AuditOutcome.SUCCESS
    else:
        with pytest.raises(IdentityError):
            flow.login()
        assert flow.journal.snapshot()[0].outcome is AuditOutcome.DENIED
    flow.http.close.assert_called_once()


def test_signature_required(flow):
    flow.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(IdentityError):
        flow.login()
    flow.authority.account.assert_not_called()


@pytest.mark.parametrize("change", [
    {"active": False}, {"active": 1}, {"iss": "other"}, {"client_id": "other"},
    {"sid": "other"}, {"sub": "other"}, {"exp": 1},
])
def test_invalid_introspection_ends_session(flow, change):
    session = flow.login()
    flow.active.update(change)
    with pytest.raises(IdentityError):
        session.current_principal()
    flow.active.update(active=True)
    with pytest.raises(IdentityError):
        session.current_principal()
    assert flow.http.post.call_count == 3


@pytest.mark.parametrize("transform", [
    lambda url: url + "&code=second", lambda url: url + "#fragment",
    lambda url: url.replace("127.0.0.1", "other"), lambda url: url.replace("state=", "state=x"),
    lambda url: url.replace("keycloak", "other"), lambda url: url + "&error=denied",
])
def test_invalid_callback_prevents_exchange(flow, transform):
    with pytest.raises(IdentityError):
        flow.login(lambda url: transform(flow.browser(url)))
    flow.http.post.assert_not_called()


def test_replayed_callback_and_late_browser(flow, monkeypatch):
    flow.login().close()
    flow.http.post.reset_mock()
    with pytest.raises(IdentityError):
        flow.login(lambda _: flow.redirect)
    monkeypatch.setattr(oidc, "monotonic", Mock(side_effect=[0, 90]))
    with pytest.raises(IdentityError):
        flow.login()
    flow.http.post.assert_not_called()


def test_changed_mapping_and_unavailable_idp(flow):
    session = flow.login()
    flow.authority.account.return_value = Mock()
    with pytest.raises(IdentityError):
        session.current_principal()
    flow.http.post.side_effect = RuntimeError("private diagnostic")
    with pytest.raises(IdentityError) as error:
        flow.login()
    assert "private" not in str(error.value)


def test_no_browser_before_admission(flow):
    browser = Mock()
    flow.audit = AuditRecorder(InMemoryAuditJournal(1), ConfigurationReference(1, 1))
    flow.login().close()
    with pytest.raises(AuditUnavailable):
        flow.login(browser)
    browser.assert_not_called()


def test_failed_final_audit_blocks_session_and_disposes_client(flow, monkeypatch):
    def fail(_):
        raise AuditUnavailable()

    monkeypatch.setattr(flow.journal, "_commit", fail)
    with pytest.raises(AuditUnavailable):
        flow.login()
    flow.http.close.assert_called_once()


def test_clock_jump_closes_the_session(flow, monkeypatch):
    session = flow.login()
    monkeypatch.setattr(oidc, "monotonic", lambda: session._tick + 10)
    with pytest.raises(IdentityError):
        session.current_principal()
    flow.http.close.assert_called_once()


def test_no_fallback_to_previous_principal_during_outage(flow):
    session = flow.login()
    flow.http.post.side_effect = TimeoutError("private token")
    with pytest.raises(IdentityError) as error:
        session.current_principal()
    assert "private" not in str(error.value)
    flow.http.close.assert_called_once()
