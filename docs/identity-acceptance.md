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

WP7.7 joins the synthetic answer path to the live graph. DR01–04 owner
approval and V6 remain open.
