"""
Debug pipeline generate-match untuk SATU match — trace terstruktur, cepat.

Capture log pipeline in-process (rantai koreksi λ yang berserak di logger) +
result dict, lalu sajikan rapi:
  1. Rantai λ: raw → tiap koreksi (Cup/HA/LeagueEff/OffEff/L5/DC/DVI/IBQ/NT-anchor) URUT
  2. Ensemble: λ final, model, p1x2 / p_btts / top scores
  3. Market: pick, confidence, edge, reasoning (tag gate [AGREE]/[mkt]/[DISAGREE]/…)
  4. Best bet + value bets
  5. Data quality (tier + issues)
  6. (match finished) skor aktual + benar/salah per market

Pakai:
  venv/bin/python -u debug_match.py <match_id> [--llm] [--fast] [--season S] [--dc-w W] [--raw]
    --llm    : nyalakan LLM Turn 1 (default OFF — cepat, nol biaya, isolasi λ math)
    --fast   : FAST_PREDICT=1 (skip player-join report-only — ~5× lebih cepat)
    --raw    : dump SEMUA baris log backend (bukan cuma λ)
    --dc-w W : override bobot DC-ratings blend (0 = off)
"""
import argparse
import logging
import os
import re
import sys

from dotenv import load_dotenv
load_dotenv()  # HARUS sebelum import backend.* — llm_provider.py baca env var provider/
                # model/key sebagai konstanta modul saat import. Tanpa ini, script berjalan
                # dengan default hardcoded (LLM_PROVIDER=ollama, OPENAI_MODEL=gpt-4o-mini)
                # alih-alih apa yang di .env — ketahuan saat menguji match 23567 (2026-08-04):
                # error "Ollama error: model 'gpt-4o-mini' not found" alih-alih memanggil
                # DeepSeek. routes.py sudah load_dotenv() sejak awal; debug_match.py (dibuat
                # belakangan sebagai tracer standalone) luput.

# Izinkan backtest dan --llm untuk match selesai melewati deadline prematch.
# persist=False di bawah menjaga hasil tracer tetap di luar korpus prediksi.
os.environ["PREMATCH_TEMPORAL_GATE_OFF"] = "1"

# marker baris log yang termasuk "rantai λ" (urut emisi = urut transformasi)
_LAM_MARKERS = (
    "λ", "[Cup-", "[HA-Cal]", "[LeagueEff]", "[NT-Shrink]", "[OffEff]",
    "[L5Momentum]", "[L5DefMomentum]", "[DC-Ratings]", "[DC-AdaptiveW]",
    "[NT-MktAnchor]", "[NT-DomAmplify]", "[Anchor-Compression]", "DVI[", "IBQ[",
    "[PlayerModule", "[Rest", "Lineup xG blend", "[joint_lambda", "[DVI", "[IBQ",
)
_MKT_ORDER = ["1x2", "asian_handicap", "over_under", "btts", "eu_handicap", "double_chance"]
# Kolom "edge" di tracer WAJIB memakai parser yang sadar tag anchor — kalau tidak, ia
# menampilkan phantom edge di rezim no-odds/konstanta (lihat catatan di _print_markets).
# "?" = tak diketahui (implied bukan kuotasi pasar); suffiks "~" = edge vs baseline.
from backend.services.ai_analysis_service import _edge_from_reasoning


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.INFO)
        self.lines: list[str] = []

    def emit(self, rec):
        try:
            self.lines.append(rec.getMessage())
        except Exception:
            pass


def _c(s, code):
    return f"\033[{code}m{s}\033[0m" if sys.stdout.isatty() else str(s)


