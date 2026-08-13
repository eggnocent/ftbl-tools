"""
Player module — feature vector kaya + role-aware impact + REPLACEMENT DELTA →
capped/gated/auditable λ modifier (per-tim) + shadow-variant logging.

Prinsip: JANGAN pakai kekuatan ABSOLUT pemain (double-count team-xG). Hitung DELTA:
impact pemain vs baseline posisi di skuad tim. Untuk WC, club stats = PRIOR kekuatan
pemain, di-pakai dalam bentuk DELTA. **CAVEAT (follow-up #1):** delta TIDAK sepenuhnya
meng-cancel level liga — skuad NT berisi pemain dari liga berbeda (Embolo Ligue 1 vs
rekan Bundesliga/MLS), jadi baseline campur-liga. Karena itu `adjusted_player_impact`
= att_impact × league_strength_factor disiapkan (factor default 1.0, schema-ready) agar
nanti impact bisa di-rescale ke referensi umum sebelum delta. NT recent form di-report
terpisah (jangan samakan Eredivisie 1:1 dgn WC).

Output: feature vector per pemain (+ league_strength_factor/source_confidence/
competition_tier/adjusted_player_impact) + role impact + replacement delta +
expected-minutes (leak-safe) contribution + lineup multiplier (cap ±5%) + status per-tim
+ shadow variants (team_only/missing_only/lineup_delta/full) + debug top-contributors.
Konstanta v1 — TUNABLE (belum dikalibrasi; validasi forward via harness_player_module.py).
"""
import json
import math
import os
from datetime import datetime, timezone

# ── shrinkage / skala ────────────────────────────────────────────────────────
_W_MIN_DENOM = 900.0
_TOUCHES_SCALE = 50.0
_FINISH_SHRINK = 0.25         # bobot goals−xG (finishing noise → shrink keras)
_SCALE_ATT_DELTA = 0.45
_SCALE_MISS_ATT = 0.30
_SCALE_MISS_DEF = 0.50
# baseline att-impact/90 per posisi (cold-start bila skuad tipis)
_POS_BASELINE = {"FWD": 0.40, "MID": 0.15, "DEF": 0.05, "GK": 0.01}
_DEF_WEIGHT = {"GK": 1.0, "DEF": 0.8, "MID": 0.35, "FWD": 0.0}
# bobot kontribusi SERANG (untuk λ-for) per role — npxG + assist + sentuhan
_ATT_ROLE = {"FWD": (1.00, 0.50, 0.10), "MID": (0.75, 0.70, 0.05),
             "DEF": (0.35, 0.35, 0.00), "GK": (0.0, 0.0, 0.0)}
# beta multiplier
_BETA_ATT, _BETA_MISS_ATT, _BETA_OPP_DEF, _BETA_GK = 0.05, 0.04, 0.04, 0.03
_CLAMP = (0.95, 1.05)
# status threshold
_ACT_COVERAGE, _ACT_RELIABILITY, _ACT_ATT_DATA = 0.75, 0.50, 4
_LOW_COVERAGE = 0.50
# kompetisi NT (utk pisahkan club vs NT form dari match-log)
_NT_LEAGUE_HINTS = ("world cup", "friendl", "nations league", "qualific", "euro",
                    "copa", "cup of nations", "asian cup", "confederations", "gold cup")

# ── match-log FotMob (`recent_matches_json`) ─────────────────────────────────
# Aset: 234.108 entry / 6.800 pemain, 100% ber-`matchDate` → PIT-able. Field per
# entry: minutesPlayed, onBench, goals, assists, ratingProps.rating, leagueName.
# TIDAK ADA xG per-match → form di sini berbasis rating/menit, BUKAN xG; karena
# itu dipakai sebagai modifier kecil ber-shrink, bukan pengganti npxG musim.
_LOG_WINDOW = 6               # jumlah laga terakhir (pra-cutoff) untuk menit & form
_LOG_MIN_FOR_MINUTES = 3      # di bawah ini → jatuh ke proxy musim (lama)
_LOG_MIN_FOR_FORM = 4         # form butuh sampel lebih tebal daripada menit
# Skala form DIUKUR dari korpus, bukan ditebak: SD dari (rata-rata rating jendela
# 6 laga − rata-rata musim) = 0.329 di 5.228 pemain / 151.399 entry ber-rating
# (p5/p95 = −0.54/+0.51). Jadi z di sini benar-benar z-score, bukan angka arbitrer.
# SD rating antar-laga mentah 0.71 — yang relevan untuk form adalah SD RATA-RATA
# jendela, jauh lebih kecil karena rata-rata meredam noise per-laga.
_SCALE_RATING = 0.329
_FORM_PER_SD = 0.06           # penyesuaian att_impact per 1 SD form (pra-shrink)
_FORM_MAX_ADJ = 0.10          # pengaman keras ±10%; dgn slope di atas praktis tak binding
_FORM_SHRINK_N = 6.0          # shrink form ke 0 saat sampel tipis: n/(n+k)
# Kill-switch: 0 = matikan seluruh jalur match-log (kembali ke perilaku pra-2026-07-29).
_LOG_FEATURES_ON = os.environ.get("PLAYER_MODULE_MATCHLOG", "1") != "0"

