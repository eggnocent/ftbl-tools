"""
Backtest 200 matches berdasarkan confidence level:
  - LOW RISK   (100 match): confidence >= 0.66
  - MEDIUM RISK (75 match): confidence 0.62–0.65
  - HIGH RISK   (25 match): confidence < 0.62

Match dipilih otomatis dari DB (finished + ada prediksi AH),
diurutkan terbaru dulu per bucket.

Pakai: python -u backtest_25.py [--league "Premier League"]
"""
import argparse
import time
import json
import threading
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed

parser = argparse.ArgumentParser()
parser.add_argument("--league",      type=str,  default=None,  help="Filter liga (e.g. 'Premier League')")
parser.add_argument("--forebet",     action="store_true",       help="Hanya match yang ada Forebet data")
parser.add_argument("--per-league",  type=int,  default=None,  help="Mode per-liga: ambil N match dari 4 liga utama")
parser.add_argument("--llm",         action="store_true",       help="Aktifkan LLM Turn 1 saat backtest (default: off)")
parser.add_argument("--ids",         type=str,  default=None,  help="Comma-separated match IDs, bypass bucket filtering (e.g. '123,456,789')")
args = parser.parse_args()

API          = "http://localhost:8001/api"
POLL_INTERVAL = 5     # detik antar poll
TIMEOUT       = 600   # maks detik per match (lebih lama jika LLM aktif)
BATCH_SIZE    = 1     # single GPU — hanya 1 LLM request sekaligus

MARKETS = ["asian_handicap", "btts", "over_under", "1x2", "eu_handicap"]
MARKET_LABELS = {
    "asian_handicap": "AH",
    "btts":           "BTTS",
    "over_under":     "O/U",
    "1x2":            "1X2",
    "eu_handicap":    "EU HDP",
}

# ── Bucket thresholds ─────────────────────────────────────────────────────────
BUCKETS = [
    ("LOW",     40, lambda c: c >= 0.66),
    ("MEDIUM",  25, lambda c: 0.62 <= c < 0.66),
    ("HIGH",    15, lambda c: c < 0.62),
]


_TOP4_LEAGUES = [
    "Premier League", "Championship",
    "La Liga",
    "Bundesliga", "2. Bundesliga",
    "Ligue 1",
    "Serie A", "Serie B",
]


def _dedup_rows(rows) -> dict[int, float]:
    """Deduplikasi by (home, away, date), ambil confidence tertinggi."""
    seen: dict[tuple, tuple] = {}
    for mid, home, away, mdate, bb_json in rows:
        try:
            bb = json.loads(bb_json) if isinstance(bb_json, str) else (bb_json or {})
            conf = float(bb.get("confidence") or 0)
        except (ValueError, TypeError, AttributeError):
            conf = 0.0
        if conf <= 0:
            continue
        key = (home.lower(), away.lower(), str(mdate)[:10])
        if key not in seen or conf > seen[key][1]:
            seen[key] = (mid, conf)
    return {mid: conf for mid, conf in seen.values()}


