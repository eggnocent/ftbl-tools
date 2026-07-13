"""
Scrape WhoScored team stats untuk WC 2026 — semua scope (Overall/Home/Away).

JSON output: whoscored_wc2026_teams.json
Structure:
    {
        "scraped_at": "...",
        "sources": [...],
        "total_unique": N,
        "teams": {
            "Germany": {
                "Overall": { ...record... },
                "Home":    { ...record... },
                "Away":    { ...record... },
            },
            ...
        }
    }

Field naming conventions (per whoscored_team_stats.py):
    - Suffix _pm  = per match (rata-rata)
    - Suffix _total = season total
    - xg_diff_for  / xg_diff_against = WS xGDiff sign (goals − xG; positive = overperform)
    - goals_for_minus_xg_pm / goals_against_minus_xga_pm = same as above, per match

Run:
    venv/bin/python -u scrape_wc2026_ws.py

Priority order (per tim, best source menang):
    1. WC 2026 Groups A-D  (apps terbanyak seiring turnamen berjalan)
    2. WC Qual UEFA Groups (apps=8, paling reliable untuk tim UEFA)
    3. Copa America 2024   (CONMEBOL)
    4. AFCON 2025          (CAF)

Tim yang sudah ada di source prioritas lebih tinggi TIDAK di-overwrite oleh source lain.
Kecuali: tim WC Grp yang apps<3 akan di-overwrite oleh source dengan apps lebih banyak.
"""

from __future__ import annotations

import json
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger(__name__)

ROOT = Path(__file__).parent
OUTPUT = ROOT / "whoscored_wc2026_teams.json"

# ─── Source definitions ───────────────────────────────────────────────────────
# (label, stage_id, region_id, tournament_id, season_id, scopes)
# Overall untuk semua; Home/Away hanya di-replay kalau same HTTP session — sudah
# dihandle otomatis oleh whoscored_http.get_team_stats_full(scopes=(...)).
# Note: WC Grp Home/Away scope jarang bermakna (venue neutral) tapi tetap diambil
# untuk konsistensi. WC Qual UEFA Home/Away penting.

_SOURCES = [
    # AFCON 2025 (stage=23791, region=6, t=129, s=10148) → ARCHIVED, redirect livescores
    # Copa America 2024 (stage=22868, region=237, t=23, s=9764) → ARCHIVED, redirect livescores
    # WC Qual UEFA Groups (stage=24262, region=252, t=68, s=10555) → ARCHIVED, redirect livescores
    # Semua kompetisi di atas sudah selesai dan di-arsip WhoScored. Tidak bisa diakses.
    # priority=2: tertinggi — override semua
    # WC 2026: region=247, tournament=36, season=10498 (BUKAN 252/68/10888 yang lama → redirect)
    # Grp A-L: stage IDs 23753-23764 (semua valid per-verifikasi 2026-06-15)
    # Home/Away omitted → WC venue neutral, hanya Overall yang bermakna
    ("WC 2026 Grp A",  23753, 247, 36, 10498, ("Overall",)),
    ("WC 2026 Grp B",  23754, 247, 36, 10498, ("Overall",)),
    ("WC 2026 Grp C",  23755, 247, 36, 10498, ("Overall",)),
    ("WC 2026 Grp D",  23756, 247, 36, 10498, ("Overall",)),
    ("WC 2026 Grp E",  23757, 247, 36, 10498, ("Overall",)),
    ("WC 2026 Grp F",  23758, 247, 36, 10498, ("Overall",)),
    ("WC 2026 Grp G",  23759, 247, 36, 10498, ("Overall",)),
    ("WC 2026 Grp H",  23760, 247, 36, 10498, ("Overall",)),
    ("WC 2026 Grp I",  23761, 247, 36, 10498, ("Overall",)),
    ("WC 2026 Grp J",  23762, 247, 36, 10498, ("Overall",)),
    ("WC 2026 Grp K",  23763, 247, 36, 10498, ("Overall",)),
    ("WC 2026 Grp L",  23764, 247, 36, 10498, ("Overall",)),
]

