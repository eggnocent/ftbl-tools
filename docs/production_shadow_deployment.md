# Production deployment: Python authority with DeepSeek shadow collection

Use `config/production_shadow.env` after supplying the deployment's normal
secret/provider environment.  It intentionally sets `DEPLOYMENT_SCOPE` to
`RESEARCH_INTERNAL`: this is the most conservative valid existing scope for
an operator-run production service while public authorization remains a
separate requirement.

The profile enables only shadow observation:

- Python prediction, market economics, and Best Bet remain authoritative.
- `LLM_1X2_BOUNDED_MODE=shadow` and canary percentage is zero.
- `LLM_REQUIRED_FOR_PREDICTION=false`; every DeepSeek failure publishes the
  Python baseline and is retained as LLM observability.
- Collection uses the separate `deepseek-v4-flash` identity in
  `deepseek_shadow_collection_production.json`.  It does not overwrite the
  earlier `deepseek-chat` research treatment.
- No execution capability, auto-promotion, CANARY, or FULL state is enabled.

The profile must be deployed only where `OPENAI_BASE_URL` resolves to the
approved DeepSeek endpoint and `OPENAI_MODEL` remains `deepseek-v4-flash`.
If a provider response exposes a different actual model or fingerprint, the
row is marked treatment-mismatched and stays Python-only; register a new
treatment for any later experiment rather than editing this identity.

There is no deployment target, container manifest, or infrastructure control
in this repository.  Applying this profile to an external production host is
an operator deployment step; it does not grant public-scope compliance or LLM
policy authority.
