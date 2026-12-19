# ADR 0011 – Independent security verification and release acceptance

**Status** Accepted verification procedure for WP6.8. No grant or release is implied.

## Decision

Use the [security matrix](../security-verification.md) to trace ADRs 0004–0010.
Define expected decisions directly from the policy and acceptance cases before
examining outputs. Fixtures may supply inputs. Production policy functions,
returned permissions and snapshots of previous answers cannot supply the oracle.
Use paired inputs to vary hidden facts while preserving global identity and
evidence integrity. Test ambiguous identity and competing edges separately.

| Level | Evidence and limit |
| --- | --- |
| V1 | Inspect entry points, control flow, configuration and trust boundaries. |
| V2 | Exercise deterministic permits, denials, expiry and limits with explicit expected values. |
| V3 | Exercise real application components with synthetic sources and controlled failures. |
| V4 | Run both isolated Neo4j modes on the candidate. A profile is supplemental. |
| V5 | A separate reviewer or fresh session reviews the pinned implementation, controls, test oracles and omissions independently. |
| V6 | Accountable owners verify the intended deployment, integrations and operating conditions. |

Record the full candidate SHA, clean working tree, environment, commands, actual
results and reviewer disposition. V1–V3 are supplied by the implementer. Require
V4, V5 and a manual full offline regression before offline acceptance. V4
addresses applicable database controls only. V5 must examine baseline controls
and the delta, reproduce concerns independently and state whether to accept.
A new code, test or tool revision requires a new candidate and relevant
reverification. A documentation-only record may reference the reviewed SHA.

## Findings and closure

P0 covers unauthorized disclosure or bypass. P1 covers broken guarantees or
material gaps. Both block closure until corrected and reviewed. Reproduce
confirmed P2 correctness issues and fix contract deviations in scope. For P3
record proportionate corrections or explicit disposition. For each finding
record the affected control, cause, related paths, reproducer, fix, regression
and review result. Retain the original failing evidence when a rerun succeeds.

Mark controls VERIFIED, PARTIAL, FAILED, DEFERRED, DEPLOYMENT_REQUIRED or
NOT_APPLICABLE at the level assessed. Use PARTIAL for pending evidence and
state what is missing. Require explicit acceptance of residual limitations.
Do not collapse a missing live run, skip or unreviewed assumption into a pass.

## Consequences

The offline decision covers the synthetic application and isolated test
database. V6, owner approval and a separate release decision are required
before enterprise activation. Local development remains synthetic-only.
A single aggregate test count or self-review cannot establish closure.
Keep the existing test runners and human-reviewed evidence instead of
assigning release authority to a reporting script.
