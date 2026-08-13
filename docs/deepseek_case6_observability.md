# DeepSeek Case 6 observability contract

Case 6 is append-only operational telemetry. It must not alter prediction
probability, market economics, eligibility, stake, Best Bet, or Case 5 state.

`llm_provider_attempt_audits` records every admitted physical attempt with its
logical/prediction/treatment correlation, lifecycle timestamps, provider/model
provenance, exposed token fields, cache data, exact pricing version, retry index
and normalized error. Missing provider usage stays null. Prompt content,
credentials, authorization headers, and API keys are excluded.

`llm_logical_call_audits` aggregates an intent across retries. The prediction
aggregate table stores total calls, attempts, tokens, known cost, wall-clock
contribution, failures/skips/deferred counts, and the cost soft-limit flag.

Pricing comes only from `config/llm_pricing.json`. The checked-in registry is
versioned but intentionally empty until an operator enters verified provider
prices. Unknown model pricing produces `COST_PRICING_UNKNOWN`; previous audit
rows keep their own price/version snapshot and are never silently recalculated.

Raw physical records have configurable 90-day proposed retention
(`LLM_RAW_ATTEMPT_RETENTION_DAYS`). Aggregates and treatment/promotion history
are long-lived. The code only reports retention eligibility; deletion requires a
separately approved job.

`DISTRIBUTED_RUNTIME_COORDINATION_REQUIRED` remains a blocker before any
multi-worker deployment. The per-prediction budget registry, circuit breaker,
retry/idempotency state, and consensus executor are process-local by design in
this phase; Case 6 records their effects but does not claim cross-worker safety.
