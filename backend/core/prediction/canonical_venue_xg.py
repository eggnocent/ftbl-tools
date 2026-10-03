"""Fallback venue-split xG/xGA dari lapisan kanonik (`team_stat_values`).

Dipakai jalur baca λ saat `xg_home_pm`/`xg_away_pm` masih kosong (mis. liga yang
tak lewat WhoScored Tier-A) — supaya λ bisa memakai split venue musim berjalan
alih-alih fallback netral/placeholder. Baca-saja.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from backend.models.database import TeamStatSnapshot, TeamStatValue

# metric_key kanonik → kunci λ
_METRIC_TO_LAMBDA = {
    "xg_for_home_pm": "xg_home_pm",
    "xg_for_away_pm": "xg_away_pm",
    "xga_home_pm": "xga_home_pm",
    "xga_away_pm": "xga_away_pm",
}


def canonical_venue_xg(
    db: Session, *, canonical_team_id: int | None,
    competition_name: str | None, season_key: str | None,
) -> dict[str, float] | None:
    """Split venue musim berjalan dari kanonik; `None` bila tak lengkap.

    Keempat kunci venue harus ada (diambil snapshot terbaru per metrik) supaya
    jalur λ tak menerima pasangan timpang.
    """
    if canonical_team_id is None or not competition_name or not season_key:
        return None
    snaps = (
        db.query(TeamStatSnapshot)
        .filter(
            TeamStatSnapshot.canonical_team_id == canonical_team_id,
            TeamStatSnapshot.competition_name == competition_name,
            TeamStatSnapshot.season_key == season_key,
        )
        .all()
    )
    if not snaps:
        return None
    by_id = {s.id: s for s in snaps}
    values = (
        db.query(TeamStatValue)
        .filter(
            TeamStatValue.snapshot_id.in_(list(by_id)),
            TeamStatValue.metric_key.in_(list(_METRIC_TO_LAMBDA)),
        )
        .all()
    )
    latest: dict[str, tuple] = {}
    for value in values:
        snap = by_id.get(value.snapshot_id)
        ts = getattr(snap, "available_at", None) or getattr(snap, "scraped_at", None)
        current = latest.get(value.metric_key)
        if current is None or (ts is not None and (current[0] is None or ts > current[0])):
            latest[value.metric_key] = (ts, value.value)
    out: dict[str, float] = {}
    for metric_key, lambda_key in _METRIC_TO_LAMBDA.items():
        if metric_key not in latest or latest[metric_key][1] is None:
            return None
        out[lambda_key] = float(latest[metric_key][1])
    return out
