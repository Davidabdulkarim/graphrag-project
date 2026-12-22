"""Exercise the actual HTTP client against a local, counting byte stream."""

from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

httpx = pytest.importorskip("httpx")
pytest.importorskip("jwt")
from graphrag import local_login as oidc
from graphrag.audit import AuditOutcome, AuditRecorder, ConfigurationReference, InMemoryAuditJournal
from graphrag.identity import IdentityError


class Body(httpx.SyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.consumed = 0
        self.closed = False

    def __iter__(self):
        for chunk in self.chunks:
            self.consumed += len(chunk)
            yield chunk

    def close(self):
        self.closed = True


@pytest.mark.parametrize("status,headers,limit", [
    (200, {}, 65537),
    (200, {"Content-Length": "65538"}, 0),
    (503, {}, 0),
    (200, {"Content-Encoding": "gzip"}, 0),
])
def test_abort_before_reading_tail(monkeypatch, status, headers, limit):
    body = Body([b" " * 65536, b" ", b"!"])
    client = httpx.Client(transport=httpx.MockTransport(
        lambda request: httpx.Response(status, headers=headers, stream=body)))
    monkeypatch.setattr(oidc.httpx, "Client", lambda **kwargs: client)
    journal = InMemoryAuditJournal(1)
    recorder = AuditRecorder(journal, ConfigurationReference(7, 8))

    def browser(url):
        state = parse_qs(urlsplit(url).query)["state"][0]
        return oidc.CALLBACK + "?" + urlencode(dict(state=state, iss=oidc.ISSUER, code="one"))

    with pytest.raises(IdentityError):
        oidc.login(browser, "private", None, recorder)
    assert body.consumed <= limit
    assert body.closed and client.is_closed
    assert journal.snapshot()[0].outcome is AuditOutcome.DENIED


@pytest.mark.parametrize("endpoint", ["token", "certs", "token/introspect"])
def test_exact_limit_and_stream_deadline(monkeypatch, endpoint):
    url = oidc.ENDPOINT + "/" + endpoint
    method = "GET" if endpoint == "certs" else "POST"
    body = Body([b" " * 65534, b"{}"])
    with httpx.Client(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=body))) as client:
        assert oidc._json(client, method, url) == {}
        assert body.closed and body.consumed == 65536
        body = Body([b"{", b" ", b"}"])
        times = iter([0, 0, 1, 3])
        monkeypatch.setattr(oidc, "monotonic", lambda: next(times))
        with pytest.raises(IdentityError):
            oidc._json(client, method, url)
        assert body.closed and body.consumed == 2
