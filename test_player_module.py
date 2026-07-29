"""
Sanity tests player_module (follow-up #5). Plain asserts — pytest tak terpasang.
Sintetik (tanpa DB) supaya deterministik + cepat. Run:

    PYTHONPATH=. venv/bin/python test_player_module.py

Tests: cap, sparse, no-op, star-absence, symmetry, leakage(expected_minutes).
"""
import json
from types import SimpleNamespace

from backend.core.math.player_module import (
    compute_player_module, player_features, _expected_minutes, _CLAMP,
)

_PASS = _FAIL = 0


def check(name, cond, detail=""):
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  ✅ {name}")
    else:
        _FAIL += 1
        print(f"  ❌ {name}  {detail}")


def mk(name, pos, minutes, apps, npxg90=0.0, xa90=0.0, league="Premier League"):
    ss = {"non_penalty_xg": {"per90": npxg90}, "expected_assists": {"per90": xa90}}
    return {"player_name": name, "position": pos, "minutes": minutes, "appearances": apps,
            "league": league, "season_stats_json": json.dumps(ss), "recent_matches_json": "[]"}


def squad(players):
    """player dict → row-like (SimpleNamespace) utk baseline skuad."""
    out = []
    for p in players:
        out.append(SimpleNamespace(
            player_name=p["player_name"], position=p["position"], league=p.get("league"),
            minutes=p["minutes"], appearances=p["appearances"],
            season_stats_json=p["season_stats_json"], recent_matches_json="[]",
            xg_pg=None, xa_pg=None))
    return out


def full_xi(npxg90=0.3, league="Premier League", prefix="P"):
    """11 starter regular (minutes tinggi) — 1 GK, 4 DEF, 3 MID, 3 FWD."""
    xi = [mk(f"{prefix}_GK", "GK", 2700, 30, 0, 0, league)]
    xi += [mk(f"{prefix}_DEF{i}", "DEF", 2700, 30, 0.03, 0.03, league) for i in range(4)]
    xi += [mk(f"{prefix}_MID{i}", "MID", 2700, 30, 0.15, 0.20, league) for i in range(3)]
    xi += [mk(f"{prefix}_FWD{i}", "FWD", 2700, 30, npxg90, 0.10, league) for i in range(3)]
    for p in xi:
        p["is_starting"] = True
    return xi


def as_lineup(xi, missing=None):
    return xi + (missing or [])


# ── 1. CAP TEST ───────────────────────────────────────────────────────────────
print("\n[1] cap test — multiplier ∈ [0.95, 1.05] utk input ekstrem")
xi_huge = full_xi(npxg90=5.0)          # serang gila
xi_zero = full_xi(npxg90=0.0)
sq = squad(full_xi(npxg90=0.3))         # baseline normal
for label, xi in (("att sangat tinggi", xi_huge), ("att sangat rendah", xi_zero)):
    pm = compute_player_module("H", "A", as_lineup(xi), as_lineup(full_xi()),
                               sq, squad(full_xi()))
    for s in ("home", "away"):
        m = pm[f"{s}_player_lambda_multiplier"]
        check(f"{label} [{s}] {m} dalam cap", _CLAMP[0] <= m <= _CLAMP[1], f"m={m}")
        for vk, vm in pm["shadow_variants"][s].items():
            check(f"{label} [{s}] varian {vk}={vm} dalam cap", _CLAMP[0] <= vm <= _CLAMP[1], f"{vm}")


# ── 2. SPARSE TEST ──────────────────────────────────────────────────────────────
print("\n[2] sparse test — coverage rendah TIDAK inject ke λ")
xi_sparse = [mk(f"S{i}", "MID", 90, 1, 0.05, 0.05) for i in range(11)]   # menit tipis
for p in xi_sparse:
    p["is_starting"] = True
pm = compute_player_module("H", "A", as_lineup(xi_sparse), as_lineup(full_xi()),
                           squad(xi_sparse), squad(full_xi()))
