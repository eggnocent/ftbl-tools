"""Backtest Premier League musim 2025-26 (data DB = paruh kedua, Jan-Mei 2026).

Paired design per match (LLM off, no-persist):
  LEAKED = backtest normal (TeamStats agregat-musim — overestimate: lihat masa depan)
  PIT    = ?season=PIT (stats point-in-time goals-only — underestimate: tanpa xG/GAP/sc)
Kebenaran produksi ada di antara keduanya.

Output: per-market accuracy, best_bet accuracy + no-bet rate, edge-bucket vs implied
(hanya match ber-odds). JSON lengkap → backtest_pl_2526_results.json.

Jalankan: venv/bin/python -u backtest_pl_2526.py   (butuh backend hidup di :8001)
"""
import json, re, time
from collections import defaultdict

from backend.models.database import SessionLocal, Match, MatchOdds
from league_pit import compute_pit_stats, inject_league_pit, clear_pit_rows
from backtest_league_pit import predict, wilson, report

LEAGUE = "Premier League"
SEASON = "2025-2026"
MIN_PRIOR = 5
_RE = re.compile(r"model=([\d.]+)%\s*vs\s*implied=([\d.]+)%")
MARKETS = ("1x2", "over_under", "asian_handicap", "eu_handicap", "btts", "double_chance")


def _implied_is_real(mk: str, reasoning: str, has_odds: bool) -> bool:
    """Apakah implied di reasoning berasal dari harga pasar RIIL (bukan baseline)?"""
    r = reasoning or ""
    if mk == "btts":
        return "%[mkt]" in r
    if mk == "double_chance":
        return "[mkt]" in r
    if mk == "eu_handicap":  # anchor riil: [dc]/[1x2]/[ah±x.x]; palsu: [const]/[base]
        return ("[const]" not in r) and ("[base]" not in r) and has_odds
    if mk == "asian_handicap":
        return has_odds and "[AH-no-odds" not in r
    # 1x2 & over_under: implied riil bila match punya odds (h2h / ladder totals)
    return has_odds


def collect_full(res, sink_acc, sink_edge, sink_bb, match_id, has_odds):
    if not res:
        return False
    bm = (res.get("backtest") or {}).get("markets") or {}
    for mk in MARKETS:
        ev = bm.get(mk) or {}
        if ev.get("correct") is not None:
            sink_acc[mk].append(bool(ev["correct"]))
            m = _RE.search(ev.get("reasoning") or "")
            gated = "[GATED" in (ev.get("reasoning") or "")
            if m:
                sink_edge.append({
                    "mk": mk, "edge": float(m.group(1)) - float(m.group(2)),
                    "implied": float(m.group(2)), "correct": bool(ev["correct"]),
                    "gated": gated, "match_id": match_id, "has_odds": has_odds,
                    "real_implied": _implied_is_real(mk, ev.get("reasoning"), has_odds),
                })
    bb = res.get("best_bet")
    if bb and bb.get("market"):
        ev = bm.get(bb["market"]) or {}
        sink_bb.append({"market": bb["market"], "selection": bb.get("selection"),
                        "edge": bb.get("edge"), "conf": bb.get("confidence"),
                        "correct": ev.get("correct"), "match_id": match_id,
                        "has_odds": has_odds})
    else:
        sink_bb.append(None)   # no-bet
    return True


def acc_line(name, arr):
    n = len(arr)
    if not n:
        return f"  {name:16s} n=0"
    k = sum(arr)
    p, lo, hi = wilson(k, n)
    return f"  {name:16s} n={n:>4} acc={p}% (W95 {lo}-{hi}%)"