# ── #1 league strength / competition tier (schema-ready; default 1.0) ─────────
# CATATAN: nilai SENGAJA default 1.0 — belum ada koefisien tervalidasi. Mengisi
# faktor "asal" = fabrikasi yg meracuni delta. Tabel di-stub kosong; isi setelah
# kalibrasi (mis. dari rating liga UEFA/Elo). _league_strength() return 1.0 sampai itu.
_LEAGUE_STRENGTH: dict[str, float] = {}     # substring nama liga → faktor (kosong = semua 1.0)
_TOP5_HINTS = ("premier league", "laliga", "la liga", "serie a", "bundesliga", "ligue 1")
_SECOND_HINTS = ("championship", "laliga 2", "serie b", "2. bundesliga", "ligue 2",
                 "eredivisie", "primeira", "liga portugal")


def _league_strength(league: str | None) -> float:
    lg = (league or "").lower()
    for k, v in _LEAGUE_STRENGTH.items():
        if k in lg:
            return float(v)
    return 1.0


def _competition_tier(league: str | None) -> str:
    lg = (league or "").lower()
    if any(h in lg for h in _NT_LEAGUE_HINTS):
        return "nt"
    if any(h in lg for h in _TOP5_HINTS):
        return "top5"
    if any(h in lg for h in _SECOND_HINTS):
        return "second"
    return "other" if lg else "unknown"


def _source_confidence(p: dict, has_deep: bool, apps: float) -> float:
    """Keyakinan DATA (bukan skala impact). Deep season stats + cukup apps → tinggi."""
    if not has_deep:
        return 0.3
    if apps >= 5:
        return 1.0
    if apps >= 2:
        return 0.6
    return 0.4


def _pos_group(position: str | None) -> str:
    p = (position or "").upper()
    if p in ("G", "GK") or "KEEPER" in p:
        return "GK"
    if p in ("D", "DEF", "CB", "LB", "RB", "FB") or "BACK" in p:
        return "DEF"
    if p in ("F", "FW", "FWD", "ST", "CF") or "STRIKER" in p or "WING" in p or "FORWARD" in p:
        return "FWD"
    return "MID"


def _season(p):
    try:
        return json.loads(p.get("season_stats_json") or "{}")
    except Exception:
        return {}


def _p90(ss, key, fallback=None):
    s = ss.get(key)
    return s.get("per90") if isinstance(s, dict) else fallback


def _val(ss, key):
    s = ss.get(key)
    return s.get("value") if isinstance(s, dict) else None


# ── match-log: parse + guard point-in-time ───────────────────────────────────

