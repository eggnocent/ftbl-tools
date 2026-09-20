"""Refresh hasil pertandingan BASI: match yang tanggalnya lewat tapi masih `scheduled`.

Tidak ada scheduler yang me-refresh ESPN, jadi lubang ini kambuh terus. Per
2026-07-29 ada 172 baris seperti itu — terbesar FIFA Friendlies (68 laga NT
28 Mar–1 Apr), yang berarti `dc_ratings_nt` selama ini fit di data bolong.

YANG TIDAK PERNAH DISENTUH TOOL INI:
  * INSERT baris `matches` baru — tool hanya meng-UPDATE baris stale yang sudah
    dihitung di muka, jadi duplikat mustahil secara struktural dan re-run selalu
    aman. Event ESPN yang tak ada di DB hanya DILAPORKAN.
  * kolom `league`, nama tim, canonical id, `match_date` — hanya `status`,
    `home_score`, `away_score` yang ditulis.
  * status apa pun selain "finished" — postponed/abandoned dilaporkan, tak ditandai.

Dry-run adalah DEFAULT (konvensi `recompute_value_bets.py`); `--apply` untuk menulis.

Jalankan dari root repo (DATABASE_URL relatif):
    venv/bin/python -m backend.tools.refresh_stale_results
    venv/bin/python -m backend.tools.refresh_stale_results --apply

Dua jebakan yang ditangani (jangan dihapus tanpa membaca ini):
  1. `FIFA Friendlies` & `UEFA WC Qualifiers` TIDAK ada di `LEAGUES` — hanya di
     `NT_COMPETITIONS`. Endpoint `/scrape/espn/backfill` guard-nya
     `league in ESPN_LEAGUES` lalu JATUH ke iterasi 161 liga saat nama tak
     ketemu. Tool ini memanggil `scrape_past_results` langsung, yang sudah
     menangani kedua dict.
  2. `LEAGUES` punya alias duplikat ke slug sama (`mex.1` = "Liga MX" /
     "Mexican Liga BBVA MX", dst) dan `_parse_event` menstempel `"league"` dari
     argumen PEMANGGIL. Tool selalu memakai label `Match.league` persis dari DB.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Sequence

from backend.scraper.espn import (
    LEAGUES,
    NT_COMPETITIONS,
    _LEAGUE_CANONICAL,
    _WIB,
    scrape_past_results,
)


# Dulu ESPN mem-bucket `?dates=` per US Eastern sementara `match_date` disimpan
# WIB-naive → window mentah under-shoot sehari (terbukti: mex.1 20260722-20260729
# → 7 event, 20260721-… → 9). Sejak `scrape_past_results` menyaring window-nya
# sendiri di WIB (lihat `_scoreboard_events`), skew ET itu hilang — pad 2 hari
# tinggal margin slop reschedule, dan nilainya sengaja tidak diturunkan tanpa
# bukti baru.
DEFAULT_PAD_DAYS = 2
DEFAULT_MAX_DAYS = 240

ROW_UPDATED = "UPDATED_FINISHED"
ROW_NO_SCORE = "FINISHED_NO_SCORE"
ROW_NO_RESULT = "ESPN_NO_RESULT"
ROW_LINKED = "LINKED_BY_TEAMS"
ROW_COLLISION = "SKIPPED_ID_COLLISION"

LEAGUE_OK = "OK"
LEAGUE_NO_SLUG = "LEAGUE_NO_SLUG"
LEAGUE_EMPTY = "LEAGUE_EMPTY"


def _slug_for(league: str) -> str | None:
    return LEAGUES.get(league) or NT_COMPETITIONS.get(league)


def _canonical_label(league: str) -> str:
    """`_parse_event` meng-kanonikalisasi label sebelum menstempel `"league"`."""
    return _LEAGUE_CANONICAL.get(league, league)


def _wib_midnight_today() -> datetime:
    now = datetime.now(_WIB)
    return now.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)


def _days_back_for(oldest: datetime, cutoff: datetime, pad_days: int, max_days: int) -> int:
    raw = (cutoff.date() - oldest.date()).days + pad_days
    return min(max(raw, pad_days), max_days)


def run(
    *,
    db: Any,
    fetch: Callable[[str, int], Sequence[dict]] = None,
    apply: bool = False,
    leagues: Sequence[str] | None = None,
    pad_days: int = DEFAULT_PAD_DAYS,
    max_days: int = DEFAULT_MAX_DAYS,
    link_by_teams: bool = False,
    probe_upcoming: bool = False,
    check_accuracy: bool = True,
) -> dict[str, Any]:
    """Kumpulkan baris stale, ambil hasil dari ESPN, laporkan (dan opsional tulis).

    `fetch(league, days_back) -> list[dict]` di-inject supaya test tak butuh jaringan.
    """
    from backend.models.database import Match

    if fetch is None:
        fetch = scrape_past_results

    cutoff = _wib_midnight_today()
    query = (
        db.query(Match)
        .filter(
            Match.status != "finished",
            Match.match_date.isnot(None),
            Match.match_date < cutoff,
        )
        .order_by(Match.league, Match.match_date)
    )
    if leagues:
        query = query.filter(Match.league.in_(list(leagues)))
    stale_rows = query.all()

    by_league: dict[str, list[Any]] = defaultdict(list)
    for row in stale_rows:
        by_league[row.league or ""].append(row)

    plan: list[tuple[Any, dict]] = []
    row_reports: list[dict[str, Any]] = []
    league_reports: list[dict[str, Any]] = []

    for league in sorted(by_league):
        rows = by_league[league]
        slug = _slug_for(league)
        oldest = min(r.match_date for r in rows)
        entry: dict[str, Any] = {
            "league": league,
            "slug": slug,
            "stale": len(rows),
            "oldest": oldest.isoformat(),
            "days_back": None,
            "espn_events": 0,
            "matched": 0,
            "would_update": 0,
            "no_result": 0,
            "no_score": 0,
            "not_in_db": 0,
            "status": LEAGUE_OK,
        }
        if not slug:
            # Nyaring, bukan diam: scrape_past_results mengembalikan [] baik untuk
            # liga tak dikenal MAUPUN error jaringan — bedakan sebelum memanggil.
            entry["status"] = LEAGUE_NO_SLUG
            entry["no_result"] = len(rows)
            for r in rows:
                row_reports.append(_row_report(r, ROW_NO_RESULT, "liga tak punya slug ESPN"))
            league_reports.append(entry)
            continue

        days_back = _days_back_for(oldest, cutoff, pad_days, max_days)
        entry["days_back"] = days_back
        fetched = list(fetch(league, days_back) or [])
        entry["espn_events"] = len(fetched)
        if not fetched:
            entry["status"] = LEAGUE_EMPTY
            entry["no_result"] = len(rows)
            for r in rows:
                row_reports.append(
                    _row_report(r, ROW_NO_RESULT, "ESPN mengembalikan 0 event untuk window ini")
                )
            league_reports.append(entry)
            continue

        stale_by_id = {r.sofascore_id: r for r in rows if r.sofascore_id}
        resolved: set[int] = set()
        canon = _canonical_label(league)

        for f in fetched:
            row = stale_by_id.get(f.get("espn_id"))
            if row is None:
                if link_by_teams:
                    row = _match_by_teams(rows, f, canon, resolved)
                    if row is not None:
                        taken = (
                            db.query(Match.id)
                            .filter(Match.sofascore_id == f["espn_id"])
                            .first()
                        )
                        if taken is not None:
                            # `matches.sofascore_id` UNIQUE — kolisi akan me-rollback
                            # SELURUH batch di commit. Tolak baris ini, bukan batch.
                            resolved.add(row.id)
                            entry["no_result"] += 1
                            row_reports.append(
                                _row_report(row, ROW_COLLISION,
                                            f"espn_id {f['espn_id']} sudah dipakai baris lain")
                            )
                            continue
                if row is None:
                    entry["not_in_db"] += 1
                    continue

            if row.id in resolved:
                continue
            if row.status == "finished":          # defensif — tak boleh terjadi
                continue
            if f.get("home_score") is None or f.get("away_score") is None:
                resolved.add(row.id)
                entry["no_score"] += 1
                row_reports.append(
                    _row_report(row, ROW_NO_SCORE, "ESPN bilang finished tapi skor NULL")
                )
                continue

            resolved.add(row.id)
            entry["matched"] += 1
            entry["would_update"] += 1
            code = ROW_UPDATED if row.sofascore_id == f.get("espn_id") else ROW_LINKED
            row_reports.append(
                _row_report(row, code, f"{f['home_score']}-{f['away_score']}", fetched=f)
            )
            plan.append((row, f))

        for r in rows:
            if r.id not in resolved:
                entry["no_result"] += 1
                row_reports.append(_row_report(r, ROW_NO_RESULT, "tak ada di hasil ESPN"))
        league_reports.append(entry)

    if probe_upcoming:
        _probe_postponed(row_reports, league_reports, leagues=leagues)

    predictions_affected = _count_affected_predictions(db, [row for row, _ in plan])

    applied = 0
    accuracy = None
    if apply and plan:
        try:
            for row, f in plan:
                row.status = "finished"
                row.home_score = f["home_score"]
                row.away_score = f["away_score"]
                if row.sofascore_id != f["espn_id"]:
                    row.sofascore_id = f["espn_id"]
                applied += 1
            db.commit()
        except Exception:
            db.rollback()
            raise
        if check_accuracy:
            accuracy = _run_check_accuracy(db)

    return {
        "cutoff_wib": cutoff.isoformat(),
        "pad_days": pad_days,
        "max_days": max_days,
        "link_by_teams": link_by_teams,
        "applied": bool(apply),
        "stale_total": len(stale_rows),
        "would_update": sum(e["would_update"] for e in league_reports),
        "updated": applied,
        "still_unresolved": sum(e["no_result"] + e["no_score"] for e in league_reports),
        "predictions_affected": predictions_affected,
        "leagues": league_reports,
        "rows": row_reports,
        "accuracy": accuracy,
    }


def _row_report(row: Any, code: str, note: str, fetched: dict | None = None) -> dict[str, Any]:
    out = {
        "match_id": row.id,
        "league": row.league,
        "espn_id": row.sofascore_id,
        "match_date": row.match_date.isoformat() if row.match_date else None,
        "home_team": row.home_team,
        "away_team": row.away_team,
        "code": code,
        "note": note,
    }
    if fetched is not None:
        out["home_score"] = fetched.get("home_score")
        out["away_score"] = fetched.get("away_score")
    return out


def _match_by_teams(rows: Sequence[Any], f: dict, canon_label: str, resolved: set[int]):
    for r in rows:
        if r.id in resolved:
            continue
        if (
            r.home_team == f.get("home_team")
            and r.away_team == f.get("away_team")
            and _canonical_label(r.league or "") == canon_label
            and r.match_date == f.get("match_date")
        ):
            return r
    return None


def _probe_postponed(row_reports, league_reports, *, leagues=None) -> None:
    """Report-only: pisahkan POSTPONED dari 'id tak dikenal ESPN'.

    `scrape_past_results` hanya melihat ke belakang + memfilter `finished`, jadi
    match yang dijadwalkan ULANG ke depan tak akan pernah muncul di sana dan akan
    kambuh di setiap run. Menulis `match_date` baru SENGAJA di luar cakupan v1 —
    itu mengubah semantik point-in-time untuk prediksi dan window form.
    """
    from backend.scraper.espn import scrape_fixtures

    unresolved = [r for r in row_reports if r["code"] == ROW_NO_RESULT and r["espn_id"]]
    if not unresolved:
        return
    wanted = {e["league"] for e in league_reports if e["no_result"]}
    for league in sorted(wanted):
        if leagues and league not in leagues:
            continue
        if not _slug_for(league):
            continue
        try:
            upcoming = scrape_fixtures(league, days_ahead=45) or []
        except Exception:
            continue
        by_id = {u.get("espn_id"): u for u in upcoming}
        for r in unresolved:
            if r["league"] != league:
                continue
            hit = by_id.get(r["espn_id"])
            if hit:
                r["code"] = "POSTPONED"
                new_date = hit.get("match_date")
                r["note"] = f"ESPN menjadwalkan ulang ke {new_date}"


def _count_affected_predictions(db: Any, rows: Sequence[Any]) -> dict[str, int]:
    from backend.models.database import Prediction

    if not rows:
        return {"matches": 0, "predictions": 0}
    ids = [r.id for r in rows]
    n = db.query(Prediction).filter(Prediction.match_id.in_(ids)).count()
    n_matches = (
        db.query(Prediction.match_id)
        .filter(Prediction.match_id.in_(ids))
        .distinct()
        .count()
    )
    return {"matches": n_matches, "predictions": n}


def _run_check_accuracy(db: Any) -> dict[str, Any] | None:
    # Lazy — import modul ini menarik llm_service.
    try:
        from backend.services.prediction_service import PredictionService

        return PredictionService(db).check_accuracy()
    except Exception as exc:  # pragma: no cover - non-fatal
        return {"error": f"{type(exc).__name__}: {exc}"}


def _print_summary(report: dict[str, Any]) -> None:
    mode = "APPLY" if report["applied"] else "DRY RUN (tidak ada tulisan ke DB)"
    print(f"\nSTALE RESULTS REFRESH — {mode}")
    print(
        f"cutoff (WIB) {report['cutoff_wib'][:16]}   pad={report['pad_days']}d  "
        f"max-days={report['max_days']}   link-by-teams="
        f"{'ON' if report['link_by_teams'] else 'OFF'}\n"
    )
    head = (
        f"{'league':30}{'slug':16}{'stale':>6}{'days':>6}{'events':>8}"
        f"{'update':>8}{'no_res':>8}{'no_scr':>8}{'not_db':>8}  status"
    )
    print(head)
    print("-" * len(head))
    for e in report["leagues"]:
        print(
            f"{(e['league'] or '')[:29]:30}{(e['slug'] or '-')[:15]:16}{e['stale']:>6}"
            f"{(e['days_back'] if e['days_back'] is not None else '-')!s:>6}"
            f"{e['espn_events']:>8}{e['would_update']:>8}{e['no_result']:>8}"
            f"{e['no_score']:>8}{e['not_in_db']:>8}  "
            f"{'' if e['status'] == LEAGUE_OK else '[' + e['status'] + ']'}"
        )
    print(
        f"\nTOTAL stale={report['stale_total']}  would_update={report['would_update']}  "
        f"belum terpecahkan={report['still_unresolved']}"
    )

    sample = [r for r in report["rows"] if r["code"] in (ROW_UPDATED, ROW_LINKED)][:20]
    if sample:
        print("\nSampel perubahan (maks 20):")
        for r in sample:
            print(
                f"  id={r['match_id']} espn={r['espn_id']} {(r['match_date'] or '')[:10]} "
                f"{r['home_team']} vs {r['away_team']}  scheduled → finished "
                f"{r.get('home_score')}-{r.get('away_score')}"
            )

    unresolved = defaultdict(int)
    for r in report["rows"]:
        if r["code"] not in (ROW_UPDATED, ROW_LINKED):
            unresolved[r["code"]] += 1
    if unresolved:
        print("\nBelum terpecahkan — per alasan:")
        for code, n in sorted(unresolved.items(), key=lambda kv: -kv[1]):
            print(f"  {code:22} {n}")
        if unresolved.get(ROW_NO_RESULT):
            print("  → jalankan --probe-upcoming untuk memisahkan POSTPONED vs id non-ESPN")

    pa = report["predictions_affected"]
    print(
        f"\nAccuracyLog: {pa['matches']} match ber-prediksi, {pa['predictions']} baris "
        f"prediction → maksimum {pa['predictions']} log baru saat --apply."
    )
    if not report["applied"]:
        print("\nBACKUP DULU (WAL — `cp` TIDAK cukup menyalin football.db-wal):")
        print("  sqlite3 football.db \".backup 'backups/football-$(date +%F-%H%M).db'\"")
        print("Terapkan:")
        print("  venv/bin/python -m backend.tools.refresh_stale_results --apply")
    else:
        print(f"\nBaris ter-update: {report['updated']}")
        if report.get("accuracy"):
            print(f"check_accuracy: {report['accuracy']}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Refresh hasil match basi dari ESPN (dry-run default)."
    )
    parser.add_argument("--apply", action="store_true", help="tulis ke DB (default: dry-run)")
    parser.add_argument("--league", action="append", dest="leagues",
                        help="batasi ke label liga persis seperti di DB (boleh diulang)")
    parser.add_argument("--pad-days", type=int, default=DEFAULT_PAD_DAYS)
    parser.add_argument("--max-days", type=int, default=DEFAULT_MAX_DAYS)
    parser.add_argument("--link-by-teams", action="store_true",
                        help="fallback cocokkan nama+tanggal; MENULIS ULANG sofascore_id")
    parser.add_argument("--probe-upcoming", action="store_true",
                        help="report-only: tandai baris yang ESPN jadwalkan ulang")
    parser.add_argument("--no-check-accuracy", action="store_true")
    parser.add_argument("--output-json", type=str, default=None)
    parser.add_argument("--fail-on-unresolved", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()

    from backend.models.database import SessionLocal

    db = SessionLocal()
    try:
        report = run(
            db=db,
            apply=args.apply,
            leagues=args.leagues,
            pad_days=args.pad_days,
            max_days=args.max_days,
            link_by_teams=args.link_by_teams,
            probe_upcoming=args.probe_upcoming,
            check_accuracy=not args.no_check_accuracy,
        )
    finally:
        db.close()

    if args.output_json:
        Path(args.output_json).write_text(json.dumps(report, indent=2, ensure_ascii=False))
        if not args.quiet:
            print(f"→ {args.output_json}")
    if not args.quiet:
        _print_summary(report)

    if args.fail_on_unresolved and report["still_unresolved"]:
        sys.exit(2)


if __name__ == "__main__":
    main()