# WC 2026 correct params (terverifikasi 2026-06-15)
_WC2026_REGION     = 247
_WC2026_TOURNAMENT = 36
_WC2026_SEASON     = 10498

# Minimum apps agar sumber WC Grp dianggap "valid enough" untuk override Qual
_WC_GRP_MIN_APPS = 2

# ESPN → WhoScored name aliases (untuk referensi frontend)
_ALIAS_ESPN_TO_WS: dict[str, str] = {
    "United States":       "USA",
    "Türkiye":             "Turkiye",
    "South Korea":         "Republic of Korea",
    "Bosnia-Herzegovina":  "Bosnia and Herzegovina",
    "IR Iran":             "Iran",
}


def _source_priority(label: str) -> int:
    """Higher = more preferred."""
    if label.startswith("WC 2026 Grp") or label == "WC 2026 Group Stage":
        return 3
    if "WC Qual UEFA" in label:
        return 2
    if "Copa America" in label:
        return 1
    return 0  # AFCON etc


def _better_than(new_rec: dict, existing_rec: dict) -> bool:
    """True jika new_rec sebaiknya menggantikan existing_rec."""
    new_pri  = _source_priority(new_rec.get("competition", ""))
    old_pri  = _source_priority(existing_rec.get("competition", ""))
    new_apps = new_rec.get("apps", 0) or 0
    old_apps = existing_rec.get("apps", 0) or 0

    if new_pri != old_pri:
        return new_pri > old_pri

    # Sama priority: lebih banyak apps menang
    # Khusus WC Grp: jangan override Qual kalau apps < _WC_GRP_MIN_APPS
    if new_rec.get("competition", "").startswith("WC 2026 Grp") and new_apps < _WC_GRP_MIN_APPS:
        return False

    return new_apps > old_apps


def _parse_stage_id_from_url(url: str) -> int | None:
    """Extract stage ID dari URL WhoScored: .../Stages/{id}/TeamStatistics"""
    import re
    m = re.search(r"/[Ss]tages?/(\d+)/", url)
    return int(m.group(1)) if m else None


