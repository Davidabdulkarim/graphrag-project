# ADR 0005: Identity and request context

**Status:** Accepted for the WP6.2 contract and local development entry point. Enterprise execution remains disabled.

## Context

[ADR 0004](0004-security-architecture.md) separates authenticated identity, graph identity, question scope and permission to disclose information. The synchronous CLI currently runs a single local chat over synthetic data. A chat retains focus and a provider request budget across questions. Neither establishes who is asking.

## Decision

The CLI explicitly selects local development before opening resources. Direct Python callers supply a keyword-only `context_factory` to `Chat`. It must create a fresh context per logical question. Use `local_context` for local development. The CLI has no role selector, user override or enterprise fallback. Live model consent and billing flags remain independent.

After input and budget checks, `Chat.ask` obtains one immutable `RequestContext`. Only local contexts without a principal may execute. The question retains that snapshot across clarifications, binding copies and exchange restarts. The request UUID is internal and carries no authority. The model receives no identity fields. Context failures precede question work and leave focus and budget unchanged. Reset still clears focus only. UTC timestamps describe identity validity and the monotonic clock still measures active question time.

A future trusted adapter implements `IdentityProvider.current_principal()`. It must verify the account, issuer, subject, role assignments and any employee mapping against the authorities in the [information policy](../information-policy.md). A constructed data object alone proves nothing about its source. Use the exact issuer and subject pair in line with [OpenID Connect Core 5.7](https://openid.net/specs/openid-connect-core-1_0.html#ClaimStability). Employee IDs are separate and optional. A role set may be empty. No role implies another or grants a resource scope by itself.

`enterprise_context` asks the adapter for a snapshot on each invocation. The adapter supplies the intersection of validity periods for its verified inputs. The factory checks the UTC interval including its start and excluding its end after acquisition. Typed failures propagate, unexpected provider failures become an unavailable error and interrupts propagate. Never include credentials, raw claims or provider diagnostics in the contract. Keep project membership and other resource mandates with their policy owners.

## Alternatives and consequences

Explicit context passing keeps request ownership visible during synchronous calls. Global state or ambient context would obscure the boundary. Selecting an identity SDK now would assume a deployment and client model that the project has yet to choose.

Local development has no user access filtering. Use synthetic data only. The CLI can make live provider calls with the existing opt-ins. Direct retrieval APIs remain unchanged. The local process is not a shared enterprise deployment boundary.

Before enabling enterprise execution, provide an approved authentication integration, current authorization decisions for retrieval and evidence, conversation ownership and provider disclosure controls. The snapshot check at creation alone cannot guarantee continued authority. Reassess reused information under current policy. WP6.2 implements none of these enterprise permissions.
