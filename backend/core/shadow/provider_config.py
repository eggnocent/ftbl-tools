"""
Team stats provider configuration.

TEAM_STATS_PROVIDER=whoscored   (default)   WhoScored Detailed is primary
TEAM_STATS_PROVIDER=sofascore               Legacy only — not recommended

LEGACY_SOURCE_COMPARISON_ENABLED=false (default)
    Shadow comparison skips sc_* lookup; runs internal sanity audit instead.
    Set to true only if sc_* data already present in DB AND you want the optional
    delta/correlation check. Never scrape Sofascore just to enable comparison.

──── Forward eval flags ────────────────────────────────────────────────────────

WHOSCORED_PRODUCTION_WIRE_ENABLED=false (default, NEVER change until forward eval passes)
    Guards production lambda injection. When false, WhoScored data is shadow-only —
    it is recorded and evaluated but does NOT influence the live prediction output.
    Set true only after FORWARD_VALID_WHOSCORED_CANDIDATE samples pass evaluation
    (log loss < production_current, Brier score improvement ≥ 1pp, n ≥ 50).

WHOSCORED_CANDIDATE_SHADOW_ENABLED=false (default, legacy diagnostic only)
    Controls the retired WhoScored-only diagnostic snapshot. Source-arbitration
    evaluation is provider-neutral and is now the normal shadow path; it
    records SofaScore modes when SofaScore is the actual source. Enable this
    flag only to explicitly run the old WhoScored experiment in legacy mode.

WS_BLEND_ALPHA=0.25 (default)
    Blend weight for WhoScored shots signal in candidate lambda:
      candidate_lambda = prod_lambda × ((1−α) + α × (ws_shots / league_avg_shots))
    α=0 → identical to production; α=1 → fully WhoScored-driven.
    Conservative default: 25% WhoScored influence. Adjust via env after eval validates signal.

Production wiring gate:
    TEAM_STATS_PROVIDER=whoscored activates the WhoScored canonical provider
    in dry-run mode; actual prediction_service.py plumbing not yet wired.
    Set explicitly once forward eval passes.
"""

import os

TEAM_STATS_PROVIDER: str = os.environ.get("TEAM_STATS_PROVIDER", "whoscored")
LEGACY_SOURCE_COMPARISON_ENABLED: bool = (
    os.environ.get("LEGACY_SOURCE_COMPARISON_ENABLED", "false").lower() == "true"
)

# ── Forward eval / production wire guards ─────────────────────────────────────
WHOSCORED_PRODUCTION_WIRE_ENABLED: bool = (
    os.environ.get("WHOSCORED_PRODUCTION_WIRE_ENABLED", "false").lower() == "true"
)
WHOSCORED_CANDIDATE_SHADOW_ENABLED: bool = (
    os.environ.get("WHOSCORED_CANDIDATE_SHADOW_ENABLED", "false").lower() == "true"
)
WS_BLEND_ALPHA: float = float(os.environ.get("WS_BLEND_ALPHA", "0.25"))

VALID_PROVIDERS = {"whoscored", "sofascore"}

if TEAM_STATS_PROVIDER not in VALID_PROVIDERS:
    raise ValueError(
        f"TEAM_STATS_PROVIDER={TEAM_STATS_PROVIDER!r} invalid; "
        f"must be one of {VALID_PROVIDERS}"
    )
