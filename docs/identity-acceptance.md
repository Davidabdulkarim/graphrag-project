# WP7.6 local identity acceptance

Starting revision f526be2. Synthetic fixtures only. Keep the enterprise CLI
closed and preserve ADR 0005, ADR 0006, ADR 0012 and ADR 0015.

| Boundary | Permit oracle | Refusal oracle |
| --- | --- | --- |
| Browser | One authorization code from the fixed realm and client, matching state, S256 verifier and nonce | Wrong callback, issuer, state, replay, timeout or protocol error cannot establish a session |
| Assertion | Pinned issuer, exact client, verified RS256 signature, fresh subject and active corresponding access token | Invalid signature, wrong claims, stale or unavailable session and revoked account fail before use |
| Account | Unique current exact issuer and subject assignment with verified employee and roles | Missing, ambiguous, expired, disabled or changed binding denies reuse. Ignore token roles and names |
| Authority | Independent effective snapshot for this owner, purpose and namespace on the synthetic UTC day | Missing, conflicting, stale, revoked, late or expired evidence and rollover deny further use |
| Conversation | Original owner may use the established control path with durable C3 events | Another authenticated owner may neither ask, reset nor close. No identity data in audit payloads or public failures |

The [WP7.7 integration](enterprise-integration-acceptance.md) joins the
synthetic answer path to the live graph. DR01–04 owner
approval and V6 remain open.

## Reproduce

Use the [Phase 7 prerequisites](phase-7.md#wp72-local-infrastructure-check).
Install the optional identity extra for the signed offline tests. The Docker
runner builds its own non-root browser client with Debian Chromium and
Playwright. Only image builds and pulls need external network access.

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev,persistence,identity]"
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider --tb=short tests/test_synthetic_authority.py tests/test_identity.py tests/test_authorization.py tests/test_enterprise_conversation.py tests/test_conversation_audit.py tests/test_local_login.py tests/test_audit.py tests/test_security_isolation.py tests/test_persistence.py tests/test_login_integration_config.py
.\.venv\Scripts\python.exe -B scripts/run_persistence_integration.py --identity
.\.venv\Scripts\python.exe -B scripts/run_persistence_integration.py --identity --governance
```

Use a trusted Docker host. Never supply real accounts. The random project
generates separate client, administrator, user and database secrets. Operators
can inspect container environments. The realm has two fixed synthetic
subject IDs. The browser test container has access to Keycloak and an audit
writer connection. It has no graph, IdP database, inspection or administrative
credentials. The runner executes the account change inside Keycloak. A
separate probe inspects durable outcomes. Teardown destroys the project.
The combined command also exercises the graph scenario. Budget memory for
Keycloak, two Neo4j servers, Chromium and both PostgreSQL services.
The Python base and server images are pinned. The Chromium package comes
from the configured Debian repository and can change between builds.

The callback is exercised by intercepting the authorization server's
redirect in the browser driver. No port is published. This verifies the
login protocol within the fixture. A deployed callback endpoint, public
cookies, reverse proxies and multi-user session routing are outside this test.
The deployment block in [ADR 0016](adr/0016-local-browser-identity.md) applies.
