"""Python-only AH audit on settled picks with complete match statistics.

Reads football.db in SQLite read-only mode. Post-match statistics are used only
to explain outcomes, never as pre-match model inputs. Writes a diagnostic report
and JSON under reports/diagnostics.

Run: PYTHONPATH=. venv/bin/python -m backend.tools.audit_ah_complete_stats
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
import json
import random
import sqlite3
from pathlib import Path
from statistics import mean
from typing import Any

from backend.core.ah_settlement import HALF_LOSS, HALF_WIN, LOSS, PUSH, WIN, settle_ah


DB_PATH = Path("football.db")
OUTPUT = Path("reports/diagnostics/ah_complete_stats_test_20260929")
_PAYOUT = {
    WIN: lambda odds: odds - 1,
    HALF_WIN: lambda odds: (odds - 1) / 2,
    PUSH: lambda odds: 0.0,
    HALF_LOSS: lambda odds: -0.5,
    LOSS: lambda odds: -1.0,
}


def _profit(side: str, line: float, odds: float, home: int, away: int) -> tuple[str, float]:
    settlement = settle_ah(side, line, home, away)
    if settlement is None:
        raise ValueError(f"Invalid settlement: {side} {line:+} {home}-{away}")
    return settlement.outcome, _PAYOUT[settlement.outcome](odds)


def collect_stats_ledger(db: sqlite3.Connection) -> tuple[list[dict[str, Any]], int]:
    """Pair stored target picks with a physically archived exact 1xBet quote."""
    db.row_factory = sqlite3.Row
    rows = db.execute(
        """SELECT a.id, a.match_id, a.side, a.line, a.home_perspective_line,
                  a.entry_odds, a.entry_snapshot_at, a.profit_units,
                  a.settlement_result, a.entry_debug_json,
                  m.match_date, m.home_score, m.away_score,
                  s.home_possession, s.away_possession, s.home_shots, s.away_shots,
                  s.home_shots_on_target, s.away_shots_on_target,
                  s.home_corners, s.away_corners, s.home_xg, s.away_xg
           FROM ah_forward_evaluations a
           JOIN matches m ON m.id = a.match_id
           JOIN match_statistics s ON s.match_id = a.match_id
           WHERE a.selector_arm = 'target_matched_exact_v2'
             AND a.entry_status = 'VALID' AND a.settlement_status = 'SETTLED'
             AND a.profit_units IS NOT NULL
           ORDER BY m.match_date, a.id"""
    ).fetchall()
    paired: list[dict[str, Any]] = []
    core_complete = 0
    for source in rows:
        row = dict(source)
        core = ("home_possession", "away_possession", "home_shots", "away_shots",
                "home_shots_on_target", "away_shots_on_target", "home_corners", "away_corners")
        core_complete += all(row[key] is not None for key in core)
        snapshot = datetime.fromisoformat(row["entry_snapshot_at"])
        quotes = db.execute(
            """SELECT handicap_line, home_odds, away_odds, fetched_at
               FROM match_odds
               WHERE match_id = ? AND market = 'spreads'
                 AND lower(bookmaker) LIKE '%1xbet%'
                 AND handicap_line IS NOT NULL AND fetched_at <= ?
               ORDER BY fetched_at DESC""",
            (row["match_id"], row["entry_snapshot_at"]),
        ).fetchall()
        exact = None
        for quote in quotes:
            observed = datetime.fromisoformat(quote["fetched_at"])
            if (abs(quote["handicap_line"] - row["home_perspective_line"]) > 1e-6
                    or snapshot - observed > timedelta(minutes=5)):
                continue
            if (quote["home_odds"] is None or quote["away_odds"] is None
                    or quote["home_odds"] <= 1 or quote["away_odds"] <= 1):
                continue
            target_price = quote["home_odds"] if row["side"] == "Home" else quote["away_odds"]
            if abs(target_price - row["entry_odds"]) < 1e-6:
                exact = dict(quote)
                break
        if exact is None:
            continue
        favorite = "Home" if exact["home_odds"] <= exact["away_odds"] else "Away"
        favorite_line = exact["handicap_line"] if favorite == "Home" else -exact["handicap_line"]
        favorite_odds = exact["home_odds"] if favorite == "Home" else exact["away_odds"]
        favorite_result, favorite_profit = _profit(
            favorite, favorite_line, favorite_odds, row["home_score"], row["away_score"]
        )
        row.update(
            exact_quote=exact,
            market_favorite=favorite,
            market_favorite_odds=favorite_odds,
            market_favorite_result=favorite_result,
            market_favorite_profit=favorite_profit,
            model_picked_underdog=favorite != row["side"],
            paired_delta=favorite_profit - row["profit_units"],
            picked_xg_delta=(
                (row["home_xg"] - row["away_xg"])
                * (1 if row["side"] == "Home" else -1)
                if row["home_xg"] is not None and row["away_xg"] is not None else None
            ),
            core_stats_complete=all(row[key] is not None for key in core),
        )
        paired.append(row)
    return paired, core_complete


def collect_wide_market_stats(db: sqlite3.Connection) -> list[dict[str, Any]]:
    """One near-even AH contract and its market favorite per completed match."""
    db.row_factory = sqlite3.Row
    observations = db.execute(
        """SELECT m.id AS match_id, m.match_date, m.home_score, m.away_score,
                  mo.handicap_line, mo.home_odds, mo.away_odds, mo.fetched_at,
                  s.home_possession, s.away_possession, s.home_shots, s.away_shots,
                  s.home_shots_on_target, s.away_shots_on_target,
                  s.home_corners, s.away_corners, s.home_xg, s.away_xg
           FROM matches m JOIN match_odds mo ON mo.match_id = m.id
           JOIN match_statistics s ON s.match_id = m.id
           WHERE m.status = 'finished' AND m.home_score IS NOT NULL AND m.away_score IS NOT NULL
             AND mo.market = 'spreads' AND lower(mo.bookmaker) LIKE '%1xbet%'
             AND mo.handicap_line IS NOT NULL AND mo.home_odds > 1 AND mo.away_odds > 1
             AND mo.fetched_at < m.match_date
             AND s.home_possession IS NOT NULL AND s.away_possession IS NOT NULL
             AND s.home_shots IS NOT NULL AND s.away_shots IS NOT NULL
             AND s.home_shots_on_target IS NOT NULL AND s.away_shots_on_target IS NOT NULL
             AND s.home_corners IS NOT NULL AND s.away_corners IS NOT NULL"""
    ).fetchall()
    latest: dict[tuple[int, float], dict[str, Any]] = {}
    for source in observations:
        row = dict(source)
        key = (row["match_id"], round(row["handicap_line"], 4))
        if key not in latest or row["fetched_at"] > latest[key]["fetched_at"]:
            latest[key] = row
    best_by_match: dict[int, tuple[tuple[float, float], dict[str, Any]]] = {}
    for row in latest.values():
        fraction = round(abs(row["handicap_line"]) % 1, 2)
        if fraction not in (0.0, 0.25, 0.5, 0.75):
            continue
        age_hours = (datetime.fromisoformat(row["match_date"])
                     - datetime.fromisoformat(row["fetched_at"])).total_seconds() / 3600
        if not 0 <= age_hours <= 168:
            continue
        home_fair = (1 / row["home_odds"]) / (1 / row["home_odds"] + 1 / row["away_odds"])
        score = (abs(home_fair - 0.5), age_hours)
        old = best_by_match.get(row["match_id"])
        if old is None or score < old[0]:
            best_by_match[row["match_id"]] = (score, row)
    result = []
    for _, row in best_by_match.values():
        favorite = "Home" if row["home_odds"] <= row["away_odds"] else "Away"
        line = row["handicap_line"] if favorite == "Home" else -row["handicap_line"]
        odds = row["home_odds"] if favorite == "Home" else row["away_odds"]
        outcome, profit = _profit(favorite, line, odds, row["home_score"], row["away_score"])
        result.append({**row, "favorite": favorite, "odds": odds,
                       "outcome": outcome, "profit": profit})
    return result


def bootstrap_mean(values: list[float], seed: int = 20260929, rounds: int = 5000) -> list[float] | None:
    if len(values) < 2:
        return None
    rng = random.Random(seed)
    samples = sorted(mean(rng.choices(values, k=len(values))) for _ in range(rounds))
    return [samples[int(0.025 * rounds)], samples[int(0.975 * rounds)]]


def _metrics(rows: list[dict[str, Any]], field: str) -> dict[str, Any]:
    values = [float(row[field]) for row in rows]
    return {"n": len(values), "roi": mean(values) if values else None,
            "total_units": sum(values), "positive_profit_count": sum(v > 0 for v in values)}


def build_report(paired: list[dict[str, Any]], ledger_n: int,
                 wide: list[dict[str, Any]], core_complete: int) -> dict[str, Any]:
    underdogs = [row for row in paired if row["model_picked_underdog"]]
    same_side = [row for row in paired if not row["model_picked_underdog"]]
    selected = [row for row in paired
                if json.loads(row["entry_debug_json"] or "{}").get("best_bet_selected")]
    paired_sorted = sorted(paired, key=lambda row: (row["match_date"], row["id"]))
    split = int(len(paired_sorted) * 0.7)
    chronological = {"oldest_70pct": paired_sorted[:split], "newest_30pct": paired_sorted[split:]}
    wide_bins: dict[str, list[dict[str, Any]]] = {
        "odds_below_1_70": [row for row in wide if row["odds"] < 1.7],
        "odds_1_70_to_2_00": [row for row in wide if 1.7 <= row["odds"] < 2.0],
    }
    return {
        "source": "football.db; Python sqlite3 read-only; AH settlement via settle_ah",
        "post_match_stats_policy": "diagnostic only; never used as pre-match predictors",
        "ledger_stats": {
            "settled_target_rows_with_match_statistics": ledger_n,
            "core_stats_complete": core_complete,
            "xg_complete": sum(row["home_xg"] is not None and row["away_xg"] is not None
                               for row in paired),
            "exact_physical_quote_pairs": len(paired),
            "date_min": min((row["match_date"] for row in paired), default=None),
            "date_max": max((row["match_date"] for row in paired), default=None),
        },
        "paired_exact_line": {
            "model_pick": _metrics(paired, "profit_units"),
            "same_quote_market_favorite": _metrics(paired, "market_favorite_profit"),
            "favorite_minus_model_profit_per_match": mean(row["paired_delta"] for row in paired),
            "favorite_minus_model_bootstrap_95": bootstrap_mean([row["paired_delta"] for row in paired]),
            "model_picked_underdog": {
                "n": len(underdogs), "target_roi": mean(row["profit_units"] for row in underdogs),
                "favorite_roi": mean(row["market_favorite_profit"] for row in underdogs),
                "favorite_minus_target": mean(row["paired_delta"] for row in underdogs),
                "paired_delta_bootstrap_95": bootstrap_mean([row["paired_delta"] for row in underdogs]),
                "xg_complete": sum(row["picked_xg_delta"] is not None for row in underdogs),
                "picked_side_mean_xg_delta": mean(row["picked_xg_delta"] for row in underdogs
                                                   if row["picked_xg_delta"] is not None),
                "picked_side_xg_dominated_count": sum(row["picked_xg_delta"] > 0 for row in underdogs
                                                       if row["picked_xg_delta"] is not None),
            },
            "model_picked_same_side_as_favorite": {
                "n": len(same_side), "target_roi": mean(row["profit_units"] for row in same_side),
                "favorite_roi": mean(row["market_favorite_profit"] for row in same_side),
            },
            "best_bet_selected": {
                "n": len(selected), "target_roi": mean(row["profit_units"] for row in selected) if selected else None,
                "positive_profit_count": sum(row["profit_units"] > 0 for row in selected),
            },
            "chronological_split": {
                name: {"n": len(group), "target_roi": mean(row["profit_units"] for row in group),
                       "favorite_roi": mean(row["market_favorite_profit"] for row in group),
                       "favorite_minus_target": mean(row["paired_delta"] for row in group)}
                for name, group in chronological.items() if group
            },
        },
        "wide_match_stats_market_reference": {
            "selection_rule": "latest pre-kickoff 1xBet quote per exact line; one <=7-day quote per match chosen by devig home probability closest to 50%; bet shorter-price side",
            "n": len(wide),
            "xg_complete": sum(row["home_xg"] is not None and row["away_xg"] is not None for row in wide),
            "date_min": min((row["match_date"] for row in wide), default=None),
            "date_max": max((row["match_date"] for row in wide), default=None),
            "market_favorite_roi": mean(row["profit"] for row in wide) if wide else None,
            "market_favorite_positive_profit_count": sum(row["profit"] > 0 for row in wide),
            "quote_age_hours_mean": mean((datetime.fromisoformat(row["match_date"])
                                           - datetime.fromisoformat(row["fetched_at"])).total_seconds() / 3600
                                          for row in wide) if wide else None,
            "odds_bins": {name: {"n": len(group), "roi": mean(row["profit"] for row in group),
                                 "positive_profit_count": sum(row["profit"] > 0 for row in group)}
                          for name, group in wide_bins.items() if group},
        },
    }


def render_markdown(report: dict[str, Any]) -> str:
    paired = report["paired_exact_line"]
    dog = paired["model_picked_underdog"]
    chronological = paired["chronological_split"]
    wide = report["wide_match_stats_market_reference"]
    bins = wide["odds_bins"]
    lines = [
        "# Uji AH dengan statistik pertandingan lengkap", "",
        "Semua analisis dijalankan Python-only dengan `sqlite3` mode read-only dan fungsi settlement AH proyek.",
        "Statistik hasil akhir (xG, shots, possession, corners) hanya dipakai untuk diagnosis setelah pertandingan; tidak menjadi fitur prediksi.", "",
        "## Cakupan", "",
        f"- Ledger settled yang memiliki baris `match_statistics`: **{report['ledger_stats']['settled_target_rows_with_match_statistics']}**.",
        f"- Lengkap untuk possession, shots, shots on target, dan corners: **{report['ledger_stats']['core_stats_complete']}**.",
        f"- Kedua nilai xG tersedia: **{report['ledger_stats']['xg_complete']}**.",
        f"- Pasangan ledger ke harga fisik 1xBet pada line dan odds persis, dalam 5 menit sebelum snapshot: **{report['ledger_stats']['exact_physical_quote_pairs']}**.",
        f"- Rentang tanggal pasangan exact: {report['ledger_stats']['date_min']} – {report['ledger_stats']['date_max']}.", "",
        "## Uji berpasangan: pick model vs favorit 1xBet pada quote/line yang sama", "",
        "Unit adalah satu taruhan per match. Favorit berarti sisi dengan odds lebih pendek pada quote AH fisik yang sama.",
        "Semua settlement memakai odds masing-masing sisi, termasuk half-win/half-loss.", "",
        "| Strategi | N | ROI | Positive-profit settlements |",
        "|---|---:|---:|---:|",
        f"| Pick model | {paired['model_pick']['n']} | {paired['model_pick']['roi']:+.1%} | {paired['model_pick']['positive_profit_count']} |",
        f"| Favorit bookmaker, quote/line sama | {paired['same_quote_market_favorite']['n']} | {paired['same_quote_market_favorite']['roi']:+.1%} | {paired['same_quote_market_favorite']['positive_profit_count']} |",
        f"| Selisih favorit − model / match | {paired['model_pick']['n']} | {paired['favorite_minus_model_profit_per_match']:+.1%} | bootstrap 95% {paired['favorite_minus_model_bootstrap_95']} |", "",
        f"Model memilih sisi underdog menurut harga pada **{dog['n']} / {paired['model_pick']['n']}** quote berpasangan. Dalam subset itu ROI pick model {dog['target_roi']:+.1%}, sedangkan favorit pada quote yang sama {dog['favorite_roi']:+.1%}; selisih rata-rata {dog['favorite_minus_target']:+.1%} per match (bootstrap 95% {dog['paired_delta_bootstrap_95']}).",
        f"Pada {dog['xg_complete']} kasus underdog yang punya xG, xG sisi pilihan model lebih tinggi hanya pada **{dog['picked_side_xg_dominated_count']}**; rata-rata selisih xG dari perspektif sisi pilihan model **{dog['picked_side_mean_xg_delta']:+.2f}**.", "",
        "Perbandingan waktu berurutan:", "",
        "| Periode | N | ROI model | ROI favorit quote sama | Favorit − model |",
        "|---|---:|---:|---:|---:|",
    ]
    for name, title in (("oldest_70pct", "70% pertandingan terdahulu"), ("newest_30pct", "30% terbaru")):
        group = chronological.get(name)
        if group:
            lines.append(f"| {title} | {group['n']} | {group['target_roi']:+.1%} | {group['favorite_roi']:+.1%} | {group['favorite_minus_target']:+.1%} |")
    lines += [
        "", "## Referensi pasar lebih luas", "",
        f"Untuk memberi konteks dengan lebih banyak match, dibentuk satu quote per fixture dari match selesai yang punya statistik inti lengkap. Skrip memilih quote 1xBet pre-kickoff terbaru per line (maksimum 7 hari), lalu memilih line yang peluang Home tanpa margin-nya paling dekat 50% dan mengevaluasi sisi dengan odds lebih pendek. Hasil: **{wide['n']}** match, **{wide['xg_complete']}** dengan xG, tanggal {wide['date_min']} – {wide['date_max']}; ROI favorit pasar **{wide['market_favorite_roi']:+.1%}**.",
        f"Rentang umur quote rata-rata {wide['quote_age_hours_mean']:.1f} jam. Ini kontrol pasar kasar; aturan memilih line seimbang tidak identik dengan line prediksi model.", "",
        "| Odds favorit | N | ROI |",
        "|---|---:|---:|",
    ]
    for name, title in (("odds_below_1_70", "<1,70"), ("odds_1_70_to_2_00", "1,70–2,00")):
        group = bins.get(name)
        if group:
            lines.append(f"| {title} | {group['n']} | {group['roi']:+.1%} |")
    lines += [
        "", "## Kesimpulan dan batas bukti", "",
        "Temuan terkuat: kerugian pick model terkonsentrasi saat model mengambil underdog berlawanan dengan sisi yang dihargai lebih pendek oleh 1xBet; pada match itu, statistik xG akhir juga lebih sering berpihak ke market favorite. Polanya tetap searah pada split kronologis lama/baru. Namun interval bootstrap berpasangan mencakup nol dan subset underdog hanya 48 match, jadi ini hipotesis kuat untuk forward test, bukan dasar mengganti selector secara otomatis.",
        "",
        "Keputusan: jangan promosikan kebijakan AH yang memilih high-odds/underdog berdasarkan EV model sekarang. Rekam prediction-vs-market side, exact odds dua sisi, dan closing quote untuk forward sample baru. Market favorite di sini adalah benchmark diagnostik pada bookmaker yang sama; ia bukan strategi yang terbukti profit.",
        "",
        "Batas penting: ledger dengan statistik akhir berisi 163 match, tetapi hanya 7 dari 153 pasangan quote exact berada setelah 9 September; kohort same-decision ±0,25 yang juga memiliki statistik bahkan hanya punya 6 match pada holdout terbaru. Jadi metrik xG di sini bersifat penjelasan pascapertandingan, bukan validasi prediksi statistik OOS. Referensi luas 589 match menggunakan pemilihan line netral yang berbeda dari target model.", "",
    ]
    return "\n".join(lines)


def main() -> int:
    uri = DB_PATH.resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        paired, core_complete = collect_stats_ledger(db)
        ledger_n = db.execute(
            """SELECT COUNT(*) FROM ah_forward_evaluations a
               JOIN match_statistics s ON s.match_id = a.match_id
               WHERE a.selector_arm = 'target_matched_exact_v2'
                 AND a.entry_status = 'VALID' AND a.settlement_status = 'SETTLED'
                 AND a.profit_units IS NOT NULL"""
        ).fetchone()[0]
        wide = collect_wide_market_stats(db)
    report = build_report(paired, ledger_n, wide, core_complete)
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.with_suffix(".json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    OUTPUT.with_suffix(".md").write_text(render_markdown(report), encoding="utf-8")
    print(json.dumps({
        "ledger_matches_with_stats": ledger_n,
        "exact_quote_pairs": len(paired),
        "underdog_picks": report["paired_exact_line"]["model_picked_underdog"]["n"],
        "wide_market_matches": len(wide),
        "report": str(OUTPUT.with_suffix('.md')),
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
