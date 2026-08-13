# DeepSeek production early canary

This is a prediction-influence experiment for a deterministic 5% cohort in
`PRIVATE_ANALYTICS`. It is not FULL promotion and it creates no wagering,
bookmaker, account, payment, deposit, or withdrawal capability.

The provider returns only an evidence-grounded categorical signal. The shared
`bounded_probability_adjustment_v1` Python policy may move the selected 1X2
outcome by at most 0.01 and renormalizes H/D/A. Python then reweights its own
margin distribution and reruns the canonical market/economic and Best Bet
selectors. Provider text or fields are never accepted as probability, EV,
edge, fair odds, eligibility, Best Bet, or stake.

Runtime admission requires all of the following:

- exact registered treatment identity and frozen provider/model fingerprint;
- Case 5 state `CANARY` with structured early-canary approval;
- deterministic assignment version/salt/percent matching the approval;
- valid configured compliance scope with execution disabled;
- inactive treatment kill switch.

Any provider, schema, evidence, identity, normalization, compliance, budget,
deadline, or circuit failure publishes the unchanged Python baseline and
records the assigned canary as unavailable. Scientific status remains separate
from deployment state; early activation retains
`EARLY_PROMOTION_WITH_INSUFFICIENT_EVIDENCE` until a separate governance action.

## Runtime call order and priority

For a `CANARY` assignment the production path is deliberately context-first:
Python baseline, PIT `EvidenceSnapshot`, P0 evidence-grounded 1X2 assessment,
bounded adjustment, then Python market recomputation. The legacy ungrounded
Turn-1 call is disabled in normal production runtime and cannot consume the
canary deadline. `CONTROL` assignments publish Python-only without waiting for
an LLM call. Optional research work uses lower budget priorities and is never a
prerequisite for prediction publication.

Late provider responses remain unusable for prediction mutation, but their
immutable response metadata, token usage, HTTP status, latency, lateness, and
cost (when pricing is registered) are retained in the attempt audit. Provider
identity is recorded as `deepseek`; `openai_compatible` describes only the
transport protocol.

Operational health is available to internal operators with:

```bash
venv/bin/python -m backend.tools.report_production_canary_health
```

No public diagnostic endpoint is added because the repository still lacks a
formal public/internal authorization boundary. FULL remains a separate manual
Case 5 transition and is not enabled by this configuration.