def load_match_ids() -> list[tuple[int, str]]:
    """
    Query DB: finished matches dengan prediksi AH + confidence.

    Mode --ids "1,2,3"  : langsung pakai match IDs ini, bypass bucket filtering.
    Mode --per-league N : ambil N match terbaru per liga dari _TOP4_LEAGUES.
    Mode default        : ambil match per confidence bucket (LOW/MEDIUM/HIGH).
    """
    from backend.models.database import SessionLocal, Match, Prediction
    from sqlalchemy import desc

    # ── Mode --ids: bypass semua filtering ────────────────────────────────────
    if args.ids:
        ids = [int(x.strip()) for x in args.ids.split(",") if x.strip().isdigit()]
        print(f"  --ids mode: {len(ids)} match IDs", flush=True)
        return [(mid, "IDS") for mid in ids]

    db = SessionLocal()
    try:
        base_filter = [
            Match.status == "finished",
            Match.home_score.isnot(None),
            Prediction.prediction_type == "asian_handicap",
            Match.best_bet.isnot(None),
        ]
        if args.forebet:
            base_filter.append(Match.forebet_data.isnot(None))

        if args.per_league:
            # ── Mode per-liga ──────────────────────────────────────────────
            leagues = [args.league] if args.league else _TOP4_LEAGUES
            result = []
            for liga in leagues:
                rows = (
                    db.query(Match.id, Match.home_team, Match.away_team, Match.match_date, Match.best_bet)
                    .join(Prediction, Match.id == Prediction.match_id)
                    .filter(*base_filter, Match.league == liga)
                    .order_by(desc(Match.match_date))
                    .all()
                )
                unique = _dedup_rows(rows)
                # Ambil N terbaru (sudah sorted by date desc)
                taken = list(unique.keys())[:args.per_league]
                for mid in taken:
                    result.append((mid, liga[:3].upper()))  # label singkat, e.g. "PRE"
                print(f"  {liga}: {len(taken)} match dipilih (dari {len(unique)} unik)", flush=True)
            return result

        else:
            # ── Mode bucket (default) ──────────────────────────────────────
            q = (
                db.query(Match.id, Match.home_team, Match.away_team, Match.match_date, Match.best_bet)
                .join(Prediction, Match.id == Prediction.match_id)
                .filter(*base_filter)
            )
            if args.league:
                q = q.filter(Match.league == args.league)
            rows = q.order_by(desc(Match.match_date)).all()
            unique = _dedup_rows(rows)

            result = []
            for label, n, pred in BUCKETS:
                bucket = sorted(
                    [(mid, c) for mid, c in unique.items() if pred(c)],
                    key=lambda x: -x[1],
                )[:n]
                for mid, _ in bucket:
                    result.append((mid, label))
            return result
    finally:
        db.close()


# ── Poisson suggestion dari TeamStats ────────────────────────────────────────
def _get_poisson_suggestion(home_team: str, away_team: str, league: str) -> dict | None:
    """
    Hitung arah Poisson untuk 1X2 dan O/U 2.5 dari TeamStats DB.
    Return: {home, draw, away, pick_1x2, p_over25, pick_ou} atau None.
    """
    from backend.models.database import SessionLocal, TeamStats
    from backend.core.math.poisson import _poisson_prob

    db = SessionLocal()
    try:
        ts_h = db.query(TeamStats).filter(
            TeamStats.team_name == home_team,
            TeamStats.league == league,
        ).first()
        ts_a = db.query(TeamStats).filter(
            TeamStats.team_name == away_team,
            TeamStats.league == league,
        ).first()
        if not ts_h or not ts_a:
            return None

        lam_h = float(ts_h.xg_per_match or ts_h.avg_goals_for or 1.3)
        lam_a = float(ts_a.xg_per_match or ts_a.avg_goals_for or 1.1)

        ph = pd = pa = p_over25 = 0.0
        for i in range(8):
            for j in range(8):
                p = _poisson_prob(i, lam_h) * _poisson_prob(j, lam_a)
                if i > j:    ph += p
                elif i == j: pd += p
                else:        pa += p
                if i + j > 2.5:
                    p_over25 += p

        pick_1x2 = "Home" if ph == max(ph, pd, pa) else ("Draw" if pd == max(ph, pd, pa) else "Away")
        pick_ou  = "Over 2.5" if p_over25 > 0.5 else "Under 2.5"

        return {
            "home": round(ph, 3), "draw": round(pd, 3), "away": round(pa, 3),
            "pick_1x2": pick_1x2,
            "p_over25": round(p_over25, 3),
            "pick_ou": pick_ou,
            "lam_h": round(lam_h, 2), "lam_a": round(lam_a, 2),
        }
    finally:
        db.close()


# ── Thread-safe print ─────────────────────────────────────────────────────────
_print_lock = threading.Lock()

def _pprint(*args, **kwargs):
    with _print_lock:
        print(*args, **kwargs)