def main() -> None:
    from backend.scraper.whoscored_team_stats import WhoScoredTeamStatsAdapter
    from backend.scraper.whoscored_http import (
        WhoScoredChallengeError, close_session, discover_team_stats_stage,
    )

    # {team_name: {scope: record}}
    teams: dict[str, dict[str, dict]] = {}
    sources_done: list[str] = []
    sources = list(_SOURCES)  # mutable copy

    # ── Auto-discover WC 2026 stage ID ────────────────────────────────────────
    logger.info("\n" + "="*60)
    logger.info(f"DISCOVERY: WC 2026 TeamStatistics stage ID")
    logger.info("="*60)
    try:
        wc_url = discover_team_stats_stage(
            region_id=_WC2026_REGION,
            tournament_id=_WC2026_TOURNAMENT,
            season_id=_WC2026_SEASON,
        )
        if wc_url:
            wc_stage_id = _parse_stage_id_from_url(wc_url)
            if wc_stage_id:
                logger.info(f"[DISCOVERY] WC 2026 stage_id={wc_stage_id} (from {wc_url})")
                sources.append((
                    "WC 2026 Group Stage",
                    wc_stage_id,
                    _WC2026_REGION,
                    _WC2026_TOURNAMENT,
                    _WC2026_SEASON,
                    ("Overall",),
                ))
            else:
                logger.warning(f"[DISCOVERY] Tidak bisa parse stage ID dari URL: {wc_url}")
        else:
            logger.warning("[DISCOVERY] WC 2026 TeamStatistics URL tidak ditemukan — lanjut tanpa WC 2026 Group Stage")
    except Exception as e:
        logger.error(f"[DISCOVERY] Error: {e}")

    for label, stage_id, region_id, tourn_id, season_id, scopes in sources:
        logger.info(f"\n{'='*60}")
        logger.info(f"SOURCE: {label}  stage={stage_id}  scopes={scopes}")
        logger.info("="*60)

        try:
            adapter = WhoScoredTeamStatsAdapter(
                stage_id=stage_id,
                region_id=region_id,
                tournament_id=tourn_id,
                season_id=season_id,
                competition=label,
                season="WC2026",
                scopes=scopes,
            )
            records = adapter.fetch(close_after=False)
        except WhoScoredChallengeError as e:
            logger.error(f"[{label}] WhoScored challenge — dilewati: {e}")
            continue
        except Exception as e:
            logger.error(f"[{label}] Error: {e}")
            import traceback; traceback.print_exc()
            continue

        n_new = n_update = 0
        for rec in records:
            name  = rec.get("team_name", "")
            scope = rec.get("scope", "Overall")

            if not name:
                continue

            if name not in teams:
                teams[name] = {}

            existing = teams[name].get(scope)
            if existing is None or _better_than(rec, existing):
                teams[name][scope] = rec
                if existing is None:
                    n_new += 1
                else:
                    n_update += 1

        sources_done.append(label)
        logger.info(
            f"[{label}] {len(records)} records → "
            f"+{n_new} new teams, {n_update} updated"
        )

        # Jeda antar source agar WhoScored tidak mendeteksi bot
        time.sleep(3)

    close_session()

    if not teams:
        logger.error(
            "ABORT: 0 teams berhasil di-scrape — tidak ada yang disimpan ke JSON. "
            "Cek koneksi WhoScored / cookies / stage_id."
        )
        return

    # ── Serialisasi ───────────────────────────────────────────────────────────
    output = {
        "scraped_at":     datetime.now(tz=timezone.utc).isoformat(),
        "sources":        sources_done,
        "total_unique":   len(teams),
        "format_version": 2,
        "teams":          teams,
    }

    # Backup existing JSON kalau ada dan tidak kosong
    if OUTPUT.exists():
        try:
            existing = json.loads(OUTPUT.read_text())
            n_existing = len(existing.get("teams", {}))
            if n_existing > 0:
                backup = OUTPUT.with_suffix(".backup.json")
                backup.write_text(OUTPUT.read_text())
                logger.info(f"Backup {n_existing} teams → {backup.name}")
        except Exception:
            pass

    with OUTPUT.open("w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    logger.info(f"\nSaved {len(teams)} teams → {OUTPUT}")

    # ── Audit output ─────────────────────────────────────────────────────────
    _audit(output)


def _audit(data: dict) -> None:
    teams  = data["teams"]
    n      = len(teams)
    SCOPES = ("Overall", "Home", "Away")

    # ── per-scope: how many teams have each scope ─────────────────────────────
    scope_cnt: dict[str, int] = {s: 0 for s in SCOPES}
    for scope_dict in teams.values():
        for s in SCOPES:
            if s in scope_dict:
                scope_cnt[s] += 1

    # ── per-tab per-scope: how many records have the sentinel field non-null ──
    # One sentinel per tab (non-null = tab data present for that record)
    _TAB_SENTINEL: dict[str, str] = {
        "Summary":    "goals_pm",
        "Defensive":  "shots_conceded_pm",
        "Offensive":  "shots_on_target_pm",
        "xG For":     "xg_pm",
        "xG Against": "xga_pm",
    }
    tab_counts: dict[str, dict[str, int]] = {
        tab: {s: 0 for s in SCOPES} for tab in _TAB_SENTINEL
    }
    for scope_dict in teams.values():
        for scope, rec in scope_dict.items():
            if scope not in SCOPES:
                continue
            for tab, sentinel in _TAB_SENTINEL.items():
                if rec.get(sentinel) is not None:
                    tab_counts[tab][scope] += 1

    # ── metadata checks on a sample Overall record ────────────────────────────
    sample_rec: dict = {}
    for scope_dict in teams.values():
        if "Overall" in scope_dict:
            sample_rec = scope_dict["Overall"]
            break

    field_naming_ok = all(
        f in sample_rec
        for f in ["shots_for_total", "shots_against_total",
                  "goals_excl_own_total", "goals_conceded_total",
                  "xg_per_shot_for", "xga_per_shot_against",
                  "xg_diff_for", "xg_diff_against",
                  "goals_for_minus_xg_pm", "goals_against_minus_xga_pm"]
    )
    old_names_gone = not any(
        f in sample_rec
        for f in ["total_shots_for", "total_shots_against",
                  "goals_excl_own", "goals_conceded_xa",
                  "xg_per_shot", "xga_per_shot",
                  "xg_diff", "xga_diff", "xg_diff_pm",
                  "xg_tp_pm", "xg_tp_total", "parse_success"]
    )

    # sign check: xg_diff_for must equal goals_excl_own_total - xg_total
    sign_ok = True
    for scope_dict in teams.values():
        rec = scope_dict.get("Overall", {})
        gf  = rec.get("goals_excl_own_total")
        xgf = rec.get("xg_total")
        df  = rec.get("xg_diff_for")
        if gf is not None and xgf is not None and df is not None:
            if abs((gf - xgf) - df) > 0.01:
                sign_ok = False
                break
        gc  = rec.get("goals_conceded_total")
        xga = rec.get("xga_total")
        da  = rec.get("xg_diff_against")
        if gc is not None and xga is not None and da is not None:
            if abs((gc - xga) - da) > 0.01:
                sign_ok = False
                break

    # N/A-as-0 check: look for 0.0 where xg_pm should never plausibly be 0
    # (real 0 xG is rare but possible for 1-match samples; flag for manual check)
    zero_xg = [
        name for name, sd in teams.items()
        if (sd.get("Overall") or {}).get("xg_pm") == 0.0
    ]

    vapm_ok  = bool(sample_rec.get("valid_apps_per_metric"))
    src_ok   = sample_rec.get("source") == "whoscored"
    sat_ok   = bool(sample_rec.get("scraped_at"))
    fmt_ok   = data.get("format_version", 1) >= 2

    # ── print ─────────────────────────────────────────────────────────────────
    W = 72
    print(f"\n{'═'*W}")
    print(f"  WhoScored WC2026 AUDIT — {n} unique teams  |  format_version={data.get('format_version','?')}")
    print(f"{'═'*W}")

    # Tab coverage table
    hdr = f"{'Tab':<14} | {'Overall':>8} | {'Home':>8} | {'Away':>8} | sentinel field"
    sep = f"{'─'*14}-+-{'─'*8}-+-{'─'*8}-+-{'─'*8}-+-{'─'*20}"
    print(hdr)
    print(sep)
    for tab, sentinel in _TAB_SENTINEL.items():
        ov = tab_counts[tab]["Overall"]
        hm = tab_counts[tab]["Home"]
        aw = tab_counts[tab]["Away"]
        print(f"{tab:<14} | {ov:>4}/{n:<4}| {hm:>4}/{n:<4}| {aw:>4}/{n:<4}| {sentinel}")

    print(f"\nScope record counts: Overall={scope_cnt['Overall']}  Home={scope_cnt['Home']}  Away={scope_cnt['Away']}")

    # Metadata validation
    print(f"\n{'─'*W}")
    print("METADATA & FIELD VALIDATION")
    print(f"{'─'*W}")
    checks = [
        ("format_version >= 2",           fmt_ok),
        ("source = 'whoscored'",           src_ok),
        ("scraped_at present",             sat_ok),
        ("valid_apps_per_metric non-empty",vapm_ok),
        ("new field names (_total/_pm)",   field_naming_ok),
        ("old field names removed",        old_names_gone),
        ("xg_diff_for / xg_diff_against sign OK (goals−xG)", sign_ok),
    ]
    for label, ok in checks:
        print(f"  {'OK  ' if ok else 'FAIL'} {label}")

    if zero_xg:
        print(f"\n  NOTE: {len(zero_xg)} teams with xg_pm=0.0 (may be legitimate 1-match samples):")
        for t in zero_xg[:5]:
            apps = (teams[t].get("Overall") or {}).get("apps", "?")
            comp = (teams[t].get("Overall") or {}).get("competition", "?")
            print(f"       {t}: apps={apps}, competition={comp}")
    else:
        print("  OK   no suspicious xg_pm=0.0 values")

    print(f"{'═'*W}\n")


if __name__ == "__main__":
    main()
