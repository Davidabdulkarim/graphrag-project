# ADR 0016 – Browser identity for the synthetic integration

**Local decision for WP7.6.** The enterprise CLI remains disabled. No real
accounts, enterprise transport or provider traffic are permitted. See
[ADR 0012](0012-enterprise-infrastructure.md) and the
[acceptance oracles](../identity-acceptance.md).

## Authentication

Run a confidential client in the disposable integration network. Chromium
follows the authorization code flow in an isolated browser context per owner.
Intercept the exact loopback callback in the test driver. No host listener,
published port, password grant, implicit grant or token in the callback.
Keycloak alone receives the synthetic login form. The client secret stays
out of the browser request. Use fresh state, nonce and S256 PKCE for each
attempt. Consume a single callback within 90 seconds. Reject unexpected
parameters, duplicate keys, alternate paths, issuer changes and errors.

Pin the local issuer and endpoint paths. Use PyJWT with only RS256 and the
matching signing key from that realm. Require the exact client audience,
authorized party, subject, validity, nonce, access token hash and session binding.
The realm mapper includes the login client as an access-token audience
for [Keycloak introspection](https://www.keycloak.org/docs/latest/upgrading/).
Keep audience enforcement enabled. Ignore
display names, employee fields, email and role claims. Keep the access
token in process for live introspection. Never refresh the session or
silently change accounts. Recheck the issuer, client, subject, session,
expiry and current account on each principal lookup. Terminate local reuse
on failure. Closing the local handle releases its transport and references.
It does not log the user out of an external SSO service.

See [OpenID Connect Core](https://openid.net/specs/openid-connect-core-1_0.html#IDTokenValidation),
[OAuth security BCP](https://www.rfc-editor.org/rfc/rfc9700.html) and
[Keycloak endpoints](https://www.keycloak.org/securing-apps/oidc-layers).
This fixture uses HTTP only inside a trusted disposable network. It assumes
the integrity of Keycloak, its signing key endpoint, Docker and test code.
A signature cannot compensate for a compromised source of signing keys.
Deployment needs a separately approved HTTPS origin, trust configuration,
secret management, browser session protection and logout lifecycle.

## Account, mandates and conversation

The synthetic source reads immutable owner exports independently of graph
contents. Require exactly one enabled issuer and subject assignment with
employee binding and at least one explicit business role from the owner.
Reject an empty assignment on login, recheck and mandate lookup even if
the identity provider asserts roles. Pin that assignment for the login.
Replacing even its validity window requires a new login. A mandate must
reference the current assignment and match the purpose and namespace.
Require active employment in this fixture. Intersect validity windows and
cap at the next UTC midnight. Reject ambiguous, unavailable or stale exports.
No authority is inferred from Keycloak groups or graph relationships.

The fixture uses five-minute tokens and rejects a wall-clock change of
two seconds or more relative to elapsed monotonic time during a session.
An already inaccurate host can evade this jump check. Production requires
approved time synchronization, calendar, revocation latency and drift policy.
Rechecking introspection adds network cost to each conversation check.
Measure it within the original active-time budget before considering caching.
No positive cache or fallback principal is available.

Reserve a C3 identity event before browser navigation and complete it
before returning a session. Existing conversation admission, owner,
publication, authority and release checks remain in force. A successful
identity check may still precede an ownership denial. Admission and outcome
records contain no raw assertions, names, credentials or stable subject IDs.
Attribution and independent review remain deployment requirements.