hs = pm["home"]
check("sparse status bukan ACTIVE", hs["status"] != "ACTIVE", hs["status"])
check("sparse injected_into_lambda=False", hs["injected_into_lambda"] is False)
check("sparse coverage < 0.75", hs["coverage_score"] < 0.75, hs["coverage_score"])
check("debug note = informational", pm["debug"]["home"]["contributors_note"] ==
      "informational only, not injected into lambda")


# ── 3. NO-OP TEST ───────────────────────────────────────────────────────────────
print("\n[3] no-op test — XI = baseline skuad → multiplier ≈ 1.0")
xi = full_xi()
pm = compute_player_module("H", "A", as_lineup(xi), as_lineup(full_xi()),
                           squad(xi), squad(full_xi()))   # skuad == starters
for s in ("home", "away"):
    m = pm[f"{s}_player_lambda_multiplier"]
    check(f"no-op [{s}] mult≈1.0 ({m})", abs(m - 1.0) <= 0.005, f"m={m}")


# ── 4. STAR-ABSENCE TEST ─────────────────────────────────────────────────────────
print("\n[4] star-absence — striker kunci absen → λ tim turun / λ lawan naik")
xi_base = full_xi()
star = mk("STAR", "FWD", 2700, 30, npxg90=1.2, xa90=0.4)   # bintang absen (bukan starting)
star["is_starting"] = False
sq_with_star = squad(full_xi() + [star])     # bintang ADA di skuad (baseline tahu dia kuat)
pm_no_star = compute_player_module("H", "A", as_lineup(xi_base, [star]), as_lineup(full_xi()),
                                   sq_with_star, squad(full_xi()))
pm_full = compute_player_module("H", "A", as_lineup(xi_base), as_lineup(full_xi()),
                                sq_with_star, squad(full_xi()))
m_absent = pm_no_star["home_player_lambda_multiplier"]
m_present = pm_full["home_player_lambda_multiplier"]
check(f"striker absen → λ HOME turun ({m_absent} < {m_present})", m_absent < m_present,
      f"absent={m_absent} present={m_present}")
check(f"home missing_att_loss > 0 ({pm_no_star['missing_att_loss']['home']})",
      pm_no_star["missing_att_loss"]["home"] > 0)

# DEF kunci absen → λ LAWAN naik (opp_def term), syarat coverage tim≥0.5
key_def = mk("KEYDEF", "DEF", 2700, 30, 0.05, 0.05)
key_def["is_starting"] = False
sq_def = squad(full_xi() + [key_def])
pm_def_out = compute_player_module("H", "A", as_lineup(full_xi(), [key_def]), as_lineup(xi_base),
                                   sq_def, squad(xi_base))
# away λ harus naik krn home (lawan-nya) kehilangan defender
check(f"DEF home absen → λ AWAY naik ({pm_def_out['away_player_lambda_multiplier']} > 1.0)",
      pm_def_out["away_player_lambda_multiplier"] > 1.0,
      f"away={pm_def_out['away_player_lambda_multiplier']}")


# ── 5. SYMMETRY TEST ─────────────────────────────────────────────────────────────
print("\n[5] symmetry — data sparse satu sisi TIDAK merusak sisi lain")
xi_sp = [mk(f"X{i}", "MID", 60, 1, 0.05, 0.05) for i in range(11)]
for p in xi_sp:
    p["is_starting"] = True
xi_good = full_xi()
# away mult saat home sparse  vs  away mult saat home normal-tanpa-missing
pm_sp = compute_player_module("H", "A", as_lineup(xi_sp), as_lineup(xi_good),
                              squad(xi_sp), squad(xi_good))
pm_norm = compute_player_module("H", "A", as_lineup(xi_good), as_lineup(xi_good),
                                squad(xi_good), squad(xi_good))
# opp terms di-gate coverage lawan≥0.5 → home sparse (<0.5) tak boleh ubah away own-delta
check("away own att_delta sama (home sparse tak bocor ke away)",
      pm_sp["away"]["att_delta_z"] == pm_norm["away"]["att_delta_z"],
      f"{pm_sp['away']['att_delta_z']} vs {pm_norm['away']['att_delta_z']}")
check("away mult finite & dalam cap saat home sparse",
      _CLAMP[0] <= pm_sp["away_player_lambda_multiplier"] <= _CLAMP[1])
