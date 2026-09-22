"""Harness uji aturan pasar — 4 gerbang sebelum sebuah aturan jadi pedoman.

Kenapa ada
----------
Aturan berdasarkan "rasa" gagal saat diuji, dan pola yang lolos di satu bookmaker
bisa berbalik di bookmaker lain. Terukur 2026-09-20: "bet OVER saat pasar condong
UNDER" memberi ROI +5,5% di 1xbet (n=619) tapi −14,3% di bet365 (n=319) — jadi
pola satu bandar bukan bukti. Setiap kandidat aturan diuji berurutan lewat:

  1. KALIBRASI   — apakah kejadiannya lebih/mengapa sering daripada yang
                   di-implied pasar (setelah devig)?
  2. ROI         — setelah vig & settlement yang benar (push / half-win / half-loss),
                   apakah untung?
  3. SIGNIFIKANSI — apakah ROI-nya di luar noise (CI 95% + p)?
  4. UJI SILANG  — apakah bertahan antar-bookmaker DAN out-of-sample waktu?

Aturan = callable ``rule(view) -> Bet | None``. ``None`` = tak ada taruhan.

Settlement-nya SENGAJA lengkap (quarter-ball, push) karena aturan yang lolos hanya
karena salah menghitung push/half-win adalah cara paling mudah menipu diri sendiri.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Iterable, Sequence

from backend.services.odds_service import _shin_devig

H2H = "h2h"
TOTALS = "totals"
SPREADS = "spreads"
MARKETS = (H2H, TOTALS, SPREADS)

# Ambang minimum sampel sebelum sebuah gate boleh dianggap bermakna.
MIN_N = 100
Z95 = 1.959963985


@dataclass(frozen=True)
class Bet:
    """Satu taruhan hipotetis: market + pilihan + harga yang benar-benar diambil."""
    market: str
    selection: str   # h2h: home|draw|away ; totals: over|under ; spreads: home|away
    odds: float


@dataclass(frozen=True)
class SettledPick:
    """Satu taruhan yang sudah selesai — bentuk netral yang bisa datang dari mana pun.

    Dipakai agar gerbang yang sama bisa menilai (a) aturan hipotetis yang dijalankan
    atas `MarketView`, maupun (b) pick yang SUDAH diterbitkan pipeline (dari tabel
    forward-evaluation: entry odds + devigged implied + profit_units tersimpan).
    """
    market: str
    selection: str
    odds: float
    profit: float          # laba per 1 unit stake, sudah settled (push = 0)
    implied: float | None  # devigged implied prob saat masuk
    bookmaker: str
    match_date: datetime | None
    is_gated: bool = False
    # Permukaan Best Bet saat pick diambil, dari kanal gate `bb_excluded_markets`.
    # `None` = TIDAK TEREKAM (baris lama, sebelum kanal itu disimpan ke forward-eval).
    # Sengaja dibedakan dari `False`: baris lama yang tak terekam BUKAN bukti bahwa
    # pick-nya direkomendasikan, jadi ia harus jadi bucket sendiri.
    bb_excluded: bool | None = None
    # True bila pick ini memenangkan kontes best-bet pada match-nya. Ini pertanyaan
    # yang berbeda dari `bb_excluded` (kandidat vs pemenang). Untuk AH tersedia
    # retroaktif lewat telemetri `best_bet_selected`; market lain belum merekamnya.
    bb_selected: bool | None = None


@dataclass(frozen=True)
class MarketView:
    """Snapshot pra-match satu pertandingan untuk satu bookmaker.

    Semua `*_prob` sudah di-devig (Shin) sehingga bisa dibandingkan langsung
    dengan frekuensi aktual.
    """
    match_id: int
    bookmaker: str
    league: str | None
    match_date: datetime | None
    home_team: str
    away_team: str
    home_score: int
    away_score: int
    h2h_odds: tuple[float, float, float] | None = None      # (home, draw, away)
    h2h_probs: tuple[float, float, float] | None = None     # devigged
    ah_line: float | None = None                            # garis utama, perspektif HOME
    ah_home_odds: float | None = None
    ah_away_odds: float | None = None
    ah_home_prob: float | None = None                       # devigged P(home cover)
    ou_line: float | None = None
    ou_over_odds: float | None = None
    ou_under_odds: float | None = None
    ou_over_prob: float | None = None                       # devigged P(over)


# ── settlement ───────────────────────────────────────────────────────────────

def _asian_outcome(effective_margin: float) -> str:
    """Klasifikasi margin efektif (gol − line), kelipatan 0.25.

    Batas-batasnya adalah aturan Asian handicap standar; quarter-ball menghasilkan
    half-win/half-loss, whole-ball menghasilkan push. Menghitung ini sebagai
    win/loss biner akan melebihkan ROI secara sistematis.
    """
    m = round(effective_margin, 2)
    if m >= 0.5:
        return "win"
    if m == 0.25:
        return "half_win"
    if m == 0.0:
        return "push"
    if m == -0.25:
        return "half_loss"
    return "loss"


def _profit(outcome: str, odds: float) -> float:
    if outcome == "win":
        return odds - 1.0
    if outcome == "half_win":
        return (odds - 1.0) / 2.0
    if outcome == "push":
        return 0.0
    if outcome == "half_loss":
        return -0.5
    return -1.0


def settle(view: MarketView, bet: Bet) -> float:
    """Laba per 1 unit stake (negatif = rugi; 0 = push/refund)."""
    if bet.market == H2H:
        won = {
            "home": view.home_score > view.away_score,
            "draw": view.home_score == view.away_score,
            "away": view.home_score < view.away_score,
        }[bet.selection]
        return (bet.odds - 1.0) if won else -1.0
    if bet.market == TOTALS:
        if view.ou_line is None:
            raise ValueError("ou_line kosong untuk settlement totals")
        total = view.home_score + view.away_score
        margin = (total - view.ou_line) if bet.selection == "over" else (view.ou_line - total)
        return _profit(_asian_outcome(margin), bet.odds)
    if bet.market == SPREADS:
        if view.ah_line is None:
            raise ValueError("ah_line kosong untuk settlement spreads")
        base = view.home_score - view.away_score
        margin = (base + view.ah_line) if bet.selection == "home" else (-base - view.ah_line)
        return _profit(_asian_outcome(margin), bet.odds)
    raise ValueError(f"market tak dikenal: {bet.market}")


def bet_implied(view: MarketView, bet: Bet) -> float | None:
    """Probabilitas devigged dari pilihan taruhan; None bila datanya tak ada."""
    if bet.market == H2H and view.h2h_probs:
        idx = {"home": 0, "draw": 1, "away": 2}[bet.selection]
        return view.h2h_probs[idx]
    if bet.market == TOTALS and view.ou_over_prob is not None:
        return view.ou_over_prob if bet.selection == "over" else 1.0 - view.ou_over_prob
    if bet.market == SPREADS and view.ah_home_prob is not None:
        return view.ah_home_prob if bet.selection == "home" else 1.0 - view.ah_home_prob
    return None


# ── pembentukan view dari DB ─────────────────────────────────────────────────

def _main_row(rows: Sequence) -> object | None:
    """Baris dengan harga paling seimbang = garis utama pasar (bukan ladder acak)."""
    usable = [r for r in rows
              if r.home_odds and r.away_odds and r.home_odds > 1 and r.away_odds > 1]
    return min(usable, key=lambda r: abs(r.home_odds - r.away_odds)) if usable else None


def _view_from_rows(match, bookmaker: str, rows: dict) -> MarketView | None:
    if match.home_score is None or match.away_score is None:
        return None
    fields: dict = dict(
        match_id=match.id, bookmaker=bookmaker, league=match.league,
        match_date=match.match_date, home_team=match.home_team, away_team=match.away_team,
        home_score=match.home_score, away_score=match.away_score,
    )
    h = _main_row(rows.get(H2H, []))
    if h is not None and h.draw_odds and h.draw_odds > 1:
        fields["h2h_odds"] = (h.home_odds, h.draw_odds, h.away_odds)
        fields["h2h_probs"] = tuple(_shin_devig([1 / h.home_odds, 1 / h.draw_odds, 1 / h.away_odds]))
    s = _main_row(rows.get(SPREADS, []))
    if s is not None and s.handicap_line is not None:
        fields["ah_line"] = s.handicap_line
        fields["ah_home_odds"] = s.home_odds
        fields["ah_away_odds"] = s.away_odds
        fields["ah_home_prob"] = _shin_devig([1 / s.home_odds, 1 / s.away_odds])[0]
    t = _main_row(rows.get(TOTALS, []))
    if t is not None and t.over_under_line is not None:
        # Untuk totals: home_odds = Over, away_odds = Under (konvensi bookmaker ini).
        fields["ou_line"] = t.over_under_line
        fields["ou_over_odds"] = t.home_odds
        fields["ou_under_odds"] = t.away_odds
        fields["ou_over_prob"] = _shin_devig([1 / t.home_odds, 1 / t.away_odds])[0]
    if not any(k in fields for k in ("h2h_odds", "ah_line", "ou_line")):
        return None
    return MarketView(**fields)


def build_views(db, *, bookmaker: str | None = None,
                leagues: Sequence[str] | None = None) -> list[MarketView]:
    """Muat semua match selesai ber-odds sebagai `MarketView` (satu per bookmaker)."""
    from backend.models.database import Match, MatchOdds

    q = (db.query(MatchOdds, Match)
         .join(Match, Match.id == MatchOdds.match_id)
         .filter(Match.status == "finished",
                 Match.home_score.isnot(None), Match.away_score.isnot(None),
                 MatchOdds.home_odds > 1, MatchOdds.away_odds > 1))
    if bookmaker:
        q = q.filter(MatchOdds.bookmaker == bookmaker)
    if leagues:
        q = q.filter(Match.league.in_(list(leagues)))

    grouped: dict[tuple[int, str], dict] = {}
    for odds, match in q:
        if odds.market not in MARKETS:
            continue
        g = grouped.setdefault((match.id, odds.bookmaker), {"match": match, "rows": {}})
        g["rows"].setdefault(odds.market, []).append(odds)

    views = []
    for (_, bm), g in grouped.items():
        v = _view_from_rows(g["match"], bm, g["rows"])
        if v is not None:
            views.append(v)
    return views


# ── statistik & gerbang ──────────────────────────────────────────────────────

def _two_sided_p(z: float) -> float:
    return math.erfc(abs(z) / math.sqrt(2.0))


def _classify(profit: float, odds: float) -> str:
    """Kembalikan jenis hasil dari laba + harga (tanpa perlu meneruskan status).

    Dipakai untuk kalibrasi yang push-aware: tanpa ini, push (garis 1.0/2.0) dan
    half-win (quarter) bikin "hit rate" tampak di bawah implied padahal pasarnya
    wajar — artefak yang sempat membuat cover favorit HDP terlihat over-priced.
    """
    if abs(profit) < 1e-9:
        return "push"
    if abs(profit - (odds - 1.0)) < 1e-9:
        return "win"
    if abs(profit + 1.0) < 1e-9:
        return "loss"
    if abs(profit - (odds - 1.0) / 2.0) < 1e-9:
        return "half_win"
    if abs(profit + 0.5) < 1e-9:
        return "half_loss"
    return "unknown"


def _summary(picks: Sequence[SettledPick]) -> dict:
    n = len(picks)
    if not n:
        return {"n": 0}
    profits = [p.profit for p in picks]
    mean = sum(profits) / n
    var = sum((p - mean) ** 2 for p in profits) / (n - 1) if n > 1 else 0.0
    se = math.sqrt(var / n)
    impl = [p.implied for p in picks if p.implied is not None]
    implied = sum(impl) / len(impl) if impl else None
    hit_pct = sum(1 for p in profits if p > 0) / n * 100     # mentah, display saja

    # Kalibrasi push-aware: push dibuang dari penyebut, half-win bernilai 0,5.
    # Ini yang sebanding dengan implied devigged (yang juga conditional pada
    # non-push), sehingga tak lagi menghukum pasar karena settlement Asian.
    outcomes = [_classify(p.profit, p.odds) for p in picks]
    n_push = outcomes.count("push")
    eff_n = n - n_push
    cover_mass = outcomes.count("win") + 0.5 * outcomes.count("half_win")
    cover = (cover_mass / eff_n) if eff_n else None
    cover_pct = cover * 100 if cover is not None else None

    z_roi = mean / se if se > 0 else None
    z_cal = None
    if implied is not None and 0 < implied < 1 and eff_n:
        z_cal = (cover - implied) / math.sqrt(implied * (1 - implied) / eff_n)
    return {
        "n": n,
        "n_push": n_push,
        "roi_pct": mean * 100,
        "roi_ci95": ((mean - Z95 * se) * 100, (mean + Z95 * se) * 100),
        "hit_pct": hit_pct,
        "cover_pct": cover_pct,
        "implied_pct": implied * 100 if implied is not None else None,
        "edge_pp": (cover_pct - implied * 100) if (cover_pct is not None and implied is not None) else None,
        "z_roi": z_roi,
        "p_roi": _two_sided_p(z_roi) if z_roi is not None else None,
        "z_cal": z_cal,
        "p_cal": _two_sided_p(z_cal) if z_cal is not None else None,
    }


def _oos_halves(picks: Sequence[SettledPick]) -> tuple[list, list]:
    dated = [p for p in picks if p.match_date is not None]
    if len(dated) < 2 * MIN_N:
        return [], []
    dated.sort(key=lambda p: p.match_date)
    mid = len(dated) // 2
    return dated[:mid], dated[mid:]


def _verdict(overall: dict, by_bookmaker: dict, oos: dict) -> dict:
    n = overall.get("n", 0)
    roi = overall.get("roi_pct", 0.0)
    ci_lo = overall.get("roi_ci95", (0.0, 0.0))[0]
    edge = overall.get("edge_pp")
    qualified_bookmakers = [s for s in by_bookmaker.values() if s.get("n", 0) >= MIN_N]
    gates = {
        # 1. kalibrasi: kejadian harus lebih sering dari yang di-implied pasar
        "calibration": bool(edge is not None and edge > 0),
        # 2. ROI positif setelah settlement lengkap
        "roi_positive": roi > 0,
        # 3. signifikan: batas bawah CI 95% di atas nol
        "significant": ci_lo > 0 and n >= MIN_N,
        # 4. uji silang: WAJIB ≥2 bookmaker yang sampelnya cukup, dan semuanya
        #    positif. Satu bookmaker TIDAK boleh lolos trivial — justru itu
        #    kesalahan yang bikin anomali 1xbet terlihat seperti temuan.
        "cross_bookmaker": (
            len(qualified_bookmakers) >= 2
            and all(s["roi_pct"] > 0 for s in qualified_bookmakers)
        ),
        # 5. uji silang: bertahan di kedua paruh waktu
        "out_of_sample": bool(
            oos.get("first", {}).get("n", 0) >= MIN_N
            and oos.get("second", {}).get("n", 0) >= MIN_N
            and oos["first"]["roi_pct"] > 0 and oos["second"]["roi_pct"] > 0
        ),
    }
    if n < MIN_N:
        decision = "NEEDS_MORE_DATA"
    elif all(gates.values()):
        decision = "ADOPT"
    elif roi <= 0:
        decision = "REJECT"
    else:
        decision = "REJECT_NO_SIGNAL" if not gates["significant"] else "REJECT_INCONSISTENT"
    return {"gates": gates, "decision": decision, "min_n": MIN_N}


def evaluate_picks(picks: Iterable[SettledPick], *, label: str | None = None) -> dict:
    """Jalankan gerbang yang sama atas pick yang sudah settled — dari sumber mana pun.

    Ini pintu masuk untuk menilai pick PIPELINE SENDIRI (tabel forward-evaluation):
    jawabannya "apakah edge model signifikan, atau masih di dalam noise?" dengan
    disiplin yang sama seperti aturan manual — bukan penilaian terpisah yang bisa
    membenarkan diri sendiri.
    """
    picks = list(picks)
    by_bookmaker = {
        bm: _summary([p for p in picks if p.bookmaker == bm])
        for bm in sorted({p.bookmaker for p in picks})
    }
    first, second = _oos_halves(picks)
    oos = {"first": _summary(first), "second": _summary(second)}
    overall = _summary(picks)
    # Permukaan yang BENAR-BENAR direkomendasikan, dipisah dari yang ditahan dan
    # dari yang tak terekam. Tanpa pemisahan ini, "ROI pick pipeline" mencampur
    # dua populasi berbeda dan satu gate BB-only bisa tampak tak berefek apa pun.
    #
    # Hanya dilaporkan bila ADA yang terekam: `backtest()` menilai aturan
    # hipotetis, yang tak punya permukaan best-bet — menampilkan empat bucket
    # kosong di sana hanya jadi noise.
    if any(p.bb_excluded is not None or p.bb_selected is not None for p in picks):
        by_surface = {
            "recommendable": _summary([p for p in picks if p.bb_excluded is False]),
            "bb_excluded": _summary([p for p in picks if p.bb_excluded is True]),
            "unrecorded": _summary([p for p in picks if p.bb_excluded is None]),
            "bb_selected": _summary([p for p in picks if p.bb_selected is True]),
        }
    else:
        by_surface = {}
    return {
        "label": label,
        "overall": overall,
        "by_bookmaker": by_bookmaker,
        "oos": oos,
        "by_surface": by_surface,
        "verdict": _verdict(overall, by_bookmaker, oos),
    }


def backtest(views: Iterable[MarketView], rule: Callable[[MarketView], Bet | None],
             *, label: str | None = None) -> dict:
    """Jalankan satu aturan hipotetis lewat keempat gerbang dan kembalikan laporan."""
    picks = []
    for v in views:
        bet = rule(v)
        if bet is None:
            continue
        picks.append(SettledPick(
            market=bet.market, selection=bet.selection, odds=bet.odds,
            profit=settle(v, bet), implied=bet_implied(v, bet),
            bookmaker=v.bookmaker, match_date=v.match_date,
        ))
    return evaluate_picks(picks, label=label)


def render(result: dict) -> str:
    """Laporan teks yang bisa dibaca langsung di terminal."""
    lines = [f"atau aturan: {result.get('label') or '(tanpa nama)'}"]

    def _fmt(s: dict, indent: str = "  ") -> list[str]:
        if not s.get("n"):
            return [f"{indent}(n=0)"]
        ci = s.get("roi_ci95") or (0, 0)
        # `cover` = hit-rate push-aware (push dibuang, half-win = 0,5) — angka yang
        # sebanding dengan implied devigged. `hit_pct` mentah dicadangkan sebagai
        # fallback bila tak ada informasi implied.
        cover = s.get("cover_pct")
        cover_txt = f"cover={cover:.1f}%" if cover is not None else f"hit={s['hit_pct']:.1f}%"
        push_txt = f"  push={s['n_push']}" if s.get("n_push") else ""
        out = [f"{indent}n={s['n']}  ROI={s['roi_pct']:+.1f}%  "
               f"CI95=[{ci[0]:+.1f}%, {ci[1]:+.1f}%]  {cover_txt}{push_txt}"]
        if s.get("implied_pct") is not None:
            # `se` bisa 0 pada subset sangat kecil (n=1 / semua hasil identik) →
            # p_roi None. Jangan biarkan itu menjatuhkan seluruh laporan.
            p = s.get("p_roi")
            p_txt = f"{p:.3f}" if p is not None else "n/a"
            edge = s.get("edge_pp")
            edge_txt = f"{edge:+.1f}pp" if edge is not None else "n/a"
            out.append(f"{indent}implied={s['implied_pct']:.1f}%  edge={edge_txt}  p_roi={p_txt}")
        return out

    lines += ["[overall]"] + _fmt(result["overall"])
    lines.append("[per-bookmaker]")
    for bm, s in result["by_bookmaker"].items():
        lines.append(f"  {bm}")
        lines += _fmt(s, indent="    ")
    lines.append("[out-of-sample (paruh waktu)]")
    for half in ("first", "second"):
        lines.append(f"  {half}"); lines += _fmt(result["oos"][half], indent="    ")
    surface = result.get("by_surface") or {}
    if surface:
        lines.append("[permukaan best-bet]")
        for label_txt, key in (
            ("tidak di-exclude (recommendable)", "recommendable"),
            ("di-exclude dari BB", "bb_excluded"),
            ("tak terekam (baris lama)", "unrecorded"),
            ("terpilih jadi best-bet", "bb_selected"),
        ):
            lines.append(f"  {label_txt}")
            lines += _fmt(surface.get(key) or {}, indent="    ")
    v = result["verdict"]
    lines.append(f"[gerbang] min_n={v['min_n']}")
    for gate, ok in v["gates"].items():
        lines.append(f"  {'PASS' if ok else 'FAIL'}  {gate}")
    lines.append(f"  => {v['decision']}")
    return "\n".join(lines)
