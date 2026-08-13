# DeepSeek shadow evidence collection

The frozen primary collection treatment is defined in
`config/deepseek_shadow_collection.json` and is deliberately opt-in.  Its
signal is `EVIDENCE_GROUNDED_1X2_CONTEXT`, with `context_only` evidence,
`blinded` odds, `policy_effect=NONE`, and `rollout=shadow`.  The legacy raw
Turn-1 direction is `LEGACY_UNGROUNDED_TURN1`; it is not a primary signal and
is excluded from full/context-only/odds-blinded treatment comparisons.

Enable collection only after the deployment's actual provider, model, and
model fingerprint have been recorded in a newly reviewed config artifact:

```sh
SHADOW_COLLECTION_ENABLED=true
```

The configured treatment ID binds the provider/model, prompt and schema,
claim and evidence contract versions, feature snapshot, policy, evidence and
odds mode, thinking mode, and the collection start time.  A material change
requires a new config artifact and treatment ID; it must not overwrite or
pool the existing cohort.  The optional comparison arm remains disabled until
it has its own canonical identity and deterministic assignment rule.

Every assigned match is persisted in the denominator, including provider,
schema, evidence, deadline, and budget failures.  A failed LLM call publishes
the unchanged Python baseline and is explicitly ineligible for a signal-only
comparison; it is never silently removed.  A predictive 1X2 row needs a
pre-event Python snapshot, valid PIT evidence/provenance, a complete stable
treatment identity, and a settled result.  Exact market rows additionally
need a PIT-valid quote and use the canonical settlement engine.  Closing line
value remains unavailable unless a reliable point-in-time closing quote is
stored with source and timestamp.

Use the read-only UTC daily report:

```sh
PYTHONPATH=. venv/bin/python -m backend.tools.report_shadow_collection_health --date 2026-08-11
```

It reports denominator, eligibility/exclusions, LLM availability, treatment
contamination, settlement backlog, cost/latency, and data missingness.  It is
not a promotion or ROI report.  During a collection window, do not tune
provider/model, prompts, schema, claims, evidence contract, features, policy,
or modes based on interim hit rate or ROI.  Any such change starts a separate
treatment and evaluation cohort.  Case 5's pre-registered thresholds and
manual promotion gate remain the only route to review; no collection report
can activate CANARY or FULL.