def _as_utc(value) -> datetime | None:
    """Normalisasi ke datetime aware UTC. Naive di-asumsikan UTC (konvensi DB)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _parse_match_log(p: dict) -> list[dict]:
    """Entry match-log yang ber-tanggal valid, diurut TERBARU dulu.

    FotMob mengirim urutan desc, tapi kita urutkan ulang sendiri — mengandalkan
    urutan provider untuk logika PIT itu asumsi yang tak terverifikasi per-baris.
    """
    try:
        log = json.loads(p.get("recent_matches_json") or "[]")
    except Exception:
        return []
    if not isinstance(log, list):
        return []
    out = []
    for entry in log:
        if not isinstance(entry, dict):
            continue
        when = _as_utc((entry.get("matchDate") or {}).get("utcTime"))
        if when is None:
            continue                      # tanpa tanggal → tak bisa dijamin PIT → buang
        out.append({**entry, "_dt": when})
    out.sort(key=lambda e: e["_dt"], reverse=True)
    return out


def _log_before(log: list[dict], cutoff: datetime | None, want_nt: bool | None) -> list[dict]:
    """Entry SEBELUM cutoff (leak-free), opsional disaring kompetisi NT vs klub.

    cutoff None = tak ada konteks tanggal → kembalikan kosong, JANGAN pakai log
    apa adanya: itu persis jalur yang membuat form NT lama bocor look-ahead.
    """
    if not log or cutoff is None:
        return []
    picked = []
    for entry in log:
        if entry["_dt"] >= cutoff:
            continue                      # laga di hari-H/sesudahnya = look-ahead
        if want_nt is not None:
            is_nt = any(h in (entry.get("leagueName") or "").lower()
                        for h in _NT_LEAGUE_HINTS)
            if is_nt is not want_nt:
                continue
        picked.append(entry)
    return picked


def _entry_rating(entry: dict) -> float | None:
    """Rating laga; 0/None = TIDAK DINILAI (mis. pemain cadangan), bukan nilai nol."""
    rating = (entry.get("ratingProps") or {}).get("rating")
    try:
        value = float(rating)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _expected_minutes_from_log(entries: list[dict]) -> tuple[float, int] | None:
    """E[menit] = rata-rata menit N laga terakhir (entry bangku = 0 → rotasi ikut terhitung).

    CAVEAT: pemain yang absen total (cedera/suspensi) TIDAK muncul sebagai entry
    0-menit — ketidaktersediaan tak terlihat di log. Tidak dikoreksi di sini karena
    estimator ini hanya dipakai untuk pemain yang SUDAH ada di lineup hari ini.
    """
    window = entries[:_LOG_WINDOW]
    if len(window) < _LOG_MIN_FOR_MINUTES:
        return None
    total = 0.0
    for entry in window:
        try:
            total += max(0.0, min(120.0, float(entry.get("minutesPlayed") or 0)))
        except (TypeError, ValueError):
            pass
    return round(min(90.0, total / len(window)), 1), len(window)


def _form_adjustment(entries: list[dict], season_avg_rating) -> dict:
    """Penyesuaian att_impact dari form rating terakhir vs rata-rata musim.

    Sengaja berbasis RATING, bukan gol: log tak memuat xG per-laga, dan gol mentah
    = noise finishing (modul ini justru meng-shrink goals−xG dengan `_FINISH_SHRINK`).
    Di-shrink n/(n+k) lalu di-clamp ±`_FORM_MAX_ADJ` — form pemain itu mean-reverting,
    jadi bobotnya kecil dan auditable, bukan pengganti baseline musim.

    Kalibrasi: z = deviasi / 0.329 (1 SD empiris jendela-6), lalu `_FORM_PER_SD`
    6% per SD. Pemain p95 (dev +0.51 → z 1.55, shrink 0.5) ≈ +4.7% impact.
    """
    blank = {"form_factor": 1.0, "form_z": None, "form_n": 0, "form_avg_rating": None}
    try:
        baseline = float(season_avg_rating)
    except (TypeError, ValueError):
        return blank
    if baseline <= 0:
        return blank
    ratings = [r for r in (_entry_rating(e) for e in entries[:_LOG_WINDOW]) if r is not None]
    if len(ratings) < _LOG_MIN_FOR_FORM:
        return blank
    recent = sum(ratings) / len(ratings)
    z = (recent - baseline) / _SCALE_RATING
    shrunk = z * (len(ratings) / (len(ratings) + _FORM_SHRINK_N))
    factor = 1.0 + max(-_FORM_MAX_ADJ, min(_FORM_MAX_ADJ, shrunk * _FORM_PER_SD))
    return {
        "form_factor": round(factor, 4),
        "form_z": round(z, 3),
        "form_n": len(ratings),
        "form_avg_rating": round(recent, 2),
    }


def player_features(p: dict, cutoff: datetime | None = None,
                    is_nt_match: bool = False) -> dict:
    """Feature vector lengkap per pemain (availability + attacking + role-aware + NT form +
    league-strength/source-confidence).

    `cutoff` = kickoff match target. Semua fitur match-log HANYA memakai laga
    sebelum cutoff; tanpa cutoff jalur match-log dimatikan (bukan di-fallback ke
    log penuh) supaya tak ada jalan diam-diam menuju look-ahead.
    """
    ss = _season(p)
    has_deep = bool(ss)
    mins = float(p.get("minutes") or 0)
    apps = float(p.get("appearances") or 0)
    rel = round(mins / (mins + _W_MIN_DENOM), 3)
    grp = _pos_group(p.get("position"))
    league = p.get("league")

    npxg90 = _p90(ss, "non_penalty_xg") or _p90(ss, "expected_goals") or p.get("xg_pg") or 0.0
    xa90   = _p90(ss, "expected_assists") or p.get("xa_pg") or 0.0
    shots90 = _p90(ss, "shots") or 0.0
    cc90   = _p90(ss, "chances_created") or 0.0
    tob90  = _p90(ss, "touches_in_opposition_box") or 0.0
    # finishing/creativity over-perform, di-shrink keras (noise)
    goals_t = _val(ss, "goals"); xg_t = _val(ss, "expected_goals")
    ass_t = _val(ss, "assists"); xa_t = _val(ss, "expected_assists")
    g_minus_xg = round((((goals_t or 0) - (xg_t or 0)) / max(apps, 1)) * rel * _FINISH_SHRINK, 4)
    a_minus_xa = round((((ass_t or 0) - (xa_t or 0)) / max(apps, 1)) * rel * _FINISH_SHRINK, 4)

    # defensive/keeper feature (untuk debug + missing/gk; bukan λ-for)
    da90 = _p90(ss, "defensive_actions") or 0.0
    rec90 = _p90(ss, "recoveries") or 0.0
    aer90 = _p90(ss, "aerials_won") or 0.0
    xga_on = _val(ss, "expected_goals_conceded")   # xG against while on pitch (total)
    gc_on  = _val(ss, "goals_conceded")
    goals_prevented = round((xga_on - gc_on), 2) if (xga_on is not None and gc_on is not None) else None

    # match-log FotMob, di-guard point-in-time (kosong bila cutoff None / killswitch off)
    log = _parse_match_log(p) if (_LOG_FEATURES_ON and cutoff is not None) else []
    # menit & form diambil dari kompetisi SEJENIS: rotasi klub tak diprediksi oleh
    # menit di turnamen NT, dan sebaliknya.
    log_same_comp = _log_before(log, cutoff, want_nt=is_nt_match)
    exp_min_log = _expected_minutes_from_log(log_same_comp)
    form = _form_adjustment(log_same_comp, p.get("avg_rating"))

    # NT recent form dari match-log — PIT-filtered (dulu memakai log PENUH termasuk
    # laga setelah match target = look-ahead; lihat catatan leak di CLAUDE.md).
    nt = _nt_recent(_log_before(log, cutoff, want_nt=True))

    # role-aware ATTACKING impact (untuk λ-for) — di-shrink ke baseline posisi
    wn, wa, wt = _ATT_ROLE.get(grp, (0.5, 0.5, 0.0))
    raw_att = wn * npxg90 + wa * xa90 + wt * (tob90 / _TOUCHES_SCALE) + g_minus_xg + a_minus_xa
    base = _POS_BASELINE.get(grp, 0.15)
    att_impact = round(rel * raw_att + (1 - rel) * base, 4)

    # #1 league-strength rescale (default 1.0) — delta pakai adjusted, bukan raw
    # #2 form match-log (rating last-N vs musim) — modifier kecil ber-shrink, di
    # ATAS impact musim; season tetap tulang punggung.
    lsf = _league_strength(league)
    adj_impact = round(att_impact * lsf * form["form_factor"], 4)

    return {
        "name": p.get("player_name"), "pos": grp,
        # Absence lineage is carried through the math report so ownership can
        # be decided on the same event that entered this module.  It does not
        # change any player-impact formula.
        "player_id": p.get("fotmob_player_id") or p.get("player_id"),
        "absence_id": p.get("absence_id"),
        "absence_source": p.get("absence_source") or p.get("source"),
        "league": league, "competition_tier": _competition_tier(league),
        "league_strength_factor": lsf,
        "source_confidence": _source_confidence(p, has_deep, apps),
        "minutes": int(mins), "matches": int(apps),
        "minutes_per_match": round(mins / apps, 1) if apps else None,
        "reliability": rel,
        "npxg90": round(npxg90, 3), "xa90": round(xa90, 3), "shots90": round(shots90, 2),
        "chances_created90": round(cc90, 3), "touches_box90": round(tob90, 2),
        "goals_minus_xg_shrunk": g_minus_xg, "assists_minus_xa_shrunk": a_minus_xa,
        "def_actions90": round(da90, 2), "recoveries90": round(rec90, 2),
        "aerials90": round(aer90, 2), "goals_prevented": goals_prevented,
        "att_impact": att_impact,                 # raw role impact
        "adjusted_player_impact": adj_impact,     # × league_strength × form (dipakai delta)
        "nt_recent": nt,                          # club vs NT separation (WC)
        # match-log (PIT) — auditable, dan dipakai forward-eval memisah efek form
        "form_factor": form["form_factor"], "form_z": form["form_z"],
        "form_n": form["form_n"], "form_avg_rating": form["form_avg_rating"],
        "log_exp_minutes": exp_min_log[0] if exp_min_log else None,
        "log_exp_minutes_n": exp_min_log[1] if exp_min_log else 0,
        "impact_before_form": round(att_impact * lsf, 4),
    }


def _nt_recent(nt_entries: list[dict], max_matches: int = 12) -> dict:
    """Form NT terakhir dari match-log NT yang SUDAH di-filter PIT oleh pemanggil.

    Dulu fungsi ini mem-parse `recent_matches_json` sendiri tanpa batas tanggal —
    docstring-nya mengklaim "leak-free saat di-filter caller" padahal tak ada satu
    pun pemanggil yang memfilter → form NT memuat laga SESUDAH match target.
    Sekarang input wajib berupa entry pra-cutoff.
    """
    g = mins = apps = 0
    rts = []
    for m in nt_entries:
        if m.get("onBench"):
            continue
        g += m.get("goals") or 0
        mins += m.get("minutesPlayed") or 0
        apps += 1
        rt = _entry_rating(m)
        if rt:
            rts.append(rt)
        if apps >= max_matches:
            break
    return {
        "nt_matches": apps, "nt_minutes": mins, "nt_goals": g,
        "nt_g90": round(g / mins * 90, 3) if mins >= 90 else None,
        "nt_avg_rating": round(sum(rts) / len(rts), 2) if rts else None,
    }


def _expected_minutes(f: dict, is_confirmed: bool) -> tuple[float, str]:
    """#4 leak-safe expected minutes.

    Default (lineup BELUM confirmed = predicted XI): pakai HISTORICAL role — JANGAN
    asumsikan 90 buta & JANGAN pakai menit aktual match ini. Confirmed XI (info sah
    pra-kickoff): starter → 90.

    Sumber historis, berurutan:
      1. match-log FotMob N laga terakhir PRA-CUTOFF (rata-rata menit; entry bangku
         = 0 menit, jadi rotasi ikut terhitung) — mengenali pemain yang BARU turun
         peringkat/naik peran, yang tak terlihat di rata-rata semusim;
      2. proxy musim `minutes/matches` (perilaku lama) bila log tipis (<3 laga).
    """
    log_min = f.get("log_exp_minutes")
    if log_min is not None:
        hist, source = float(log_min), "match_log"
    else:
        hist = min(90.0, f["minutes"] / f["matches"]) if f["matches"] else 0.0
        source = "season_proxy"
    if is_confirmed:
        # XI dikonfirmasi sebelum KO → dia start; ekspektasi ≈90 (floor historis)
        return round(max(hist, 70.0) if hist > 0 else 90.0, 1), f"confirmed_xi:{source}"
    # predicted XI → historical role (rotasi tercermin di hist < 90)
    return round(hist if hist > 0 else 45.0, 1), f"historical_role:{source}"


def _team_report(team_name: str, lineup_players: list[dict], squad_rows: list,
                 lineup_confirmed: bool = False, bench_players: list | None = None,
                 cutoff: datetime | None = None, is_nt_match: bool = False) -> dict:
    starters = [p for p in lineup_players if p.get("is_starting")]
    missing = [p for p in lineup_players if not p.get("is_starting")]

    def _feat(p):
        return player_features(p, cutoff=cutoff, is_nt_match=is_nt_match)

    feats = [_feat(p) for p in starters]
    feats = [f for f in feats if f]

    # bench (pengganti hari ini) → replacement-level per posisi (pemain absen/ditarik
    # diganti dari bangku, bukan rata-rata skuad). Best att-impact bench per posisi.
    bench_feats = [_feat(p) for p in (bench_players or [])]
    bench_feats = [f for f in bench_feats if f]
    bench_by_pos: dict[str, float] = {}
    for bf in bench_feats:
        cur = bench_by_pos.get(bf["pos"])
        if cur is None or bf["adjusted_player_impact"] > cur:
            bench_by_pos[bf["pos"]] = bf["adjusted_player_impact"]
    bench_strength = round(sum(f["adjusted_player_impact"] for f in bench_feats) / len(bench_feats), 4) \
        if bench_feats else None

    # baseline per-posisi dari skuad (replacement baseline) — pakai adjusted_player_impact
    squad_feats = [_feat({
        "player_name": getattr(r, "player_name", None), "position": getattr(r, "position", None),
        "league": getattr(r, "league", None),
        "minutes": getattr(r, "minutes", None), "appearances": getattr(r, "appearances", None),
        "season_stats_json": getattr(r, "season_stats_json", None),
        "recent_matches_json": getattr(r, "recent_matches_json", None),
        "xg_pg": getattr(r, "xg_pg", None), "xa_pg": getattr(r, "xa_pg", None),
        # baseline skuad harus dinilai dengan aturan form yang SAMA seperti XI —
        # kalau tidak, delta = (impact ber-form) − (baseline tanpa form) = bias.
        "avg_rating": getattr(r, "avg_rating", None),
    }) for r in squad_rows]
    pos_baseline = {}
    for grp in ("FWD", "MID", "DEF", "GK"):
        vals = [f["adjusted_player_impact"] for f in squad_feats if f["pos"] == grp and f["minutes"] >= 270]
        pos_baseline[grp] = round(sum(vals) / len(vals), 4) if vals else _POS_BASELINE[grp]

    # replacement delta + expected-minutes contribution per starter
    contribs = []
    for f in feats:
        base = pos_baseline.get(f["pos"], _POS_BASELINE[f["pos"]])
        delta = f["adjusted_player_impact"] - base
        exp_min, exp_src = _expected_minutes(f, lineup_confirmed)
        contrib = round(delta * exp_min / 90.0, 4)
        contribs.append({"name": f["name"], "pos": f["pos"], "delta": round(delta, 4),
                         "exp_min": round(exp_min), "exp_min_source": exp_src,
                         "contribution": contrib, "npxg90": f["npxg90"], "xa90": f["xa90"],
                         "reliability": f["reliability"],
                         "form_factor": f.get("form_factor"), "form_z": f.get("form_z"),
                         "form_n": f.get("form_n"), "log_minutes_n": f.get("log_exp_minutes_n")})
    lineup_att_delta = round(sum(c["contribution"] for c in contribs), 3) if contribs else None
    att_delta_z = round(lineup_att_delta / _SCALE_ATT_DELTA, 3) if lineup_att_delta is not None else None

    # missing losses + GK absence (vs kekuatan normal)
    miss_att = miss_def = 0.0
    gk_absence = 0
    miss_names = []
    missing_contributors = []
    for p in missing:
        mf = _feat(p)
        grp = mf["pos"]; rel = mf["reliability"]
        base = pos_baseline.get(grp, _POS_BASELINE[grp])
        # pengganti = bench di posisi sama bila ada (lebih akurat); else baseline×0.5 (kasar)
        replacement = bench_by_pos.get(grp, base * 0.5)
        att_component = max(0.0, mf["adjusted_player_impact"] - replacement) * rel
        def_component = _DEF_WEIGHT.get(grp, 0.0) * rel
        miss_att += att_component   # att di atas pengganti
        miss_def += def_component
        if grp == "GK" and rel >= 0.4:
            gk_absence = 1
        if rel >= 0.4:
            miss_names.append(f"{mf['name']}({grp})")
        missing_contributors.append({
            "absence_id": mf.get("absence_id"),
            "player_id": mf.get("player_id"),
            "name": mf.get("name"),
            "source": mf.get("absence_source"),
            "position_group": grp,
            "reliability": rel,
            "missing_att_component": round(att_component, 4),
            "missing_def_component": round(def_component, 4),
            "gk_absence_component": bool(grp == "GK" and rel >= 0.4),
        })
    miss_att, miss_def = round(miss_att, 3), round(miss_def, 3)

    cov = round(sum(min(float(p.get("minutes") or 0), 990) for p in starters) / (11 * 990), 3) if starters else 0.0
    avg_rel = round(sum(f["reliability"] for f in feats) / len(feats), 3) if feats else 0.0
    n_att = sum(1 for f in feats if f["npxg90"] or f["xa90"])
    avg_src_conf = round(sum(f["source_confidence"] for f in feats) / len(feats), 3) if feats else 0.0

    if not starters or n_att == 0:
        status = "SKIPPED"
    elif cov >= _ACT_COVERAGE and avg_rel >= _ACT_RELIABILITY and n_att >= _ACT_ATT_DATA:
        status = "ACTIVE"
    elif cov >= _LOW_COVERAGE:
        status = "LOW_CONFIDENCE"
    else:
        status = "PROMPT_ONLY"

    injected = (status == "ACTIVE")     # #2: hanya ACTIVE yg masuk λ
    contribs_sorted = sorted(contribs, key=lambda c: c["contribution"], reverse=True)
    return {
        "team": team_name, "status": status, "injected_into_lambda": injected,
        "coverage_score": cov, "reliability_score": avg_rel,
        "source_confidence_avg": avg_src_conf,
        "n_starters": len(starters), "n_att_data": n_att,
        "lineup_confirmed": lineup_confirmed,
        "expected_minutes_source": ("confirmed" if lineup_confirmed else "historical_role"),
        "lineup_att_delta": lineup_att_delta, "att_delta_z": att_delta_z,
        "missing_att_loss": miss_att, "missing_def_loss": miss_def,
        "missing_att_z": round(miss_att / _SCALE_MISS_ATT, 3),
        "missing_def_z": round(miss_def / _SCALE_MISS_DEF, 3),
        "gk_absence_flag": gk_absence, "missing_key": miss_names,
        "missing_contributors": missing_contributors,
        "replacement_baseline": pos_baseline,
        "n_bench": len(bench_feats), "bench_strength": bench_strength,
        "bench_by_pos": {k: round(v, 4) for k, v in bench_by_pos.items()},
        "top_positive": contribs_sorted[:3],
        "top_negative": contribs_sorted[-3:][::-1] if len(contribs_sorted) >= 1 else [],
        "features": feats,
        # observabilitas match-log — dipakai forward-eval memisahkan efek form/menit
        "matchlog": {
            "enabled": bool(_LOG_FEATURES_ON and cutoff is not None),
            "cutoff": cutoff.isoformat() if cutoff else None,
            "starters_with_log_minutes": sum(1 for f in feats if f.get("log_exp_minutes") is not None),
            "starters_with_form": sum(1 for f in feats if (f.get("form_n") or 0) >= _LOG_MIN_FOR_FORM),
            "mean_form_factor": round(
                sum(f.get("form_factor") or 1.0 for f in feats) / len(feats), 4) if feats else None,
            # delta versi TANPA form → shadow untuk A/B tanpa re-run pipeline
            "lineup_att_delta_no_form": round(sum(
                (f["impact_before_form"] - pos_baseline.get(f["pos"], _POS_BASELINE[f["pos"]]))
                * _expected_minutes(f, lineup_confirmed)[0] / 90.0
                for f in feats), 3) if feats else None,
        },
    }


def _clamp(m):
    return round(max(_CLAMP[0], min(_CLAMP[1], m)), 4)


def _variant_mults(own, opp):
    """#3 shadow variants — semua dihitung, produksi pakai 'full'."""
    z_att = max(-1.0, min(1.0, own.get("att_delta_z") or 0.0))
    z_ma = own.get("missing_att_z") or 0.0
    # A LOW_CONFIDENCE/PROMPT_ONLY/SKIPPED team must not inject its defensive
    # absences indirectly through the opponent multiplier.  Otherwise the
    # event is simultaneously eligible for legacy fallback and still present
    # in player-module lambda, recreating the double count cross-side.
    opp_ok = opp.get("status") == "ACTIVE"
    z_od = (opp.get("missing_def_z") or 0.0) if opp_ok else 0.0
    gk = (opp.get("gk_absence_flag") or 0) if opp_ok else 0
    # varian tanpa form (match-log OFF) — pembanding A/B di snapshot, tidak dipakai produksi
    _delta_nf = (own.get("matchlog") or {}).get("lineup_att_delta_no_form")
    z_att_nf = max(-1.0, min(1.0, (_delta_nf / _SCALE_ATT_DELTA) if _delta_nf is not None else z_att))
    return {
        "team_only": 1.0,
        "missing_only": _clamp(math.exp(-_BETA_MISS_ATT * z_ma + _BETA_OPP_DEF * z_od + _BETA_GK * gk)),
        "lineup_delta": _clamp(math.exp(_BETA_ATT * z_att)),
        "lineup_delta_no_form": _clamp(math.exp(_BETA_ATT * z_att_nf)),
        "full_player_module": _clamp(math.exp(
            _BETA_ATT * z_att - _BETA_MISS_ATT * z_ma + _BETA_OPP_DEF * z_od + _BETA_GK * gk)),
    }


