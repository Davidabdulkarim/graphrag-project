"""One synthetic Keycloak browser login. Only for the isolated Docker network."""

from base64 import urlsafe_b64encode
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
import json
from secrets import compare_digest, token_urlsafe
from time import monotonic
from urllib.parse import parse_qsl, urlencode

import httpx
import jwt

from graphrag.audit import AuditEventType, AuditOutcome, AuditReason, AuditRecorder
from graphrag.identity import AuthenticatedPrincipal, IdentityError, IdentityIssue, PrincipalId
from graphrag.synthetic_authority import SyntheticAuthority

ISSUER = "http://keycloak:8080/realms/synthetic"
ENDPOINT = ISSUER + "/protocol/openid-connect"
CLIENT = "graphrag-login"
CALLBACK = "http://127.0.0.1:8765/callback"
_MAX_RESPONSE_BYTES = 65536
_REQUEST_SECONDS = 3


def _b64(value: bytes) -> str:
    return urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _require(condition):
    if not condition:
        raise IdentityError(IdentityIssue.INVALID)


def _code(url: str, state: str) -> str:
    path, _, query = url.partition("?")
    _require(path == CALLBACK and len(url) <= 4096 and "#" not in url)
    pairs = parse_qsl(query, strict_parsing=True, keep_blank_values=True, max_num_fields=4)
    fields = dict(pairs)
    _require(len(pairs) == len(fields) and fields.keys() <= {"iss", "state", "code", "session_state"}
             and fields.get("iss") == ISSUER and compare_digest(fields["state"], state)
             and fields.get("code"))
    return fields["code"]


def _json(http, method, url, **options):
    """Bound the wire body before JSON parsing, including chunked responses."""
    deadline = monotonic() + _REQUEST_SECONDS
    data = bytearray()
    with http.stream(method, url, headers={"Accept-Encoding": "identity"}, **options) as response:
        _require(response.status_code == 200 and monotonic() < deadline)
        _require(response.headers.get("content-encoding", "identity").lower() == "identity")
        length = response.headers.get("content-length")
        if length is not None:
            _require(length.isdecimal() and int(length) <= _MAX_RESPONSE_BYTES)
        for chunk in response.iter_raw():
            _require(monotonic() < deadline and len(data) + len(chunk) <= _MAX_RESPONSE_BYTES)
            data.extend(chunk)
        _require(length is None or len(data) == int(length))
    body = json.loads(data.decode("utf-8"))
    _require(type(body) is dict and monotonic() < deadline)
    return body


def _assertion(raw, keys, nonce, access):
    header = jwt.get_unverified_header(raw)
    _require(header.get("alg") == "RS256" and type(header.get("kid")) is str and header["kid"]
             and not header.keys() & {"crit", "jku", "jwk", "x5u"})
    key, = (k for k in keys if k["kid"] == header["kid"])
    _require(key["kty"] == "RSA" and key["use"] == "sig" and key["alg"] == "RS256")
    claims = jwt.decode(raw, jwt.PyJWK(key).key, algorithms=["RS256"], issuer=ISSUER, audience=CLIENT,
                        options={"strict_aud": True, "require": [
                            "iss", "sub", "aud", "azp", "iat", "exp", "nonce", "sid", "at_hash"]})
    _require(claims["azp"] == CLIENT and compare_digest(claims["nonce"], nonce)
             and claims["sub"].isascii() and 0 < len(claims["sub"]) <= 255
             and type(claims["sid"]) is str and claims["sid"]
             and compare_digest(claims["at_hash"], _b64(sha256(access.encode("ascii")).digest()[:16]))
             and type(claims["iat"]) is int and type(claims["exp"]) is int
             and 0 < claims["exp"] - claims["iat"] <= 300)
    return claims


class LoginSession:
    """Single owner. No refresh, account switching or cached introspection result."""

    def __init__(self, http, secret, authority, claims, access):
        self._http = http
        self._secret = secret
        self._authority = authority
        self._access = access
        self._sid = claims["sid"]
        self._owner = PrincipalId(ISSUER, claims["sub"])
        self._start = datetime.fromtimestamp(claims["iat"], UTC)
        self._end = datetime.fromtimestamp(claims["exp"], UTC)
        self._origin = datetime.now(UTC)
        self._tick = monotonic()
        self._assignment = authority.account(self._owner)
        _require(self._assignment.identity == self._owner)

    def current_principal(self) -> AuthenticatedPrincipal:
        try:
            _require(self._access and datetime.now(UTC) < self._end)
            active = _json(self._http, "POST", ENDPOINT + "/token/introspect",
                           auth=(CLIENT, self._secret), data={"token": self._access})
            _require(active["active"] is True)
            _require(active["iss"] == ISSUER and active["client_id"] == CLIENT)
            _require(active["sub"] == self._owner.subject and active["sid"] == self._sid)
            _require(type(active["exp"]) is int)
            assignment = self._authority.account(self._owner)
            _require(assignment == self._assignment)
            principal = replace(assignment, valid_from=max(assignment.valid_from, self._start),
                                valid_until=min(assignment.valid_until, self._end,
                                                datetime.fromtimestamp(active["exp"], UTC)))
            now = datetime.now(UTC)
            _require(abs((now - self._origin).total_seconds() - (monotonic() - self._tick)) < 2
                     and principal.valid_from <= now < principal.valid_until)
            return principal
        except Exception:
            self.close()
            raise IdentityError(IdentityIssue.NOT_CURRENT) from None

    def close(self):
        if self._access is None:
            return
        self._access = self._secret = None
        self._http.close()


def login(browser: Callable[[str], str], secret: str, authority: SyntheticAuthority,
          audit: AuditRecorder) -> LoginSession:
    """The trusted browser driver returns exactly one intercepted loopback navigation."""
    http = httpx.Client(timeout=_REQUEST_SECONDS, trust_env=False, follow_redirects=False)
    session = None
    try:
        with audit.record(AuditEventType.IDENTITY) as event:
            try:
                _require(type(secret) is str and secret.strip())
                state, nonce, verifier = (token_urlsafe(32) for _ in range(3))
                query = urlencode(dict(client_id=CLIENT, redirect_uri=CALLBACK, response_type="code",
                                       scope="openid", state=state, nonce=nonce, code_challenge_method="S256",
                                       code_challenge=_b64(sha256(verifier.encode("ascii")).digest())))
                start = monotonic()
                code = _code(browser(ENDPOINT + "/auth?" + query), state)
                _require(monotonic() - start < 90)
                tokens = _json(http, "POST", ENDPOINT + "/token", auth=(CLIENT, secret),
                               data=dict(grant_type="authorization_code", code=code,
                                         redirect_uri=CALLBACK, code_verifier=verifier))
                keys = _json(http, "GET", ENDPOINT + "/certs")["keys"]
                claims = _assertion(tokens["id_token"], keys, nonce, tokens["access_token"])
                session = LoginSession(http, secret, authority, claims, tokens["access_token"])
                session.current_principal()
            except Exception:
                event.finish(AuditOutcome.DENIED, AuditReason.IDENTITY)
                raise IdentityError(IdentityIssue.INVALID) from None
            event.finish(AuditOutcome.SUCCESS)
        return session
    except BaseException:
        if session is None:
            http.close()
        else:
            session.close()
        raise
