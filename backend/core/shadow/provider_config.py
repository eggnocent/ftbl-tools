"""
Team stats provider configuration.

TEAM_STATS_PROVIDER=whoscored   (default)   WhoScored Detailed is primary
TEAM_STATS_PROVIDER=sofascore               Legacy only — not recommended

LEGACY_SOURCE_COMPARISON_ENABLED=false (default)
    Shadow comparison skips sc_* lookup; runs internal sanity audit instead.
    Set to true only if sc_* data already present in DB AND you want the optional
    delta/correlation check. Never scrape Sofascore just to enable comparison.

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

VALID_PROVIDERS = {"whoscored", "sofascore"}

if TEAM_STATS_PROVIDER not in VALID_PROVIDERS:
    raise ValueError(
        f"TEAM_STATS_PROVIDER={TEAM_STATS_PROVIDER!r} invalid; "
        f"must be one of {VALID_PROVIDERS}"
    )
