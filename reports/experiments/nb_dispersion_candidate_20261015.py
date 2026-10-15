"""Kandidat lanjutan: var = phi_tim * lambda (dispersi tim sendiri), bukan floor datar.

Reuse harness agent (/tmp/nb_guard_walkforward.py) supaya metrik sebanding:
- rule_variances di-monkeypatch untuk kind baru 'team_dispersion'
- status quo & floor dihitung jalur yang sama (base.calculate)
Diagnostik tambahan (bukan milik agent): insidensi trigger Cacat #5 (lambda >= var),
insidensi anchor NT, dan distribusi phi_tim menurut ukuran sampel.
"""
from __future__ import annotations

import importlib.util
import json
import math
import random
from collections import Counter, defaultdict
from pathlib import Path

_BASE_CANDIDATES = ("/tmp/nb_guard_walkforward.py",
                    "reports/experiments/nb_guard_walkforward_20261015_base.py")
_BASE = next((p for p in _BASE_CANDIDATES if Path(p).exists()), None)
if _BASE is None:
    raise SystemExit("base harness nb_guard_walkforward.py tidak ditemukan")
spec = importlib.util.spec_from_file_location("nb_base", _BASE)
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)

from backend.models.database import Match, OuReplaySnapshot, SessionLocal  # noqa: E402
from backend.core.ou_evidence import entry_status  # noqa: E402

DATE = "20261015"
OUT = Path("reports/experiments")
JOUT = OUT / f"nb_dispersion_candidate_{DATE}.json"
MOUT = OUT / f"nb_dispersion_candidate_{DATE}.md"
SEED = 20261015
PRIMARY_TARGET = (281, 0.0406, 1.1926)
SECONDARY_TARGET = (301, 0.0247, 1.2635)

# ─── 1. builder baris (salinan seleksi agent + field dispersi tim) ───────────


def _upstream(data, payload):
    return (data.get("_ou_upstream_inputs") or payload.get("upstream_inputs") or {})


def build_rows():
    raw, eligible = 0, []
    with SessionLocal() as db:
        query = (db.query(OuReplaySnapshot, Match)
                 .join(Match, Match.id == OuReplaySnapshot.match_id)
                 .order_by(Match.match_date, OuReplaySnapshot.captured_at, OuReplaySnapshot.id)
                 .yield_per(1))
        for snapshot, match in query:
            raw += 1
            payload = snapshot.payload or {}
            inputs = payload.get("selector_inputs") or {}
            data = inputs.get("poisson_data") or {}
            if entry_status(match.match_date, snapshot.captured_at, snapshot.captured_at, "PREMATCH") != "VALID":
                continue
            if match.status != "finished" or match.home_score is None or match.away_score is None:
                continue
            lh, la = base.finite_pos(data.get("lambda_home")), base.finite_pos(data.get("lambda_away"))
            if lh is None or la is None or not isinstance(data.get("total_distribution"), dict):
                continue
            up = _upstream(data, payload)
            hs, as_ = up.get("home_stats") or {}, up.get("away_stats") or {}
            nh, na = base.n_value(hs.get("matches_played")), base.n_value(as_.get("matches_played"))
            market = inputs.get("market_odds") or {}
            implied = bool((market.get("totals") or {}).get("implied_over") is not None
                           or (market.get("btts") or {}).get("implied_yes") is not None)
            eligible.append({
                "snapshot_id": snapshot.id, "match_id": match.id, "captured_at": snapshot.captured_at,
                "kickoff": match.match_date, "league": match.league,
                "total": int(match.home_score + match.away_score),
                "btts": int(match.home_score > 0 and match.away_score > 0),
                "lh": lh, "la": la,
                "vh": base.finite_pos(data.get("var_home")), "va": base.finite_pos(data.get("var_away")),
                "nh": nh, "na": na, "n": min(nh, na) if nh and na else base.n_value((data.get("offeff_pit_v1") or {}).get("n_matches_for_variance")),
                "implied_market": implied,
                "frozen_distribution": {str(k): float(v) for k, v in data["total_distribution"].items()},
                "frozen_btts_yes": float((data.get("p_btts") or {}).get("yes", 0.0)) / 100.0,
                "is_cup": bool(inputs.get("cup_context") or inputs.get("uefa_phase_policy")),
                "is_nt": bool(data.get("nt_market_anchored")) or "national" in (match.league or "").lower(),
                "nt_anchored": bool(data.get("nt_market_anchored")),
                # field baru untuk kandidat dispersi tim
                "phi_h": _phi(hs), "phi_a": _phi(as_),
                "var_home_raw": hs.get("var_goals_home"), "var_away_raw": as_.get("var_goals_away"),
                "avg_h": hs.get("avg_goals_for"), "avg_a": as_.get("avg_goals_for"),
            })
    latest = {}
    for row in eligible:
        cur = latest.get(row["match_id"])
        if cur is None or (row["captured_at"], row["snapshot_id"]) > (cur["captured_at"], cur["snapshot_id"]):
            latest[row["match_id"]] = row
    return raw, eligible, sorted(latest.values(), key=lambda r: (r["kickoff"], r["match_id"]))


