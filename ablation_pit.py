"""
Ablation leave-one-out di korpus PIT (leak-free, goals-only) — Track 1.

Tujuan: ukur KONTRIBUSI INKREMENTAL tiap koreksi λ. Untuk tiap komponen X,
bandingkan FULL vs FULL−X di MATCH IDENTIK (paired). Komponen "berhak ada" hanya
bila membuangnya MEMPERBURUK skor probabilistik OOS di luar noise (paired
bootstrap CI Δ entirely > 0). Kalau CI lewat 0 / negatif → X = noise / merugikan
→ kandidat dibuang (parsimony).

METRIK (semua GATE-INDEPENDENT — langsung dari poisson_probs, tak tergantung
seleksi market / edge gate, jadi murni ukur kualitas λ):
  • 1x2 log-loss  (3-way, headline — λ langsung → p1x2 via ensemble)
  • 1x2 Brier
  • O/U 2.5 log-loss (binary)
  • BTTS log-loss (binary)
Plus metrik EV sekunder (gate-dependent, dari backtest.markets):
  • realized = win% − implied%  pada pick edge≥5%  (apakah "cari uang"-nya tahan)

DESAIN: in-process (tanpa HTTP / tanpa restart server). Proses ini TERPISAH dari
uvicorn produksi → set os.environ["ABLATE"] aman (audit #2 soal env global di
SERVER produksi, bukan di sini). LLM dimatikan (use_llm_turn1=False) → isolasi λ
math murni + nol biaya OpenAI.

CATATAN KEJUJURAN (Track 2): off_eff/dvi/ibq INERT di PIT karena input-nya
(xG-Understat, sc_*) di-NULL oleh korpus PIT (leaky season-aggregate). Mereka
akan tampil Δ≈0 di sini — itu BUKAN bukti tak berguna, hanya "tak teruji di
goals-only". Validasi mereka via forward holdout (snapshot pre-KO), bukan di sini.

Jalankan:  venv/bin/python -u ablation_pit.py [--limit N] [--leagues "Premier League,Serie A"]
"""
import argparse
import math
import os
import random
import re
import time
from collections import defaultdict

from backend.models.database import SessionLocal, Match, MatchOdds
from backend.scraper.espn import NT_COMPETITIONS
from league_pit import compute_pit_stats, inject_league_pit, clear_pit_rows

_NT = set(NT_COMPETITIONS)
_RE = re.compile(r"model=([\d.]+)%\s*vs\s*implied=([\d.]+)%")
_EPS = 1e-6

# ── Matriks config: FULL + leave-one-out per komponen + dc-off + MINIMAL ──────
# tiap config: ablate=str(env ABLATE), dc_w=float|None, env=dict tambahan.
CONFIGS = [
    ("FULL",          dict(ablate="",            dc_w=None)),
    ("-adj_lambda",   dict(ablate="adj_lambda",  dc_w=None)),
    ("-dc(w=0)",      dict(ablate="",            dc_w=0.0)),
    ("-ha_cal",       dict(ablate="ha_cal",      dc_w=None)),
    ("-league_eff",   dict(ablate="league_eff",  dc_w=None)),
    ("-l5_momentum",  dict(ablate="l5_momentum", dc_w=None)),
    ("-l5_def",       dict(ablate="",            dc_w=None, env={"L5_DEF_MOMENTUM_ENABLED": "false"})),
    ("-rest_adj",     dict(ablate="rest_adj",    dc_w=None)),
    # Track 2 (inert di PIT — disertakan utk sanity Δ≈0):
    ("-off_eff",      dict(ablate="off_eff",     dc_w=None)),
    ("-dvi",          dict(ablate="dvi",         dc_w=None)),
    ("-ibq",          dict(ablate="ibq",         dc_w=None)),
    # Build-up terbalik: hanya raw-goals λ + ensemble (semua koreksi PIT off, dc off):
    ("MINIMAL",       dict(ablate="adj_lambda,ha_cal,league_eff,l5_momentum,rest_adj,off_eff,dvi,ibq",
                          dc_w=0.0, env={"L5_DEF_MOMENTUM_ENABLED": "false"})),
]


def _set_env(cfg):
    os.environ["ABLATE"] = cfg.get("ablate", "")
    # reset env opsional ke default lalu apply override
    os.environ["L5_DEF_MOMENTUM_ENABLED"] = "true"
    for k, v in (cfg.get("env") or {}).items():
        os.environ[k] = v


def _logloss_binary(p, y):
    p = min(1 - _EPS, max(_EPS, p))
    return -(math.log(p) if y else math.log(1 - p))