def main():
    db = SessionLocal()
    ms = (db.query(Match)
          .filter(Match.league == LEAGUE, Match.season == SEASON,
                  Match.status == "finished", Match.home_score.isnot(None))
          .order_by(Match.match_date).all())
    odds_ids = {r[0] for r in db.query(MatchOdds.match_id).join(
        Match, MatchOdds.match_id == Match.id).filter(
        Match.league == LEAGUE, Match.season == SEASON).distinct().all()}
    print(f"{LEAGUE} {SEASON}: {len(ms)} finished ({len(odds_ids & {m.id for m in ms})} ber-odds). "
          f"Paired LEAKED vs PIT, LLM off, no-persist.")

    acc = {"LEAKED": defaultdict(list), "PIT": defaultdict(list)}
    edge = {"LEAKED": [], "PIT": []}
    bb = {"LEAKED": [], "PIT": []}
    rows = []
    clear_pit_rows(db)
    cur_key, used, skipped, t0 = None, 0, 0, time.time()

    for i, m in enumerate(ms):
        key = m.match_date.strftime("%Y-%m-%d")
        if key != cur_key:
            clear_pit_rows(db)
            inject_league_pit(db, LEAGUE, m.match_date)
            cur_key = key
        if not compute_pit_stats(db, m.home_team, LEAGUE, m.match_date, MIN_PRIOR) \
           or not compute_pit_stats(db, m.away_team, LEAGUE, m.match_date, MIN_PRIOR):
            skipped += 1
            continue
        _has_odds = m.id in odds_ids
        r_leak = predict(m.id, None)
        r_pit = predict(m.id, "PIT")
        ok1 = collect_full(r_leak, acc["LEAKED"], edge["LEAKED"], bb["LEAKED"], m.id, _has_odds)
        ok2 = collect_full(r_pit, acc["PIT"], edge["PIT"], bb["PIT"], m.id, _has_odds)
        if ok1 and ok2:
            used += 1
            rows.append({"id": m.id, "date": key, "home": m.home_team, "away": m.away_team,
                         "score": f"{m.home_score}-{m.away_score}", "has_odds": m.id in odds_ids})
        if (used + skipped) % 20 == 0:
            print(f"  [{i+1}/{len(ms)}] used={used} skipped={skipped} "
                  f"({(time.time()-t0)/60:.1f}m)", flush=True)

    clear_pit_rows(db)
    print(f"\nDONE: used={used} skipped={skipped} (prior<{MIN_PRIOR}) | {(time.time()-t0)/60:.1f} min")

    out = {"league": LEAGUE, "season": SEASON, "used": used, "skipped": skipped,
           "matches": rows, "accuracy": {}, "best_bet": {}, "edge_picks": {}}
    for arm in ("LEAKED", "PIT"):
        print(f"\n════ {arm} — akurasi per market ════")
        out["accuracy"][arm] = {}
        for mk in MARKETS:
            arr = acc[arm][mk]
            print(acc_line(mk, arr))
            out["accuracy"][arm][mk] = {"n": len(arr), "correct": sum(arr)}
        bbs = [b for b in bb[arm] if b is not None]
        bbe = [b for b in bbs if b.get("correct") is not None]
        nobet = sum(1 for b in bb[arm] if b is None)
        k = sum(1 for b in bbe if b["correct"])
        p, lo, hi = wilson(k, len(bbe)) if bbe else (None, None, None)
        print(f"  {'BEST_BET':16s} n={len(bbe):>4} acc={p}% (W95 {lo}-{hi}%) | "
              f"no-bet {nobet}/{len(bb[arm])} ({nobet/max(1,len(bb[arm]))*100:.0f}%)")
        _bbmkt = defaultdict(lambda: [0, 0])
        for b in bbe:
            _bbmkt[b["market"]][0] += 1
            _bbmkt[b["market"]][1] += b["correct"]
        for mk, (n_, k_) in sorted(_bbmkt.items(), key=lambda x: -x[1][0]):
            print(f"     └ {mk:14s} n={n_:>3} acc={k_/n_*100:.0f}%")
        out["best_bet"][arm] = {"n": len(bbe), "correct": k, "no_bet": nobet,
                                "total": len(bb[arm]), "picks": bbs}
        # Edge buckets — HANYA pick non-gated dgn implied dari harga pasar RIIL
        # (baseline liga/konstanta di-exclude: edge vs baseline bukan edge vs pasar).
        real = [(p["mk"], p["edge"], p["implied"], p["correct"])
                for p in edge[arm] if not p["gated"] and p["real_implied"]]
        report(f"{arm} — edge vs implied PASAR RIIL (non-gated)", real)
        for mk in ("asian_handicap", "over_under", "1x2"):
            sub = [(x[0], x[1], x[2], x[3]) for x in real if x[0] == mk]
            if len(sub) >= 30:
                report(f"{arm} — {mk} saja (implied riil)", sub)
        out["edge_picks"][arm] = edge[arm]

    with open("backtest_pl_2526_results.json", "w") as f:
        json.dump(out, f, ensure_ascii=False, default=str)
    print("\nJSON → backtest_pl_2526_results.json")
    db.close()


if __name__ == "__main__":
    main()