check("home sparse tetap diproses (status di-set, tak crash)",
      pm_sp["home"]["status"] in ("PROMPT_ONLY", "LOW_CONFIDENCE", "SKIPPED"),
      pm_sp["home"]["status"])


# ── 6. LEAKAGE TEST (expected_minutes) ───────────────────────────────────────────
print("\n[6] leakage — expected_minutes dari historical role, bukan menit aktual match")
f_reg = player_features(mk("REG", "FWD", 2700, 30, 0.5))     # 90 min/match historis
f_rot = player_features(mk("ROT", "FWD", 900, 20, 0.5))      # 45 min/match (rotasi)
em_reg_pred, src_reg = _expected_minutes(f_reg, is_confirmed=False)
em_rot_pred, src_rot = _expected_minutes(f_rot, is_confirmed=False)
# sumber kini ber-sufiks asal estimasi menit ("historical_role:match_log" /
# ":season_proxy") — cek prefix, sufiksnya observabilitas match-log FotMob.
check("predicted XI → source=historical_role", src_reg.startswith("historical_role"), src_reg)
check("regular: exp_min≈90 dari historis", abs(em_reg_pred - 90.0) < 1e-6, em_reg_pred)
check("rotasi: exp_min≈45 (tercermin, bukan 90 buta)", abs(em_rot_pred - 45.0) < 1e-6, em_rot_pred)
em_reg_conf, src_conf = _expected_minutes(f_reg, is_confirmed=True)
check("confirmed XI → source=confirmed_xi", src_conf.startswith("confirmed_xi"), src_conf)
check("exp_min ∈ [0,90] selalu (tak ada nilai > 90)", 0 <= em_rot_pred <= 90 and 0 <= em_reg_conf <= 90)
# leak-safe: tak ada field yg mengintip menit match yg diprediksi (hanya season agg + log NT historis)


# ── 7. BENCH REPLACEMENT TEST ────────────────────────────────────────────────────
print("\n[7] bench — missing-loss diukur vs pengganti bangku (bench kuat → loss kecil)")
xi_b = full_xi()
star_out = mk("STAR2", "FWD", 2700, 30, npxg90=1.2, xa90=0.4)
star_out["is_starting"] = False
sq_b = squad(full_xi() + [star_out])
# tanpa bench info
pm_nobench = compute_player_module("H", "A", as_lineup(xi_b, [star_out]), as_lineup(full_xi()),
                                   sq_b, squad(full_xi()))
# dengan bench: striker pengganti KUAT
strong_sub = mk("SUPERSUB", "FWD", 1800, 25, npxg90=1.0, xa90=0.3)
strong_sub["is_starting"] = False
pm_bench = compute_player_module("H", "A", as_lineup(xi_b, [star_out]), as_lineup(full_xi()),
                                 sq_b, squad(full_xi()),
                                 home_bench_players=[strong_sub])
loss_nb = pm_nobench["missing_att_loss"]["home"]
loss_b = pm_bench["missing_att_loss"]["home"]
check(f"bench kuat → missing-loss lebih kecil ({loss_b} < {loss_nb})", loss_b < loss_nb,
      f"bench={loss_b} nobench={loss_nb}")
check("n_bench tercatat (=1)", pm_bench["home"]["n_bench"] == 1, pm_bench["home"]["n_bench"])
check("bench_strength terisi", pm_bench["home"]["bench_strength"] is not None)
check("bench_by_pos punya FWD", "FWD" in pm_bench["home"]["bench_by_pos"])
# λ tim turun lebih sedikit saat bench kuat (loss kecil → penalti kecil)
check(f"λ HOME bench-kuat ≥ λ HOME tanpa-bench ({pm_bench['home_player_lambda_multiplier']} ≥ {pm_nobench['home_player_lambda_multiplier']})",
      pm_bench["home_player_lambda_multiplier"] >= pm_nobench["home_player_lambda_multiplier"])


print(f"\n{'='*50}\nHASIL: {_PASS} PASS / {_FAIL} FAIL")
raise SystemExit(1 if _FAIL else 0)