def _hdr(t):
    print("\n" + _c(f"── {t} " + "─" * max(0, 64 - len(t)), "36"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("match_id", type=int)
    ap.add_argument("--llm", action="store_true", help="nyalakan LLM Turn 1")
    ap.add_argument("--fast", action="store_true", help="FAST_PREDICT (skip player-join)")
    ap.add_argument("--season", type=str, default=None)
    ap.add_argument("--dc-w", type=float, default=None)
    ap.add_argument("--raw", action="store_true", help="dump semua log backend")
    args = ap.parse_args()

    if args.fast:
        os.environ["FAST_PREDICT"] = "1"

    cap = _Capture()
    blog = logging.getLogger("backend")
    blog.setLevel(logging.INFO)
    blog.addHandler(cap)
    # senyapkan handler lain (root) biar output bersih
    logging.getLogger().handlers = [logging.NullHandler()]

    from backend.models.database import SessionLocal, Match
    from backend.services.prediction_service import PredictionService

    db = SessionLocal()
    m = db.query(Match).filter(Match.id == args.match_id).first()
    if not m:
        print(f"Match {args.match_id} tidak ada."); return
    finished = m.status == "finished" and m.home_score is not None

    print(_c(f"▶ DEBUG MATCH {args.match_id}", "1;32"))
    print(f"  {m.home_team} vs {m.away_team}  [{m.league}]  {m.match_date}")
    print(f"  status={m.status}" + (f"  skor={m.home_score}-{m.away_score}" if finished else "")
          + f"  | LLM={'ON' if args.llm else 'OFF'} FAST={'ON' if args.fast else 'OFF'}"
          + (f" dc_w={args.dc_w}" if args.dc_w is not None else ""))

    svc = PredictionService(db, read_season=args.season)
    import time as _t
    _t0 = _t.time()
    res = svc.predict_by_match_id(
        args.match_id, backtest=finished, use_llm_turn1=args.llm,
        persist=False, dc_w=args.dc_w,
    )
    _dur = _t.time() - _t0
    if "error" in res:
        print(_c(f"\n✗ ERROR: {res['error']}", "31"))
        # Dump log ter-capture SEBELUM gagal — tanpa ini kegagalan pipeline (mis. arm
        # LLM apa yang dicoba, kenapa jatuh ke fallback) tak terlihat sama sekali.
        _hdr("LOG TER-CAPTURE (sebelum error)")
        for ln in cap.lines:
            print("  " + ln)
        return

    # ── 1. Rantai λ ──
    _hdr("RANTAI λ (urut transformasi)")
    if args.raw:
        for ln in cap.lines:
            print("  " + ln)
    else:
        shown = 0
        for ln in cap.lines:
            if any(mk in ln for mk in _LAM_MARKERS):
                print("  " + ln.strip())
                shown += 1
        if not shown:
            print(_c("  (tak ada baris λ ter-capture — koreksi mungkin tak nyala utk match ini)", "33"))

    # ── 2. Ensemble ──
    pp = res.get("poisson_probs") or {}
    _hdr("ENSEMBLE (λ final → prob)")
    print(f"  λ_home={pp.get('lambda_home')}  λ_away={pp.get('lambda_away')}  "
          f"model={pp.get('model_used')}  exp_margin={pp.get('expected_margin')}")
    p1 = pp.get("p1x2") or {}
    print(f"  p1x2  → Home {p1.get('home')}%  Draw {p1.get('draw')}%  Away {p1.get('away')}%")
    pb = pp.get("p_btts") or {}
    print(f"  pBTTS → Yes {pb.get('yes')}%  No {pb.get('no')}%")
    ou = pp.get("ou_table") or {}
    if "2.5" in ou:
        print(f"  O/U   → Over2.5 {ou.get('2.5')}%  (ladder: " +
              " ".join(f"{k}:{v}" for k, v in sorted(ou.items(), key=lambda x: float(x[0]))[:8]) + ")")
    tops = pp.get("top_scores") or []
    if tops:
        print("  top skor → " + "  ".join(f"{s['score']}={s['prob_pct']}%" for s in tops[:6]))
    if pp.get("dc_source"):
        print(f"  dc_source={pp.get('dc_source')}  nt_anchored={pp.get('nt_market_anchored')}")

    # ── 3. Market ──
    # picks dari res["predictions"][mk] (selalu ada, upcoming & finished);
    # correct di-overlay dari res["backtest"]["markets"] saat finished.
    preds = res.get("predictions") or {}
    bt_mk = (res.get("backtest") or {}).get("markets") or {}
    _hdr("MARKET (pick · conf · edge · reasoning)")
    _any = False
    for mk in _MKT_ORDER:
        td = preds.get(mk) if isinstance(preds.get(mk), dict) else None
        if not td:
            continue
        _any = True
        pick = td.get("prediction") or td.get("side") or "?"
        line = td.get("line")
        pickstr = f"{pick} {line}" if line not in (None, "") else str(pick)
        conf = td.get("confidence")
        reason = (td.get("reasoning") or "").strip()
        # FIX 2026-07-28: kolom ini dulu `_EDGE_RE.search` mentah → menampilkan
        # PHANTOM edge di rezim no-odds (mis. match 22818 tampil +17.4pp padahal
        # reasoning-nya "edge=+0.0% [EU-no-odds]"), dan mengambil token PERTAMA
        # sehingga salah nilai di baris cross-market. Ini instance KEEMPAT dari bug
        # yang sama (market_service, odds_service, ai_analysis_service) — di sini
        # cuma tampilan, tapi tracer yang bohong bikin audit salah arah. Sekarang
        # pakai helper yang sama dgn panel AI (satu definisi "edge ini riil apa tidak").
        _e, _esrc = _edge_from_reasoning(reason, mk)
        edge = "?" if _e is None else f"{_e:+.1f}pp{'~' if _esrc == 'baseline' else ''}"
        gated = "GATED" in reason or "FLOORED" in reason
        corr = (bt_mk.get(mk) or {}).get("correct")
        cmark = "" if corr is None else (_c(" ✓", "32") if corr else _c(" ✗", "31"))
        flag = _c(" [GATED]", "33") if gated else ""
        rshort = reason if len(reason) <= 130 else reason[:127] + "…"
        print(f"  {_c(mk.ljust(15),'1')} {str(pickstr).ljust(13)} "
              f"conf={conf} edge={edge}{cmark}{flag}")
        if rshort:
            print(f"        {_c(rshort,'90')}")
    if not _any:
        print(_c("  (tak ada market — cek readiness gate / error)", "33"))

    # ── 4. Best bet + value bets ──
    _hdr("BEST BET / VALUE")
    bb = res.get("best_bet")
    if isinstance(bb, dict):
        print(f"  best_bet → {_c(bb.get('market'),'1;33')} {bb.get('selection')} "
              f"@ {bb.get('market_odds')}  conf={bb.get('confidence')}")
        if bb.get("stat_argument"):
            print(f"        {_c(bb['stat_argument'][:96],'90')}")
    else:
        print("  best_bet → (none)")
    vbs = res.get("value_bets") or []
    if vbs:
        for v in vbs:
            print(f"  value → {v.get('prediction_type')} {v.get('prediction_value','')} "
                  f"edge={v.get('value_bet_edge')}")
    else:
        print("  value_bets → (none / no-persist)")

    # ── 5. Data quality ──
    dq = res.get("data_quality") or {}
    _hdr("DATA QUALITY")
    print(f"  tier={_c(str(dq.get('tier')).upper(),'1')}  λ_src={dq.get('lambda_source')}  "
          f"mp_min={dq.get('min_matches')}  odds={dq.get('has_odds')}  xg={dq.get('has_xg')}  nb={dq.get('nb_active')}")
    if dq.get("issues"):
        for iss in dq["issues"]:
            print(_c(f"    ⚠ {iss}", "33"))

    # ── 6. Hasil aktual ──
    if finished:
        bt = res.get("backtest") or {}
        _hdr("HASIL AKTUAL")
        print(f"  skor {bt.get('actual_score')}  | benar {bt.get('correct')}/{bt.get('evaluable')} "
              f"({bt.get('accuracy_pct')}%)")

    print(_c(f"\n⏱  {_dur:.2f}s  ({len(cap.lines)} log lines captured)", "90"))


if __name__ == "__main__":
    main()
