"""
A/B test A2-core vs produksi — NT point-in-time (anti-leakage).

3 arm, match & PIT-stats IDENTIK:
  P  = Poisson/ensemble murni (argmax / table threshold)
  A  = produksi sekarang (LLM Turn1 arah + Python)  [dari API]
  B  = A2-core: LLM konteks-penuh → probabilitas terkalibrasi (P H/D/A, O2.5, BTTS),
       self-consistency n=3, lalu ensemble linear dgn Poisson (sweep bobot w)

Metrik: akurasi 1x2/OU/BTTS + multiclass Brier 1x2 (kualitas probabilitas).
Output: logs/a2_ab.log + logs/a2_ab_summary.json
"""
import json
import logging
import time

import requests
from dotenv import load_dotenv

load_dotenv()  # WAJIB sebelum import backend: llm_provider baca LLM_PROVIDER/OPENAI_* saat import

from backend.models.database import SessionLocal, Match
from backend.core.formatters.team import _format_team_section
from backend.core.llm_provider import chat_stream
from nt_pit import compute_pit_stats, upsert_pit_row, clear_pit_rows

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(message)s",
    handlers=[logging.FileHandler("logs/a2_ab.log", mode="w"), logging.StreamHandler()],
)
log = logging.getLogger(__name__)

API = "http://localhost:8001/api"
N_SUBSET = int(__import__("os").getenv("N_SUBSET", "80"))
SC_SAMPLES = 3          # self-consistency
SC_TEMP = 0.5
ENS_WEIGHTS = [0.3, 0.5, 0.7]   # bobot LLM dlm ensemble (sweep)

SYS_B = """You are an elite football probabilistic forecaster for INTERNATIONAL (national team) matches.
Output CALIBRATED probabilities — not confident guesses. Rules:
- p_home + p_draw + p_away MUST sum to 1.0 (use decimals 0-1).
- Base rates for international football: Home ~42%, Draw ~27%, Away ~31%. DRAWS ARE COMMON — do not under-weight them.
- You have a documented tendency to OVER-favor home teams. Actively correct for it.
- A Poisson reference is provided as an anchor; adjust ONLY when qualitative signals (form, momentum, venue split, H2H) justify it, and stay calibrated.
Output ONLY JSON: {"p_home":0.00,"p_draw":0.00,"p_away":0.00,"p_over25":0.00,"p_btts_yes":0.00,"reasoning":"<=2 sentences"}"""


def control_predict(mid):
    """Arm A + Poisson source. Return (result_dict) or None."""
    try:
        r = requests.post(f"{API}/predict/{mid}?backtest=true&use_llm_turn1=true", timeout=15)
        tid = r.json()["task_id"]
        t = time.time()
        while time.time() - t < 600:
            time.sleep(2)
            d = requests.get(f"{API}/predict/task/{tid}", timeout=15).json()
            if d.get("status") in ("done", "completed"):
                return d.get("result", d)
            if d.get("error"):
                return None
    except Exception as e:
        log.warning(f"control err {mid}: {e}")
    return None


def llm_probs(home, away, league, hs, as_, pp):
    """Arm B: panggil LLM n=SC_SAMPLES konteks-penuh, rata-ratakan probabilitas."""
    hsec = _format_team_section(home, hs, None, None, "HOME")
    asec = _format_team_section(away, as_, None, None, "AWAY")
    p1 = pp.get("p1x2", {})
    ref = (f"POISSON REFERENCE (anchor): Home {p1.get('home')}% / Draw {p1.get('draw')}% / Away {p1.get('away')}%"
           f" | P(Over2.5)={pp.get('ou_table', {}).get('2.5')}% | P(BTTS Yes)={pp.get('p_btts', {}).get('yes')}%"
           f" | lambda Home={pp.get('lambda_home')} Away={pp.get('lambda_away')}")
    user = f"MATCH: {home} (HOME) vs {away} (AWAY) | {league}\n\n{hsec}\n\n{asec}\n\n{ref}\n\nOutput calibrated JSON probabilities now."
    msgs = [{"role": "system", "content": SYS_B}, {"role": "user", "content": user}]

    vecs = []
    for _ in range(SC_SAMPLES):
        txt = ""
        try:
            for tok in chat_stream(model="gpt-4o-mini", messages=msgs,
                                   options={"temperature": SC_TEMP, "top_p": 0.95, "num_predict": 300},
                                   response_format="json"):
                txt += tok
            j = json.loads(txt[txt.find("{"):txt.rfind("}") + 1])
            ph, pd, pa = float(j["p_home"]), float(j["p_draw"]), float(j["p_away"])
            s = ph + pd + pa
            if s <= 0:
                continue
            vecs.append({
                "1x2": [ph / s, pd / s, pa / s],
                "over": float(j["p_over25"]),
                "btts": float(j["p_btts_yes"]),
            })
        except Exception:
            continue
    if not vecs:
        return None
    n = len(vecs)
    return {
        "1x2": [sum(v["1x2"][i] for v in vecs) / n for i in range(3)],
        "over": sum(v["over"] for v in vecs) / n,
        "btts": sum(v["btts"] for v in vecs) / n,
        "n_valid": n,
    }


def brier3(p, y_idx):
    """Multiclass Brier untuk 1x2. p=[h,d,a] fractions, y_idx=0/1/2."""
    y = [0, 0, 0]; y[y_idx] = 1
    return sum((p[i] - y[i]) ** 2 for i in range(3))