def predict_inproc(svc, mid, dc_w):
    """In-process PIT predict (goals-only, LLM off, no persist). Return result dict."""
    try:
        return svc.predict_by_match_id(
            mid, backtest=True, use_llm_turn1=False, persist=False, dc_w=dc_w
        )
    except Exception as e:
        return {"error": str(e)}


def extract(res, match):
    """Return (gate-indep metrics dict, list of realized picks) atau None."""
    if not res or "error" in res:
        return None
    pp = res.get("poisson_probs") or {}
    p1 = pp.get("p1x2") or {}
    ou = pp.get("ou_table") or {}
    pb = pp.get("p_btts") or {}
    if not p1 or "2.5" not in ou or not pb:
        return None
    hs, as_ = match.home_score, match.away_score
    # actual outcomes
    act_1x2 = 0 if hs > as_ else (1 if hs == as_ else 2)   # H/D/A index
    act_over = 1 if (hs + as_) > 2.5 else 0
    act_btts = 1 if (hs > 0 and as_ > 0) else 0
    # probs (clamp)
    ph = max(_EPS, p1.get("home", 0) / 100.0)
    pd = max(_EPS, p1.get("draw", 0) / 100.0)
    pa = max(_EPS, p1.get("away", 0) / 100.0)
    s = ph + pd + pa
    ph, pd, pa = ph / s, pd / s, pa / s
    pv = [ph, pd, pa]
    ll_1x2 = -math.log(min(1 - _EPS, max(_EPS, pv[act_1x2])))
    brier = sum((pv[i] - (1 if i == act_1x2 else 0)) ** 2 for i in range(3))
    p_over = ou["2.5"] / 100.0
    p_yes = pb.get("yes", 50) / 100.0
    m = {
        "ll_1x2": ll_1x2,
        "brier": brier,
        "ll_ou": _logloss_binary(p_over, act_over),
        "ll_btts": _logloss_binary(p_yes, act_btts),
    }
    # realized picks (gate-dependent)
    picks = []
    bm = (res.get("backtest") or {}).get("markets") or {}
    for mk in ("over_under", "asian_handicap", "btts"):
        ev = bm.get(mk) or {}
        if ev.get("correct") is None:
            continue
        rm = _RE.search(ev.get("reasoning") or "")
        if not rm:
            continue
        model, implied = float(rm.group(1)), float(rm.group(2))
        picks.append((mk, model - implied, implied, bool(ev["correct"])))
    return m, picks


def wilson_lb(k, n, z=1.96):
    if n == 0:
        return None
    p = k / n
    den = 1 + z * z / n
    c = (p + z * z / (2 * n)) / den
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return round((c - h) * 100, 1)


