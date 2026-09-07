# Best Bet constrained to displayed predictions

User requirement: Best Bet must reference the same market, side and line as one of the six market cards. A gated NO BET card cannot become Best Bet.

Root cause: aggressive_net_ev_v2 enumerated alternative contracts from raw bookmaker quotes. This was intentional in the preceding implementation, but did not meet the clarified product requirement. For match 46500 it selected BTTS No while the card showed gated Yes. The final candidate-ID validator checked economic eligibility but did not check the displayed prediction identity.

Policy displayed_markets_net_ev_v3 now filters exact card identity before economic evaluation, marks gated matches ineligible, rechecks the chosen contract before publication, and instructs the LLM to choose only the supplied displayed selections or NO_BET. Confidence is sourced from the matching card; settlement economics continue to use the exact quote. Existing exclusion of unverified European Handicap quotes is preserved. The selection pool is a subset of the six cards, not a guarantee that all six have an executable contract.

Publication is revalidated after forward evidence persistence, before the final economic decision ledger and Match cache are written. This prevents late card gates leaving a stale best-bet ledger entry.

The match/detail/list/history API suppresses stale stored Best Bets that disagree with the current cards, without overwriting historical predictions or settlement records. The detail UI explains that the old selection differs from an active market and requires regeneration.

Verification:
- Seven regression tests failed on the old candidate builder/final validator, then passed.
- A stored mismatching API regression failed before the read-time guard, then passed.
- 84 backend tests passed, covering displayed contracts, economic selection, settlement, O/U integrity and exact AH quotes.
- Frontend typecheck passed.
- Local GET /api/matches/46500 returns best_bet=null and OUTSIDE_DISPLAYED_MARKETS for the old BTTS No.
- Offline diagnostic with stored selector inputs and displayed predictions for snapshot 9 has zero eligible candidates. Evidence: reports/diagnostics/match46500_displayed_candidates.json. No LLM request or production prediction regeneration was performed.

Coverage target remains 80%, but the exact-card constraint takes precedence; thresholds were not tuned to restore coverage. New policy has a separate cohort. New forward manifests retain the September 7–27, 2026 WIB period and preserve all preceding manifests; the not-yet-started scheduled v4 job now points to v5. Source hashes were frozen for the final backend implementation.

Changes are active on the local reload backend. No commit or push was performed in this task.