def _phi(stats):
    """Dispersi tim sendiri: var_goals_overall / avg_goals_for (pasangan satu baris)."""
    var = base.finite_pos(stats.get("var_goals_overall"))
    avg = base.finite_pos(stats.get("avg_goals_for"))
    if var is None or avg is None:
        return None
    return var / avg


# ─── 2. monkeypatch rule_variances: tambah 'team_dispersion' ─────────────────

_orig_rule_variances = base.rule_variances


def rule_variances(row, rule):
    if rule["kind"] != "team_dispersion":
        return _orig_rule_variances(row, rule)
    if row["vh"] is None or row["va"] is None:
        return None, None, "fallback_status_quo"
    phi_pop = rule["phi_pop"]
    k = rule["k"]
    n = row["n"]
    out = []
    for side_lambda, side_phi, side_n in ((row["lh"], row["phi_h"], row["nh"]), (row["la"], row["phi_a"], row["na"])):
        if side_phi is None or not side_n:
            return None, None, "fallback_status_quo"
        phi = side_phi if k == 0 else (side_n * side_phi + k * phi_pop) / (side_n + k)
        phi = max(rule["clip_lo"], phi)
        out.append(phi * side_lambda)
    return out[0], out[1], None


base.rule_variances = rule_variances


# ─── 3. grid + walk-forward (logika fold identik agent) ─────────────────────


def grid():
    specs = [{"name": "A_status_quo", "kind": "status_quo"}]
    for phi in (1.10, 1.25, 1.40):
        specs.append({"name": f"B_floor_phi_{phi:.2f}", "kind": "floor", "phi": phi})
    for phi_pop in (1.10, 1.25):
        for k in (0, 3, 8, 20):
            specs.append({"name": f"F_team_phipop_{phi_pop:.2f}_k_{k}", "kind": "team_dispersion",
                          "phi_pop": phi_pop, "k": k, "clip_lo": 1.0})
    return specs


def statics(rows, specs):
    return {s["name"]: [(r, base.calculate(r, s)) for r in rows] for s in specs}


def best_spec(prior, stat, specs):
    if not prior:
        return None
    scored = []
    for s in specs:
        vals = [stat[s["name"]][i][1]["total_logloss"] for i in prior if not stat[s["name"]][i][1]["invalid"]]
        score = base.mean(vals) if len(vals) == len(prior) else math.inf
        scored.append((score, s["name"], s))
    return min(scored)[2]


def walk_forward(rows, baseline, stat, specs):
    outcomes, choices, prior = [], [], []
    groups = defaultdict(list)
    for i, row in enumerate(rows):
        groups[row["kickoff"]].append(i)
    for kickoff in sorted(groups):
        choice = best_spec(prior, stat, specs)
        for i in groups[kickoff]:
            if choice is None:
                outcomes.append(baseline[i])
                choices.append({"choice": "A_status_quo_no_prior", "match_id": rows[i]["match_id"]})
            else:
                outcomes.append(stat[choice["name"]][i])
                choices.append({"choice": choice["name"], "match_id": rows[i]["match_id"]})
        prior.extend(groups[kickoff])
    return outcomes, choices


def cluster_bootstrap(outcomes, baseline, rounds=5000):
    by_match = defaultdict(list)
    for (r, x), (_, b) in zip(outcomes, baseline):
        if not x["invalid"] and not b["invalid"]:
            by_match[r["match_id"]].append((x, b))
    keys = sorted(by_match)
    if len(keys) < 2:
        return None
    rng = random.Random(SEED)
    out = {k: [] for k in ("total_logloss", "total_brier", "btts_brier")}
    for _ in range(rounds):
        draw = [p for _ in keys for p in by_match[rng.choice(keys)]]
        for metric in out:
            out[metric].append(base.mean([x[metric] - b[metric] for x, b in draw]))
    return {m: {"delta": base.mean(v), "ci95": [sorted(v)[int(.025 * rounds)], sorted(v)[int(.975 * rounds) - 1]]}
            for m, v in out.items()}


# ─── 4. diagnostik (bukan bagian harness agent) ─────────────────────────────