def paired_bootstrap(deltas, n_boot=2000):
    """CI95 mean(delta) via paired bootstrap. delta>0 ⇒ config lebih buruk dari FULL
    ⇒ komponen yg dibuang BERGUNA."""
    if not deltas:
        return (None, None, None)
    n = len(deltas)
    means = []
    for _ in range(n_boot):
        s = sum(deltas[random.randrange(n)] for _ in range(n)) / n
        means.append(s)
    means.sort()
    return (round(sum(deltas) / n, 4),
            round(means[int(0.025 * n_boot)], 4),
            round(means[int(0.975 * n_boot)], 4))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="batasi jumlah match (0=semua)")
    ap.add_argument("--leagues", type=str, default="", help="filter liga (koma)")
    ap.add_argument("--min-prior", type=int, default=5)
    args = ap.parse_args()

    db = SessionLocal()
    from backend.services.prediction_service import PredictionService

    # korpus: match finished ber-odds (spreads/totals/btts), non-NT
    ids = [r[0] for r in db.query(MatchOdds.match_id).join(Match, MatchOdds.match_id == Match.id)
           .filter(Match.status == "finished", Match.home_score.isnot(None),
                   MatchOdds.market.in_(["spreads", "totals", "btts"])).distinct().all()]
    oms = [m for m in db.query(Match).filter(Match.id.in_(ids)).all()
           if m.league not in _NT and m.match_date]
    if args.leagues:
        keep = {x.strip() for x in args.leagues.split(",")}
        oms = [m for m in oms if m.league in keep]
    oms.sort(key=lambda m: (m.league, m.match_date))

    clear_pit_rows(db)
    # data[config_name][match_id] = metrics dict ; picks[config_name] = [...]
    data = {name: {} for name, _ in CONFIGS}
    picks = {name: [] for name, _ in CONFIGS}

    cur_key = None
    used = skipped = 0
    t0 = time.time()
    n_total = len(oms) if not args.limit else min(args.limit, len(oms))
    print(f"Korpus domestik ber-odds: {len(oms)} (proses {n_total}). "
          f"{len(CONFIGS)} config × match, LLM off, in-process PIT...\n")

    for i, m in enumerate(oms):
        if args.limit and used >= args.limit:
            break
        key = (m.league, m.match_date.strftime("%Y-%m-%d"))
        if key != cur_key:
            clear_pit_rows(db)
            inject_league_pit(db, m.league, m.match_date)
            cur_key = key
        if (not compute_pit_stats(db, m.home_team, m.league, m.match_date, args.min_prior)
                or not compute_pit_stats(db, m.away_team, m.league, m.match_date, args.min_prior)):
            skipped += 1
            continue

        ok = True
        per_cfg = {}
        for name, cfg in CONFIGS:
            _set_env(cfg)
            svc = PredictionService(db, read_season="PIT")
            res = predict_inproc(svc, m.id, cfg.get("dc_w"))
            ext = extract(res, m)
            if ext is None:
                ok = False
                break
            per_cfg[name] = ext
        if not ok:
            skipped += 1
            continue

        for name, (metr, pk) in per_cfg.items():
            data[name][m.id] = metr
            picks[name].extend(pk)
        used += 1
        if used % 50 == 0:
            print(f"  [{i+1}/{len(oms)}] used={used} skipped={skipped} "
                  f"({(time.time()-t0)/60:.1f}m)")

    clear_pit_rows(db)
    os.environ.pop("ABLATE", None)
    print(f"\nDONE: used={used} skipped={skipped} | {(time.time()-t0)/60:.1f} min\n")

    if used == 0:
        print("Tak ada match yg lolos — cek korpus/odds/min-prior."); return

    # ── Tabel ringkas per config (rata-rata absolut) ──
    full_ids = set(data["FULL"].keys())
    print(f"{'config':14s} {'n':>5s} {'ll_1x2':>8s} {'brier':>7s} {'ll_ou':>7s} "
          f"{'ll_btts':>8s} | {'realized@e≥5 (n, LB)':>26s}")
    for name, _ in CONFIGS:
        ids_c = full_ids & set(data[name].keys())  # paired set
        n = len(ids_c)
        if not n:
            continue
        ll1 = sum(data[name][i]["ll_1x2"] for i in ids_c) / n
        br = sum(data[name][i]["brier"] for i in ids_c) / n
        llo = sum(data[name][i]["ll_ou"] for i in ids_c) / n
        llb = sum(data[name][i]["ll_btts"] for i in ids_c) / n
        sub = [p for p in picks[name] if p[1] >= 5]
        ns = len(sub)
        if ns:
            k = sum(1 for p in sub if p[3])
            imp = sum(p[2] for p in sub) / ns
            real = f"{(k/ns*100 - imp):+.1f}pp (n={ns}, LB={wilson_lb(k,ns)}%)"
        else:
            real = "—"
        print(f"{name:14s} {n:>5} {ll1:>8.4f} {br:>7.4f} {llo:>7.4f} {llb:>8.4f} | {real:>26s}")

    # ── Leave-one-out: paired Δ(ll_1x2) vs FULL (headline decision metric) ──
    print(f"\nPaired Δ ll_1x2 vs FULL  (Δ>0 ⇒ buang komponen MEMPERBURUK ⇒ komponen BERGUNA)")
    print(f"{'config':14s} {'n':>5s} {'mean Δ':>9s} {'CI95':>22s}   verdict")
    for name, _ in CONFIGS:
        if name == "FULL":
            continue
        ids_c = full_ids & set(data[name].keys())
        deltas = [data[name][i]["ll_1x2"] - data["FULL"][i]["ll_1x2"] for i in ids_c]
        mean, lo, hi = paired_bootstrap(deltas)
        if mean is None:
            continue
        if lo is not None and lo > 0:
            verdict = "KEEP (komponen menambah skill)"
        elif hi is not None and hi < 0:
            verdict = "CUT — JUSTRU MERUGIKAN"
        else:
            verdict = "CUT? — noise (CI lewat 0)"
        print(f"{name:14s} {len(deltas):>5} {mean:>+9.4f} [{lo:+.4f},{hi:+.4f}]   {verdict}")

    print("\nCatatan: -off_eff/-dvi/-ibq diharapkan Δ≈0 di PIT (input leaky di-NULL) "
          "→ uji forward, bukan di sini (Track 2).")


if __name__ == "__main__":
    main()