def _multiplier(own, opp):
    return _variant_mults(own, opp)["full_player_module"]


def compute_player_module(home_team, away_team, home_players, away_players,
                          home_squad_rows, away_squad_rows,
                          home_lineup_confirmed: bool = False,
                          away_lineup_confirmed: bool = False,
                          home_bench_players: list | None = None,
                          away_bench_players: list | None = None,
                          cutoff: "datetime | str | None" = None,
                          match_league: str | None = None) -> dict:
    """`cutoff` = kickoff match target; TANPA itu semua fitur match-log dimatikan
    (fail-closed terhadap look-ahead, bukan diam-diam memakai log penuh)."""
    cutoff_dt = _as_utc(cutoff)
    is_nt = any(h in (match_league or "").lower() for h in _NT_LEAGUE_HINTS)
    h = _team_report(home_team, home_players or [], home_squad_rows or [], home_lineup_confirmed,
                     bench_players=home_bench_players, cutoff=cutoff_dt, is_nt_match=is_nt)
    a = _team_report(away_team, away_players or [], away_squad_rows or [], away_lineup_confirmed,
                     bench_players=away_bench_players, cutoff=cutoff_dt, is_nt_match=is_nt)
    h_var, a_var = _variant_mults(h, a), _variant_mults(a, h)
    h_mult, a_mult = h_var["full_player_module"], a_var["full_player_module"]
    h["player_lambda_multiplier"], a["player_lambda_multiplier"] = h_mult, a_mult
    h["shadow_variants"], a["shadow_variants"] = h_var, a_var

    reasons = []
    for side, rep in (("Home", h), ("Away", a)):
        if rep["att_delta_z"] is not None and abs(rep["att_delta_z"]) >= 0.5:
            tp = rep["top_positive"][0]["name"] if rep["top_positive"] else "?"
            reasons.append(f"{side} lineup attacking delta {'DI ATAS' if rep['att_delta_z']>0 else 'DI BAWAH'} "
                           f"baseline (z={rep['att_delta_z']:+.2f}; top: {tp})")
        if rep["gk_absence_flag"]:
            reasons.append(f"{side} GK utama absen")
        if rep["missing_key"]:
            reasons.append(f"{side} absen: {', '.join(rep['missing_key'][:3])}")
        if rep["status"] in ("LOW_CONFIDENCE", "PROMPT_ONLY", "SKIPPED"):
            reasons.append(f"{side} coverage tipis ({rep['coverage_score']}) → {rep['status']}, tidak masuk λ")

    overall = "ACTIVE" if "ACTIVE" in (h["status"], a["status"]) else \
        ("LOW_CONFIDENCE" if "LOW_CONFIDENCE" in (h["status"], a["status"]) else
         ("PROMPT_ONLY" if "PROMPT_ONLY" in (h["status"], a["status"]) else "SKIPPED"))

    def _dbg(rep, mult):
        # #2: top contributors hanya valid utk model bila ACTIVE; sisanya informational
        note = None if rep["injected_into_lambda"] else \
            "informational only, not injected into lambda"
        return {"status": rep["status"], "injected_into_lambda": rep["injected_into_lambda"],
                "coverage": rep["coverage_score"], "reliability": rep["reliability_score"],
                "source_confidence_avg": rep["source_confidence_avg"],
                "lineup_confirmed": rep["lineup_confirmed"],
                "expected_minutes_source": rep["expected_minutes_source"],
                "multiplier": mult, "shadow_variants": rep["shadow_variants"],
                "replacement_baseline": rep["replacement_baseline"],
                "n_bench": rep["n_bench"], "bench_strength": rep["bench_strength"],
                "contributors_note": note,
                "top_positive": [f"{c['name']}({c['pos']}) Δ{c['delta']:+.2f}" for c in rep["top_positive"]],
                "top_negative": [f"{c['name']}({c['pos']}) Δ{c['delta']:+.2f}" for c in rep["top_negative"]],
                "missing": rep["missing_key"]}

    return {
        "player_module_status": overall,
        "home_player_lambda_multiplier": h_mult, "away_player_lambda_multiplier": a_mult,
        "player_coverage_score": {"home": h["coverage_score"], "away": a["coverage_score"]},
        "player_reliability_score": {"home": h["reliability_score"], "away": a["reliability_score"]},
        "lineup_att_delta": {"home": h["lineup_att_delta"], "away": a["lineup_att_delta"]},
        "missing_att_loss": {"home": h["missing_att_loss"], "away": a["missing_att_loss"]},
        "missing_def_loss": {"home": h["missing_def_loss"], "away": a["missing_def_loss"]},
        "gk_absence_flag": {"home": h["gk_absence_flag"], "away": a["gk_absence_flag"]},
        # #3 shadow variants top-level (siap di-snapshot + dievaluasi harness)
        "shadow_variants": {"home": h_var, "away": a_var},
        "matchlog": {"home": h["matchlog"], "away": a["matchlog"]},
        "player_module_reasons": reasons,
        "home": h, "away": a,
        "debug": {"home": _dbg(h, h_mult), "away": _dbg(a, a_mult), "reasons": reasons},
        "lambda_applied": {"home": False, "away": False},
    }
