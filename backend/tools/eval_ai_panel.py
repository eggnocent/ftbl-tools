"""Evaluasi saran Panel Analisis AI vs hasil aktual — berpasangan dengan best_bet pipeline.

Panel ini permukaan rekomendasi yang sampai HARI INI tak punya rekam jejak terukur:
tak ada apa pun di jalur akurasi yang mencatat "panel merekomendasikan X". Tool ini
menutup lubang itu.

DUA ATURAN YANG MENENTUKAN ANGKANYA — baca sebelum mengutip hasilnya:

  1. LEAK GUARD. Hanya snapshot ber-`generated_at < kickoff_at` yang dihitung.
     Panel di-generate saat user membuka halaman match, yang bisa terjadi SETELAH
     kickoff; baris seperti itu tahu hasilnya. Terukur di korpus lama: 37 dari 46
     saran ber-match-selesai dibuat pasca-kickoff. Rasio bocor-vs-bersih ikut
     dilaporkan supaya tak tersembunyi.

  2. EVALUATOR PRODUKSI. Kebenaran pick dinilai `PredictionService._evaluate_prediction`
     — evaluator yang SAMA dengan AccuracyLog, lewat baris `Prediction` TRANSIEN
     (tak pernah di-add ke session). Menulis evaluator kedua akan melahirkan
     divergensi konvensi (half-win AH, EU 3-way seri=kalah) persis seperti yang
     terjadi pada `backtest_wc26_full.py` (bug B4, audit EU garis 0).
     Push/half (`None`) = TIDAK DAPAT DIEVALUASI → dikeluarkan dari penyebut,
     bukan dihitung kalah.

Perbandingan berpasangan: pada match yang SAMA, panel vs `bb_market/bb_selection`
yang tercatat di snapshot itu juga. Membandingkan di himpunan match berbeda akan
mengukur pemilihan match, bukan kualitas pilihan.

Jalankan dari root repo:
    venv/bin/python -m backend.tools.eval_ai_panel
    venv/bin/python -m backend.tools.eval_ai_panel --include-legacy-cache --output-json p.json
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

SOURCE_SNAPSHOT = "snapshot"
SOURCE_LEGACY = "legacy_cache"


def _as_dt(value: Any) -> "datetime | None":
    """Normalisasi ke datetime NAIVE.

    JANGAN bandingkan timestamp ini sebagai string: `str(datetime)` memakai spasi
    sementara `.isoformat()` memakai "T", dan 'T' > ' ' secara leksikal — jadi
    saran pra-kickoff dari blob legacy akan ter-buang sebagai "bocor" tanpa suara.
    """
    from datetime import datetime as _dt

    if value is None:
        return None
    if isinstance(value, _dt):
        return value.replace(tzinfo=None)
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = _dt.fromisoformat(text)
    except ValueError:
        try:
            parsed = _dt.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    return parsed.replace(tzinfo=None)


def _transient_prediction(market_type: str, selection: str):
    """Baris Prediction TRANSIEN — tak pernah di-add ke session."""
    from backend.models.database import Prediction

    return Prediction(prediction_type=market_type, prediction_value=selection)


def _evaluate(svc, match, market_type: str | None, selection: str | None) -> bool | None:
    if not market_type or not selection:
        return None
    try:
        return svc._evaluate_prediction(match, _transient_prediction(market_type, selection))
    except Exception:
        return None


def _legacy_rows(db) -> list[dict[str, Any]]:
    """Saran dari blob `Match.ai_analysis` (SURVIVOR-BIASED — hanya generasi terakhir).

    Disediakan supaya korpus pra-snapshot tak terbuang, tapi WAJIB dilabeli: blob
    ini ditimpa tiap regenerasi, jadi yang tersisa bukan sampel acak dari saran
    yang pernah dibuat.
    """
    from backend.models.database import Match

    out = []
    for m in db.query(Match).filter(Match.ai_analysis.isnot(None)).all():
        try:
            d = json.loads(m.ai_analysis)
        except Exception:
            continue
        sug = d.get("suggestion") or {}
        gen = d.get("generated_at")
        out.append({
            "source": SOURCE_LEGACY,
            "match_id": m.id,
            "generated_at": str(gen)[:19] if gen else None,
            "kickoff_at": str(m.match_date)[:19] if m.match_date else None,
            # Kunci payload = "market"/"selection" (lihat ai_analysis_service);
            # salah kunci gagal SENYAP sebagai "tak ada saran".
            "market_type": sug.get("market"),
            "selection": sug.get("selection"),
            "odds": sug.get("odds"),
            "edge_pp": sug.get("edge_pp"),
            "edge_source": sug.get("edge_source"),
            "auto_selected": bool(sug.get("auto_selected")),
            "no_value": bool(sug.get("no_value")),
            "bb_market": None,
            "bb_selection": None,
            "is_nt": bool(d.get("is_nt")),
        })
    return out


def _snapshot_rows(db) -> list[dict[str, Any]]:
    from backend.models.database import AiPanelSuggestionSnapshot as Snap

    out = []
    for s in db.query(Snap).order_by(Snap.match_id, Snap.generated_at).all():
        out.append({
            "source": SOURCE_SNAPSHOT,
            "snapshot_id": s.id,
            "match_id": s.match_id,
            "generated_at": str(s.generated_at)[:19] if s.generated_at else None,
            "kickoff_at": str(s.kickoff_at)[:19] if s.kickoff_at else None,
            "market_type": s.market_type,
            "selection": s.selection,
            "odds": s.odds,
            "edge_pp": s.edge_pp,
            "edge_source": s.edge_source,
            "auto_selected": bool(s.auto_selected),
            "no_value": bool(s.no_value),
            "bb_market": s.bb_market,
            "bb_selection": s.bb_selection,
            "is_nt": bool(s.is_nt),
        })
    return out


def run(*, db, include_legacy: bool = False, nt_only: bool = False,
        exclude_nt: bool = False) -> dict[str, Any]:
    from backend.models.database import Match
    from backend.services.prediction_service import PredictionService

    rows = _snapshot_rows(db)
    if include_legacy:
        seen = {(r["match_id"], r["generated_at"]) for r in rows}
        rows += [r for r in _legacy_rows(db)
                 if (r["match_id"], r["generated_at"]) not in seen]

    svc = PredictionService(db)
    matches = {m.id: m for m in db.query(Match).all()} if rows else {}

    skipped = Counter()
    evaluated: list[dict[str, Any]] = []

    for r in rows:
        if nt_only and not r["is_nt"]:
            skipped["FILTERED_NT_ONLY"] += 1
            continue
        if exclude_nt and r["is_nt"]:
            skipped["FILTERED_EXCLUDE_NT"] += 1
            continue
        m = matches.get(r["match_id"])
        if m is None:
            skipped["MATCH_MISSING"] += 1
            continue
        if m.status != "finished" or m.home_score is None or m.away_score is None:
            skipped["MATCH_NOT_FINISHED"] += 1
            continue
        _gen, _ko = _as_dt(r["generated_at"]), _as_dt(r["kickoff_at"])
        if _gen is None or _ko is None:
            skipped["NO_TIMESTAMP"] += 1
            continue
        if _gen >= _ko:
            skipped["LEAKED_POST_KICKOFF"] += 1
            continue
        if not r["market_type"]:
            skipped["NO_SUGGESTION"] += 1
            continue

        panel_ok = _evaluate(svc, m, r["market_type"], r["selection"])
        bb_ok = _evaluate(svc, m, r["bb_market"], r["bb_selection"])
        evaluated.append({
            **r,
            "score": f"{m.home_score}-{m.away_score}",
            "league": m.league,
            "panel_correct": panel_ok,
            "bb_correct": bb_ok,
            "same_pick": bool(
                r["bb_market"] and r["market_type"] == r["bb_market"]
                and (r["selection"] or "") == (r["bb_selection"] or "")
            ),
        })

    return {
        "rows_considered": len(rows),
        "evaluated": len(evaluated),
        "skipped": dict(skipped),
        "panel": _rate(evaluated, "panel_correct"),
        "best_bet_paired": _rate([e for e in evaluated if e["bb_market"]], "bb_correct"),
        "by_market": _by_market(evaluated),
        "by_edge_source": _by_key(evaluated, "edge_source"),
        "auto_selected": _rate([e for e in evaluated if e["auto_selected"]], "panel_correct"),
        "llm_selected": _rate([e for e in evaluated if not e["auto_selected"]], "panel_correct"),
        "no_value_flagged": _rate([e for e in evaluated if e["no_value"]], "panel_correct"),
        "head_to_head": _head_to_head(evaluated),
        "details": evaluated,
    }


def _rate(rows: list[dict], key: str) -> dict[str, Any]:
    """Push/half (`None`) dikeluarkan dari penyebut — bukan dihitung kalah."""
    usable = [r for r in rows if r.get(key) is not None]
    wins = sum(1 for r in usable if r[key])
    return {
        "n": len(usable),
        "n_unevaluable": len(rows) - len(usable),
        "correct": wins,
        "hit_rate": round(wins / len(usable), 3) if usable else None,
    }


def _by_market(rows: list[dict]) -> dict[str, Any]:
    buckets = defaultdict(list)
    for r in rows:
        buckets[r["market_type"]].append(r)
    return {k: _rate(v, "panel_correct") for k, v in sorted(buckets.items())}


def _by_key(rows: list[dict], key: str) -> dict[str, Any]:
    buckets = defaultdict(list)
    for r in rows:
        buckets[str(r.get(key))].append(r)
    return {k: _rate(v, "panel_correct") for k, v in sorted(buckets.items())}


def _head_to_head(rows: list[dict]) -> dict[str, Any]:
    """Hanya baris di mana KEDUANYA terevaluasi dan picknya BERBEDA."""
    both = [r for r in rows
            if r["panel_correct"] is not None and r["bb_correct"] is not None
            and not r["same_pick"] and r["bb_market"]]
    return {
        "n_diff_picks": len(both),
        "panel_wins": sum(1 for r in both if r["panel_correct"] and not r["bb_correct"]),
        "bb_wins": sum(1 for r in both if r["bb_correct"] and not r["panel_correct"]),
        "both_right": sum(1 for r in both if r["panel_correct"] and r["bb_correct"]),
        "both_wrong": sum(1 for r in both if not r["panel_correct"] and not r["bb_correct"]),
    }


_MIN_N = 30


def _fmt(rate: dict) -> str:
    if not rate or rate["hit_rate"] is None:
        return "n=0"
    return f"{rate['correct']}/{rate['n']} = {rate['hit_rate']:.1%}"


def _print_summary(rep: dict) -> None:
    print("\nEVALUASI SARAN PANEL ANALISIS AI")
    print(f"baris dipertimbangkan: {rep['rows_considered']}   dievaluasi: {rep['evaluated']}")
    if rep["skipped"]:
        print("dilewati:")
        for k, v in sorted(rep["skipped"].items(), key=lambda kv: -kv[1]):
            print(f"  {k:24} {v}")
    n = rep["panel"]["n"]
    print(f"\nPanel            : {_fmt(rep['panel'])}")
    print(f"best_bet (paired): {_fmt(rep['best_bet_paired'])}")
    h = rep["head_to_head"]
    print(f"\nHead-to-head (pick BERBEDA, n={h['n_diff_picks']}): "
          f"panel menang {h['panel_wins']} | best_bet menang {h['bb_wins']} | "
          f"dua-duanya benar {h['both_right']} | dua-duanya salah {h['both_wrong']}")
    if rep["by_market"]:
        print("\nper market:")
        for k, v in rep["by_market"].items():
            print(f"  {str(k):18} {_fmt(v)}")
    if rep["by_edge_source"]:
        print("\nper sumber edge:")
        for k, v in rep["by_edge_source"].items():
            print(f"  {str(k):18} {_fmt(v)}")
    print(f"\nLLM memilih      : {_fmt(rep['llm_selected'])}")
    print(f"fallback otomatis: {_fmt(rep['auto_selected'])}")
    print(f"ditandai no_value: {_fmt(rep['no_value_flagged'])}")

    if n < _MIN_N:
        print(f"\n⚠️  n={n} < {_MIN_N} → INDIKATIF saja, underpowered. Jangan dipakai "
              f"mengambil keputusan produksi.")
    leaked = rep["skipped"].get("LEAKED_POST_KICKOFF", 0)
    if leaked:
        print(f"⚠️  {leaked} saran dibuat SETELAH kickoff → dibuang. Panel yang dibuka "
              f"pasca-hasil tak bisa jadi bukti.")
    print("\nCatatan: hit-rate BUKAN profit. Panel memilih di market & harga berbeda-beda; "
          "bandingkan hanya pada blok head-to-head, dan ingat penyebutnya kecil.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluasi saran Panel AI vs hasil aktual.")
    parser.add_argument("--include-legacy-cache", action="store_true",
                        help="ikutkan blob Match.ai_analysis (SURVIVOR-BIASED, dilabeli)")
    parser.add_argument("--nt-only", action="store_true")
    parser.add_argument("--exclude-nt", action="store_true")
    parser.add_argument("--output-json", type=str, default=None)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()

    from backend.models.database import SessionLocal

    db = SessionLocal()
    try:
        rep = run(db=db, include_legacy=args.include_legacy_cache,
                  nt_only=args.nt_only, exclude_nt=args.exclude_nt)
    finally:
        db.close()

    if args.output_json:
        Path(args.output_json).write_text(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
        if not args.quiet:
            print(f"→ {args.output_json}")
    if not args.quiet:
        _print_summary(rep)


if __name__ == "__main__":
    main()