# ── Backtest satu match ───────────────────────────────────────────────────────
def backtest_one(idx: int, total: int, mid: int, bucket: str) -> dict | None:
    try:
        m = requests.get(f"{API}/matches/{mid}", timeout=10).json()
    except Exception as e:
        _pprint(f"[{idx:3d}/{total}] ID {mid} — fetch error: {e}\n", flush=True)
        return None

    home         = m.get("home_team", "?")
    away         = m.get("away_team", "?")
    league       = m.get("league", "?")
    home_score   = m.get("home_score") or 0
    away_score   = m.get("away_score") or 0
    score        = f"{home_score}-{away_score}"
    best_bet_mkt = (m.get("best_bet") or {}).get("market")

    # Hasil aktual untuk perbandingan
    actual_1x2 = "Home" if home_score > away_score else ("Draw" if home_score == away_score else "Away")
    actual_ou  = "Over 2.5" if (home_score + away_score) > 2.5 else "Under 2.5"

    # Poisson suggestion dari TeamStats
    poisson = _get_poisson_suggestion(home, away, league)

    _pprint(f"[{idx:3d}/{total}] [{bucket:6}] {home} vs {away}", flush=True)
    _pprint(f"            {league} | Aktual: {score}", flush=True)

    try:
        _llm_param = "&use_llm_turn1=true" if getattr(args, "llm", False) else ""
        # persist=true: backtest_25 = regenerasi korpus AccuracyLog yang DISENGAJA
        # (default backtest kini no-persist — isolasi dari state produksi)
        r = requests.post(f"{API}/predict/{mid}?backtest=true&persist=true{_llm_param}", timeout=10)
        r.raise_for_status()
        task_id = r.json()["task_id"]
    except Exception as e:
        _pprint(f"[{idx:3d}/{total}] ✗ trigger error: {e}\n", flush=True)
        return None

    t0 = time.time()
    start = time.time()
    while time.time() - start < TIMEOUT:
        time.sleep(POLL_INTERVAL)
        try:
            s = requests.get(f"{API}/predict/task/{task_id}", timeout=10).json()
        except Exception:
            continue

        if s.get("status") == "done":
            result   = s.get("result")
            elapsed  = round(time.time() - t0)
            bt       = (result or {}).get("backtest")
            if not bt:
                _pprint(f"[{idx:3d}/{total}] Tidak ada backtest data\n", flush=True)
                return None

            markets   = bt.get("markets", {})

            # Baca best_bet dari hasil prediksi BARU (sudah difilter), bukan dari DB lama
            best_bet_mkt = ((result or {}).get("best_bet") or {}).get("market") or best_bet_mkt

            # Best bet result — 1 sampel per match
            bb_md      = markets.get(best_bet_mkt) if best_bet_mkt else None
            bb_correct = bb_md["correct"] if bb_md else None

            # LLM picks
            llm_1x2 = (markets.get("1x2") or {}).get("predicted", "?")
            llm_ou  = (markets.get("over_under") or {}).get("predicted", "?")

            # Normalisasi O/U ke "Over 2.5" / "Under 2.5" untuk perbandingan
            llm_ou_norm = "Over 2.5" if str(llm_ou).startswith("Over") else "Under 2.5"

            # Poisson vs LLM comparison
            p_vs_l = None
            if poisson:
                agree_1x2 = llm_1x2 == poisson["pick_1x2"]
                agree_ou  = llm_ou_norm == poisson["pick_ou"]
                p_vs_l = {
                    "poisson_1x2": poisson["pick_1x2"],
                    "llm_1x2":     llm_1x2,
                    "agree_1x2":   agree_1x2,
                    "poisson_1x2_correct": poisson["pick_1x2"] == actual_1x2,
                    "llm_1x2_correct":     llm_1x2 == actual_1x2,
                    "poisson_ou":  poisson["pick_ou"],
                    "llm_ou":      llm_ou_norm,
                    "agree_ou":    agree_ou,
                    "poisson_ou_correct": poisson["pick_ou"] == actual_ou,
                    "llm_ou_correct":     llm_ou_norm == actual_ou,
                    "lam_h": poisson["lam_h"], "lam_a": poisson["lam_a"],
                    "p_home": poisson["home"], "p_draw": poisson["draw"], "p_away": poisson["away"],
                    "p_over25": poisson["p_over25"],
                }

            lines = []
            for mkt in MARKETS:
                md = markets.get(mkt)
                if not md:
                    continue
                icon  = "✓" if md["correct"] is True else ("✗" if md["correct"] is False else "~")
                label = MARKET_LABELS.get(mkt, mkt)
                bb_tag = " ★" if mkt == best_bet_mkt else ""
                lines.append(f"            {icon} {label:<8} {md['predicted']:<22} conf={int((md['confidence'] or 0)*100)}%{bb_tag}")

            # Poisson vs LLM log
            if p_vs_l:
                agree_tag_1x2 = "AGREE" if p_vs_l["agree_1x2"] else "DIVERGE"
                agree_tag_ou  = "AGREE" if p_vs_l["agree_ou"]  else "DIVERGE"
                lines.append(
                    f"            ── Poisson λ {p_vs_l['lam_h']}/{p_vs_l['lam_a']} │ "
                    f"1X2: P={p_vs_l['poisson_1x2']}({p_vs_l['p_home']:.0%}H/{p_vs_l['p_draw']:.0%}D/{p_vs_l['p_away']:.0%}A) "
                    f"L={p_vs_l['llm_1x2']} [{agree_tag_1x2}] actual={actual_1x2}"
                )
                lines.append(
                    f"            ── O/U 2.5:  P={p_vs_l['poisson_ou']}({p_vs_l['p_over25']:.0%}) "
                    f"L={p_vs_l['llm_ou']} [{agree_tag_ou}] actual={actual_ou}"
                )

            bb_icon = "✓" if bb_correct is True else ("✗" if bb_correct is False else "~")
            bb_label = MARKET_LABELS.get(best_bet_mkt, best_bet_mkt or "?")
            lines.append(f"            → Best Bet ({bb_label}): {bb_icon}  [{elapsed}s]\n")
            _pprint("\n".join(lines), flush=True)

            return {
                "match_id":        mid,
                "match":           f"{home} vs {away}",
                "league":          league,
                "score":           score,
                "bucket":          bucket,
                "markets":         markets,
                "best_bet_market": best_bet_mkt,
                "bb_correct":      bb_correct,
                "poisson_vs_llm":  p_vs_l,
            }

        if s.get("status") == "error":
            _pprint(f"[{idx:3d}/{total}] ✗ task error: {s.get('error')}\n", flush=True)
            return None

    _pprint(f"[{idx:3d}/{total}] ✗ timeout ({TIMEOUT}s)\n", flush=True)
    return None