def main():
    db = SessionLocal()
    ids = json.load(open("logs/nt_intl_ids.json"))
    meta = {m.id: m for m in db.query(Match).filter(Match.id.in_(ids)).all()}
    clear_pit_rows(db)

    # arms accumulators
    acc = {a: {"1x2": [0, 0], "ou": [0, 0], "btts": [0, 0]} for a in ["P", "A", "Bllm"]}
    acc.update({f"Bens{w}": {"1x2": [0, 0], "ou": [0, 0], "btts": [0, 0]} for w in ENS_WEIGHTS})
    brier = {a: [] for a in ["P", "Bllm"] + [f"Bens{w}" for w in ENS_WEIGHTS]}
    used = skipped = 0

    log.info(f"A/B A2-core | subset={N_SUBSET} | self-consistency n={SC_SAMPLES} | ensemble w={ENS_WEIGHTS}")
    t0 = time.time()
    for mid in ids:
        if used >= N_SUBSET:
            break
        m = meta[mid]
        hs = compute_pit_stats(db, m.home_team, m.match_date, 3)
        as_ = compute_pit_stats(db, m.away_team, m.match_date, 3)
        if not hs or not as_:
            skipped += 1
            continue
        upsert_pit_row(db, m.home_team, m.league, hs)
        upsert_pit_row(db, m.away_team, m.league, as_)

        res = control_predict(mid)
        if not res:
            skipped += 1
            continue
        pp = res.get("poisson_probs") or {}
        p1 = pp.get("p1x2", {})
        if not p1:
            skipped += 1
            continue

        # actual outcomes
        H, A_ = int(m.home_score), int(m.away_score)
        y_1x2 = 0 if H > A_ else (1 if H == A_ else 2)
        y_over = (H + A_) > 2.5
        y_btts = (H > 0 and A_ > 0)

        # Poisson fractions
        pP = [p1.get("home", 0) / 100, p1.get("draw", 0) / 100, p1.get("away", 0) / 100]
        sP = sum(pP) or 1; pP = [x / sP for x in pP]
        pP_over = (pp.get("ou_table", {}).get("2.5", 50)) / 100
        pP_btts = (pp.get("p_btts", {}).get("yes", 50)) / 100

        # LLM
        B = llm_probs(m.home_team, m.away_team, m.league, hs, as_, pp)
        if not B:
            skipped += 1
            continue

        used += 1

        def score(arm, p1x2, pover, pbtts):
            acc[arm]["1x2"][1] += 1; acc[arm]["1x2"][0] += (p1x2.index(max(p1x2)) == y_1x2)
            acc[arm]["ou"][1] += 1;  acc[arm]["ou"][0] += ((pover > 0.5) == y_over)
            acc[arm]["btts"][1] += 1; acc[arm]["btts"][0] += ((pbtts > 0.5) == y_btts)
            if arm in brier:
                brier[arm].append(brier3(p1x2, y_1x2))

        score("P", pP, pP_over, pP_btts)
        score("Bllm", B["1x2"], B["over"], B["btts"])
        for w in ENS_WEIGHTS:
            pe = [w * B["1x2"][i] + (1 - w) * pP[i] for i in range(3)]
            se = sum(pe) or 1; pe = [x / se for x in pe]
            score(f"Bens{w}", pe, w * B["over"] + (1 - w) * pP_over, w * B["btts"] + (1 - w) * pP_btts)

        # Arm A from control markets correctness
        mk = (res.get("backtest") or {}).get("markets") or {}
        for key, arm_k in [("1x2", "1x2"), ("over_under", "ou"), ("btts", "btts")]:
            c = mk.get(key, {}).get("correct")
            if c is not None:
                acc["A"][arm_k][1] += 1; acc["A"][arm_k][0] += bool(c)

        x = mk.get("1x2", {})
        log.info(f"[{used:3d}] {m.league[:18]:18s} | {m.home_team[:13]:13s} {H}-{A_} {m.away_team[:13]:13s} "
                 f"| y={'HDA'[y_1x2]} | P={'HDA'[pP.index(max(pP))]} Bllm={'HDA'[B['1x2'].index(max(B['1x2']))]} "
                 f"(n={B['n_valid']}) | Pbrier={brier3(pP,y_1x2):.3f} Bbrier={brier3(B['1x2'],y_1x2):.3f}")

    cleared = clear_pit_rows(db)
    dur = time.time() - t0

    def pct(a, k):
        c, t = acc[a][k]
        return f"{c}/{t}={c/t*100:.1f}%" if t else "n/a"

    line = "=" * 74
    log.info(f"\n{line}\nA/B A2-CORE — NT POINT-IN-TIME ({used} matches, {skipped} skipped, {dur/60:.1f} mnt)\n{line}")
    log.info(f"Cleaned {cleared} NT_PIT rows")
    log.info(f"\n{'ARM':10s} {'1x2 acc':16s} {'O/U acc':16s} {'BTTS acc':16s} {'1x2 Brier':10s}")
    for a in ["P", "A", "Bllm"] + [f"Bens{w}" for w in ENS_WEIGHTS]:
        bm = f"{sum(brier[a])/len(brier[a]):.3f}" if brier.get(a) else "—(=P/ctrl)"
        log.info(f"{a:10s} {pct(a,'1x2'):16s} {pct(a,'ou'):16s} {pct(a,'btts'):16s} {bm:10s}")
    log.info("\nBrier lebih RENDAH = probabilitas lebih terkalibrasi. Akurasi lebih TINGGI = lebih baik.")

    out = {"used": used, "skipped": skipped, "n_self_consistency": SC_SAMPLES,
           "acc": {a: {k: acc[a][k] for k in acc[a]} for a in acc},
           "brier_mean": {a: (sum(v)/len(v) if v else None) for a, v in brier.items()}}
    json.dump(out, open("logs/a2_ab_summary.json", "w"), indent=2)
    log.info("\nSummary → logs/a2_ab_summary.json | log → logs/a2_ab.log")


if __name__ == "__main__":
    main()