def diagnostics(rows):
    both = any_ = 0
    by_group = defaultdict(lambda: [0, 0])
    anchored = 0
    for r in rows:
        trig_h = r["vh"] is not None and r["lh"] >= r["vh"]
        trig_a = r["va"] is not None and r["la"] >= r["va"]
        grp = "nt" if r["is_nt"] else ("cup" if r["is_cup"] else "domestic")
        by_group[grp][0] += int(trig_h or trig_a)
        by_group[grp][1] += 1
        both += int(trig_h and trig_a)
        any_ += int(trig_h or trig_a)
        anchored += int(r["nt_anchored"])
    phi_by_n = defaultdict(list)
    for r in rows:
        for phi, n in ((r["phi_h"], r["nh"]), (r["phi_a"], r["na"])):
            if phi is not None and n:
                phi_by_n[min(n, 10)].append(phi)
    phi_summary = {}
    for n, vals in sorted(phi_by_n.items()):
        vals = sorted(vals)
        phi_summary[str(n)] = {"n": len(vals), "p10": round(vals[int(.1 * len(vals))], 3),
                               "median": round(vals[len(vals) // 2], 3), "p90": round(vals[int(.9 * len(vals))], 3)}
    return {"trigger_any_side": any_, "trigger_both_sides": both, "n": len(rows),
            "by_group": {k: {"triggered": v[0], "n": v[1]} for k, v in sorted(by_group.items())},
            "nt_market_anchored_rows": anchored,
            "phi_by_sample_n": phi_summary}


# ─── 5. runner ──────────────────────────────────────────────────────────────


def evaluate(rows, label, stat=None):
    specs = grid()
    stat = stat if stat is not None else statics(rows, specs)
    baseline = [(r, base.calculate(r, {"name": "A_status_quo", "kind": "status_quo"})) for r in rows]
    wf, choices = walk_forward(rows, baseline, stat, specs)
    result = {"label": label, "n": len(rows), "metrics": {}, "diagnostics": diagnostics(rows)}
    for s in specs:
        outs = stat[s["name"]]
        m = base.metrics(outs, baseline if s["kind"] != "status_quo" else None)
        if m["status"] == "OK":
            m["slices"] = base.stratified(outs, baseline)
        result["metrics"][s["name"]] = m
    m = base.metrics(wf, baseline)
    m["slices"] = base.stratified(wf, baseline)
    m["fold_counts"] = dict(Counter(c["choice"] for c in choices))
    result["metrics"]["WALK_FORWARD_best_of_grid"] = m
    result["_wf"], result["_baseline"] = wf, baseline
    return result


def main():
    raw, eligible, primary = build_rows()
    secondary = eligible
    p_stats = statics(primary, grid())
    s_stats = statics(secondary, grid())
    # cek baris identitas: kohort harus sama dengan agent
    for label, rows, (n, mu, var) in (("primary", primary, PRIMARY_TARGET), ("secondary", secondary, SECONDARY_TARGET)):
        z = [(r["total"] - r["lh"] - r["la"]) / math.sqrt(r["lh"] + r["la"]) for r in rows]
        mz, vz = base.mean(z), base.pvar(z)
        if len(rows) != n or abs(mz - mu) > .001 or abs(vz - var) > .001:
            raise SystemExit(f"BASELINE_MISMATCH {label}: n={len(rows)} mean={mz:.4f} var={vz:.4f}")
    p, s = evaluate(primary, "Primer", p_stats), evaluate(secondary, "Sekunder", s_stats)
    pb = cluster_bootstrap(p["_wf"], p["_baseline"])
    sb = cluster_bootstrap(s["_wf"], s["_baseline"])
    report = {"experiment": f"nb_dispersion_candidate_{DATE}", "raw_snapshots": raw,
              "primary": p, "secondary": s, "bootstrap_walk_forward": {"primary": pb, "secondary": sb},
              "phi_by_sample_n_primary": p["diagnostics"]["phi_by_sample_n"],
              "trigger_primary": p["diagnostics"], "trigger_secondary": s["diagnostics"]}
    OUT.mkdir(parents=True, exist_ok=True)
    JOUT.write_text(json.dumps(_strip(report), indent=2, sort_keys=True) + "\n")
    MOUT.write_text(markdown(report))
    print(json.dumps({"primary_n": len(primary), "secondary_n": len(secondary),
                      "trigger_primary": p["diagnostics"]["trigger_any_side"],
                      "trigger_both": p["diagnostics"]["trigger_both_sides"],
                      "by_group": p["diagnostics"]["by_group"],
                      "nt_anchored": p["diagnostics"]["nt_market_anchored_rows"],
                      "json": str(JOUT)}, indent=2))


def _outs_for(res, name):
    return []


def _strip(v):
    if isinstance(v, dict):
        return {k: _strip(x) for k, x in v.items() if not str(k).startswith("_")}
    if isinstance(v, list):
        return [_strip(x) for x in v]
    return v


def markdown(report):
    p, s = report["primary"], report["secondary"]
    L = [f"# Kandidat dispersi-tim (lanjutan NB guard) — {DATE}", "",
         "Metodologi identik harness `nb_guard_walkforward_20261015` (kohort, fold, metrik). Yang baru:",
         "kandidat `F` memakai dispersi tim sendiri (`var_goals_overall / avg_goals_for`) dikalikan λ sisi,",
         "bukan φ populasi datar; φ_pop hanya dipakai sebagai lantai/target shrinkage. Semua input dibaca",
         "dari payload beku (PIT-safe).", ""]
    L += ["## Hasil (statis, seluruh kohort)", "",
          "| kandidat | Primer n=%d | Sekunder n=%d |" % (p["n"], s["n"]), "|---|---|---|"]
    for name in p["metrics"]:
        def c(m):
            if m["status"] != "OK":
                return "undefined"
            sw = m.get("switches") or {}
            return (f"LL={m['total_logloss']:.4f}; Br={m['total_brier']:.4f}; BTTS={m['btts_brier']:.4f}; "
                    f"P→NB={sw.get('poisson_to_nb', 0)}; z={m['z_mean']:.3f}/{m['z_variance']:.3f}")
        L.append(f"| {name} | {c(p['metrics'][name])} | {c(s['metrics'][name])} |")
    L += ["", "## Diagnostik trigger (λ ≥ var, kondisi repair 'Cacat #5')", ""]
    for label, d in (("Primer", report["trigger_primary"]), ("Sekunder", report["trigger_secondary"])):
        L.append(f"- {label}: λ≥var di **{d['trigger_any_side']}/{d['n']}** baris "
                 f"(kedua sisi {d['trigger_both_sides']}); per grup: "
                 + ", ".join(f"{k}={v['triggered']}/{v['n']}" for k, v in d["by_group"].items())
                 + f"; baris ber-anchor NT: {d['nt_market_anchored_rows']}")
    L += ["", "## Dispersi tim sendiri per ukuran sampel (Primer, φ=var_o/avg_goals)", "",
          "| n (dipotong ≤10) | jml | p10 | median | p90 |", "|---|---:|---:|---:|---:|"]
    for n, v in report["phi_by_sample_n_primary"].items():
        L.append(f"| {n} | {v['n']} | {v['p10']} | {v['median']} | {v['p90']} |")
    L += ["", "## Reliability klaim biner O/U (walk-forward terbaik)", ""]
    for cohort in (p, s):
        m = cohort["metrics"]["WALK_FORWARD_best_of_grid"]
        L += [f"### {cohort['label']}", "", "| band | n | pred | hit |", "|---|---:|---:|---:|"]
        for row in m.get("reliability", []):
            L.append(f"| {row['band']} | {row['n']} | {row['mean_pred'] if row['mean_pred'] is None else round(row['mean_pred'],4)} "
                     f"| {row['hit_rate'] if row['hit_rate'] is None else round(row['hit_rate'],4)} |")
        L += ["", f"fold pilihan: `{json.dumps(m.get('fold_counts', {}), sort_keys=True)}`", ""]
    L += ["", "## Bootstrap (berpasangan, clustered per fixture, walk-forward terbaik)", "",
          "```json", json.dumps(report["bootstrap_walk_forward"], indent=2), "```",
          "", "## Slice diskriminatif (walk-forward terbaik)", "",
          "| kohort / slice | n | Δ LL | Δ Brier | Δ BTTS |", "|---|---:|---:|---:|---:|"]
    for cohort in (p, s):
        for name, m in cohort["metrics"]["WALK_FORWARD_best_of_grid"].get("slices", {}).items():
            d = m.get("delta_vs_status_quo") or {}
            f = lambda x: "—" if x is None else f"{x:.4f}"  # noqa: E731
            L.append(f"| {cohort['label']} / {name} | {m.get('n', 0)} | {f(d.get('total_logloss'))} "
                     f"| {f(d.get('total_brier'))} | {f(d.get('btts_brier'))} |")
    L += ["", "## Reproduce", "", "```bash",
          "PYTHONPATH=. ./venv/bin/python reports/experiments/nb_dispersion_candidate_20261015.py",
          "```", "",
          "Skrip ini memuat modul basis harness agen (`nb_guard_walkforward.py`, eksperimen",
          "`nb_guard_walkforward_20261015`) dari `/tmp` bila ada, jika tidak dari salinan",
          "`reports/experiments/nb_guard_walkforward_20261015_base.py` (verbatim). Status quo dan",
          "kohort memakai seleksi yang sama; kandidat `B_floor_*` direproduksi di sini sebagai kontrol."]
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    main()
