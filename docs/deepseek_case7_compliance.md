# DeepSeek Case 7 scope and compliance controls

DeepSeek is a technology/reasoning dependency. It does not determine the
application's probabilities, economics, eligibility, stakes, Best Bet, or
promotion result; it is not a sponsor, endorser, certifier, or partner.

`DEPLOYMENT_SCOPE` is explicit and defaults to `RESEARCH_INTERNAL`. Supported
values are `RESEARCH_INTERNAL`, `PAPER_TRADING`, `PRIVATE_ANALYTICS`,
`PUBLIC_ANALYTICS`, and `PUBLIC_BETTING_RELATED`. Public-sensitive scopes require
an explicit jurisdiction, current provider-terms identity, disclosure, neutral
branding, disabled execution capability, and a matching unexpired external
approval artifact. Failure disables DeepSeek policy effect/public exposure while
leaving the baseline analytical engine intact.

The code does not decide legality. In particular, Indonesia public betting-related
scope has no automatic bypass: it remains configured-not-approved unless a valid
external artifact is supplied. Paper trading is tagged as hypothetical and has no
real-money execution capability.

Public serializers are provider-neutral and remove model, fingerprint, prompt,
treatment, and debug/provider details. Internal diagnostic views preserve them.
Public AI disclosure text is versioned in `config/public_ai_disclosure.json`.
Provider policy identity and review dates are configuration, not hardcoded facts;
terms drift/expiry produces `COMPLIANCE_REVALIDATION_REQUIRED`.

`PUBLIC_INTERNAL_AUTHORIZATION_BOUNDARY_REQUIRED` remains a public-deployment
blocker until an application authorization/RBAC boundary formally separates
internal diagnostics from end-user access. This control layer does not build or
infer that authorization system.