# ── Main ──────────────────────────────────────────────────────────────────────
def run():
    print("\nMemuat match IDs dari DB...", flush=True)
    match_list = load_match_ids()
    total = len(match_list)

    counts = {}
    for _, b in match_list:
        counts[b] = counts.get(b, 0) + 1
    print(f"  LOW={counts.get('LOW',0)}  MEDIUM={counts.get('MEDIUM',0)}  HIGH={counts.get('HIGH',0)}", flush=True)

    print(f"\n{'='*68}", flush=True)
    print(f"  BACKTEST {total} MATCHES  —  batch {BATCH_SIZE} paralel", flush=True)
    print(f"{'='*68}\n", flush=True)

    results = []
    indexed = list(enumerate(match_list, 1))

    for batch_start in range(0, total, BATCH_SIZE):
        batch = indexed[batch_start: batch_start + BATCH_SIZE]
        with ThreadPoolExecutor(max_workers=BATCH_SIZE) as ex:
            futures = {
                ex.submit(backtest_one, idx, total, mid, bucket): (idx, mid)
                for idx, (mid, bucket) in batch
            }
            for fut in as_completed(futures):
                res = fut.result()
                if res:
                    results.append(res)

    # ── Ringkasan global ──────────────────────────────────────────────────────
    print(f"\n{'='*68}", flush=True)
    print(f"  RINGKASAN  ({len(results)} matches selesai dari {total})", flush=True)
    print(f"{'='*68}", flush=True)

    # ── Per-market breakdown (informatif) ────────────────────────────────────
    per_market: dict[str, dict] = {}
    for row in results:
        for mkt, md in row["markets"].items():
            if mkt not in per_market:
                per_market[mkt] = {"correct": 0, "evaluable": 0}
            if md["correct"] is not None:
                per_market[mkt]["evaluable"] += 1
                if md["correct"]:
                    per_market[mkt]["correct"] += 1

    print(f"\n  {'Market':<20} {'Benar':>7}  {'Acc':>5}  Bar", flush=True)
    print(f"  {'-'*55}", flush=True)
    for mkt in MARKETS:
        d = per_market.get(mkt)
        if not d or d["evaluable"] == 0:
            print(f"  {MARKET_LABELS.get(mkt,mkt):<20} —", flush=True)
            continue
        acc = round(d["correct"] / d["evaluable"] * 100)
        bar = "█" * (acc // 5) + "░" * (20 - acc // 5)
        print(f"  {MARKET_LABELS.get(mkt,mkt):<20} {d['correct']:3d}/{d['evaluable']:3d}  {acc:3d}%  {bar}", flush=True)

    # ── Best Bet accuracy (1 sampel per match) ────────────────────────────────
    bb_win  = sum(1 for r in results if r["bb_correct"] is True)
    bb_lose = sum(1 for r in results if r["bb_correct"] is False)
    bb_push = sum(1 for r in results if r["bb_correct"] is None)
    bb_eval = bb_win + bb_lose
    bb_acc  = round(bb_win / bb_eval * 100) if bb_eval else 0
    bb_bar  = "█" * (bb_acc // 5) + "░" * (20 - bb_acc // 5)
    print(f"\n  {'BEST BET (1 per match)':<20} {bb_win:3d}/{bb_eval:3d}  {bb_acc:3d}%  {bb_bar}  ({bb_push} push)", flush=True)
    print(f"{'='*68}\n", flush=True)

    # ── Best Bet per bucket ───────────────────────────────────────────────────
    print(f"  BEST BET AKURASI PER RISK BUCKET", flush=True)
    print(f"  {'-'*55}", flush=True)
    for bucket in ["LOW", "MEDIUM", "HIGH"]:
        br = [r for r in results if r["bucket"] == bucket]
        bw = sum(1 for r in br if r["bb_correct"] is True)
        bl = sum(1 for r in br if r["bb_correct"] is False)
        bp = sum(1 for r in br if r["bb_correct"] is None)
        be = bw + bl
        ba = round(bw / be * 100) if be else 0
        print(f"  {bucket:<10} {bw:3d}/{be:3d}  {ba:3d}%  ({bp} push)  ({len(br)} matches)", flush=True)

    # ── Best Bet per market type ──────────────────────────────────────────────
    print(f"\n  BEST BET — DISTRIBUSI MARKET", flush=True)
    print(f"  {'-'*55}", flush=True)
    bb_by_mkt: dict[str, dict] = {}
    for row in results:
        mkt = row["best_bet_market"] or "unknown"
        if mkt not in bb_by_mkt:
            bb_by_mkt[mkt] = {"win": 0, "lose": 0, "push": 0}
        if row["bb_correct"] is True:
            bb_by_mkt[mkt]["win"] += 1
        elif row["bb_correct"] is False:
            bb_by_mkt[mkt]["lose"] += 1
        else:
            bb_by_mkt[mkt]["push"] += 1
    for mkt, d in sorted(bb_by_mkt.items(), key=lambda x: -(x[1]["win"]+x[1]["lose"])):
        ev = d["win"] + d["lose"]
        ac = round(d["win"] / ev * 100) if ev else 0
        label = MARKET_LABELS.get(mkt, mkt)
        print(f"  {label:<10} {d['win']:3d}/{ev:3d}  {ac:3d}%  ({d['push']} push)", flush=True)

    print(f"{'='*68}\n", flush=True)

    # ── Poisson vs LLM — 1X2 & O/U ──────────────────────────────────────────
    pvl = [r["poisson_vs_llm"] for r in results if r.get("poisson_vs_llm")]
    if pvl:
        print(f"  POISSON vs LLM — INVESTIGASI 1X2 & O/U", flush=True)
        print(f"  {'-'*68}", flush=True)

        # 1X2
        ag1   = [p for p in pvl if p["agree_1x2"]]
        dis1  = [p for p in pvl if not p["agree_1x2"]]
        ag1_acc  = round(sum(p["llm_1x2_correct"] for p in ag1)  / len(ag1)  * 100) if ag1  else 0
        dis1_acc = round(sum(p["llm_1x2_correct"] for p in dis1) / len(dis1) * 100) if dis1 else 0
        poi1_acc = round(sum(p["poisson_1x2_correct"] for p in pvl) / len(pvl) * 100)
        llm1_acc = round(sum(p["llm_1x2_correct"] for p in pvl) / len(pvl) * 100)
        print(f"\n  1X2:", flush=True)
        print(f"    Poisson solo acc        : {poi1_acc}%  ({sum(p['poisson_1x2_correct'] for p in pvl)}/{len(pvl)})", flush=True)
        print(f"    LLM solo acc            : {llm1_acc}%  ({sum(p['llm_1x2_correct'] for p in pvl)}/{len(pvl)})", flush=True)
        print(f"    LLM AGREE Poisson ({len(ag1):2d}x): {ag1_acc}%  acc saat LLM=Poisson", flush=True)
        print(f"    LLM DIVERGE      ({len(dis1):2d}x): {dis1_acc}%  acc saat LLM≠Poisson", flush=True)

        # Distribusi diverge
        div_cases = [(p["poisson_1x2"], p["llm_1x2"], p["llm_1x2_correct"]) for p in dis1]
        from collections import Counter
        div_ct = Counter(f"P={p}→L={l}" for p, l, _ in div_cases)
        if div_ct:
            print(f"    Pola diverge: {dict(div_ct)}", flush=True)

        # O/U
        agou  = [p for p in pvl if p["agree_ou"]]
        disou = [p for p in pvl if not p["agree_ou"]]
        agou_acc  = round(sum(p["llm_ou_correct"] for p in agou)  / len(agou)  * 100) if agou  else 0
        disou_acc = round(sum(p["llm_ou_correct"] for p in disou) / len(disou) * 100) if disou else 0
        poiou_acc = round(sum(p["poisson_ou_correct"] for p in pvl) / len(pvl) * 100)
        llmou_acc = round(sum(p["llm_ou_correct"] for p in pvl) / len(pvl) * 100)
        print(f"\n  O/U 2.5:", flush=True)
        print(f"    Poisson solo acc        : {poiou_acc}%  ({sum(p['poisson_ou_correct'] for p in pvl)}/{len(pvl)})", flush=True)
        print(f"    LLM solo acc            : {llmou_acc}%  ({sum(p['llm_ou_correct'] for p in pvl)}/{len(pvl)})", flush=True)
        print(f"    LLM AGREE Poisson ({len(agou):2d}x): {agou_acc}%  acc saat LLM=Poisson", flush=True)
        print(f"    LLM DIVERGE      ({len(disou):2d}x): {disou_acc}%  acc saat LLM≠Poisson", flush=True)

        print(f"\n{'='*68}\n", flush=True)

    # ── Detail AH ─────────────────────────────────────────────────────────────
    print(f"\n  DETAIL — AH", flush=True)
    print(f"  {'Match':<38} {'Pred':<22} {'Score':<8} {'Bucket':<8} OK", flush=True)
    print(f"  {'-'*85}", flush=True)
    for row in results:
        md = row["markets"].get("asian_handicap")
        if not md:
            continue
        icon = "✓" if md["correct"] is True else ("✗" if md["correct"] is False else "~")
        print(f"  {row['match']:<38} {md['predicted']:<22} {row['score']:<8} {row['bucket']:<8} {icon}", flush=True)

    # ── Simpan JSON ───────────────────────────────────────────────────────────
    league_slug = args.league.lower().replace(" ", "_") if args.league else "all"
    forebet_slug = "_forebet" if args.forebet else ""
    out_path = f"logs/backtest_results_{league_slug}{forebet_slug}.json"
    try:
        with open(out_path, "w") as f:
            json.dump({
                "results":    results,
                "per_market": per_market,
                "best_bet": {
                    "win": bb_win, "lose": bb_lose, "push": bb_push,
                    "evaluable": bb_eval, "accuracy": bb_acc,
                },
                "best_bet_by_market": bb_by_mkt,
                "buckets": {
                    b: {
                        "matches":  len([r for r in results if r["bucket"] == b]),
                        "bb_win":   sum(1 for r in results if r["bucket"] == b and r["bb_correct"] is True),
                        "bb_lose":  sum(1 for r in results if r["bucket"] == b and r["bb_correct"] is False),
                        "bb_push":  sum(1 for r in results if r["bucket"] == b and r["bb_correct"] is None),
                    }
                    for b in ["LOW", "MEDIUM", "HIGH"]
                },
            }, f, indent=2)
        print(f"\n  Hasil tersimpan di {out_path}", flush=True)
    except Exception:
        pass


if __name__ == "__main__":
    run()
