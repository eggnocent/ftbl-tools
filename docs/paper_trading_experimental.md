# Experimental paper-trading treatment

`config/paper_trading_experimental.env` and the local runtime override enable
only `paper_full_experimental` under `DEPLOYMENT_SCOPE=PAPER_TRADING`.

- Treatment: `7b6f8e57b72ff61fca26004a65b1ccec9ef1829e57f821e11a2cff7a05f49fca`
- Signal: validated `EVIDENCE_GROUNDED_1X2_CONTEXT`, `context_only`, odds
  blinded.
- Influence: a Python bounded mass shift of at most `0.01`; no free-text or
  provider probability is accepted.
- Economics: Python reweights the canonical margin distribution, then reruns
  ordinary market selection and the robust-EV selector. The treatment is held
  separately from the published Python control in
  `paper_trading_experiment_snapshots`.
- Stakes: the repository has no dynamic staking engine. Both arms therefore
  use the existing one-unit hypothetical evaluator convention
  (`flat_unit_hypothetical_v1`), never a provider-supplied amount.
- Settlement: final scores settle each stored control/treatment contract via
  the canonical AH/O-U rules. There is no bookmaker/payment/execution object.

The arm is unavailable (while the Python control remains available) on provider,
schema, evidence, budget/deadline/circuit, identity, compliance, or kill-switch
failure. Case 5 evaluator output labels paper results hypothetical and returns
`MANUAL_REVIEW_REQUIRED`; it cannot promote the treatment.
