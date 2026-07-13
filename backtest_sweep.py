"""
Backtest sweep — Championship toggle comparison.

Skenario:
  A: floor=0.0  AH=on   (no edge floor — semua O/U compete for BB)
  B: floor=1.5  AH=on   (current default)
  C: floor=3.0  AH=on   (stricter floor)
  D: floor=1.5  AH=off  (AH shallow gate dimatikan)

Run: venv/bin/python -u backtest_sweep.py
"""

import subprocess, requests, json, sys, os

API_BASE = "http://localhost:8001/api"

SCENARIOS = [
    {"label": "A  floor=0.0  AH=on ", "ou_edge_floor": 0.0, "ah_shallow_gate": 1},
    {"label": "B  floor=1.5  AH=on ", "ou_edge_floor": 1.5, "ah_shallow_gate": 1},
    {"label": "C  floor=3.0  AH=on ", "ou_edge_floor": 3.0, "ah_shallow_gate": 1},
    {"label": "D  floor=1.5  AH=off", "ou_edge_floor": 1.5, "ah_shallow_gate": 0},
]


def set_toggle(floor: float, ah: int):
    r = requests.post(f"{API_BASE}/eval/toggle",
                      params={"ou_edge_floor": floor, "ah_shallow_gate": ah}, timeout=10)
    r.raise_for_status()
    return r.json()["current"]


results = []

for sc in SCENARIOS:
    print(f"\n{'='*62}")
    print(f"  Skenario {sc['label']}")
    print(f"{'='*62}")
    sys.stdout.flush()

    cfg = set_toggle(sc["ou_edge_floor"], sc["ah_shallow_gate"])
    print(f"  Toggle aktif: {cfg}")
    sys.stdout.flush()

    proc = subprocess.run(
        ["venv/bin/python", "-u", "backtest_champ.py", "--batch", "6"],
        timeout=900,
    )

    try:
        with open("logs/backtest_champ.json") as f:
            d = json.load(f)
    except Exception as e:
        print(f"  JSON read error: {e}")
        results.append({"label": sc["label"]})
        continue

    bb    = d.get("best_bet", {})
    bb_mk = d.get("best_bet_by_market", {})
    ou_mk = bb_mk.get("over_under", {})
    ah_mk = bb_mk.get("asian_handicap", {})
    ou_pm = d.get("per_market", {}).get("over_under", {})

    results.append({
        "label":        sc["label"],
        "floor":        sc["ou_edge_floor"],
        "ah":           sc["ah_shallow_gate"],
        "bb_acc":       bb.get("acc"),
        "bb_win":       bb.get("win"),
        "bb_lose":      bb.get("lose"),
        "bb_push":      bb.get("push"),
        "ou_acc":       round(ou_pm.get("correct", 0) / max(ou_pm.get("eval", 1), 1) * 100),
        "ou_floored":   d.get("ou_floored"),
        "bb_ou_acc":    ou_mk.get("acc"),
        "bb_ou_win":    ou_mk.get("win"),
        "bb_ou_lose":   ou_mk.get("lose"),
        "bb_ah_acc":    ah_mk.get("acc"),
        "bb_ah_win":    ah_mk.get("win"),
        "bb_ah_lose":   ah_mk.get("lose"),
    })

# Reset default
set_toggle(1.5, 1)
print("\n  Toggle reset ke default (floor=1.5, AH=on)\n")

# ── Comparison table ─────────────────────────────────────────────────────────
def fmt(win, lose, acc):
    ev = (win or 0) + (lose or 0)
    return f"{acc}% ({win}/{ev})" if acc is not None else "?"

print("="*80)
print("  COMPARISON TABLE — Championship, no LLM")
print("="*80)
hdr = f"  {'Skenario':<22}  {'BB overall':>16}  {'push':>5}  {'OU acc':>6}  {'floored':>7}  {'BB/OU':>14}  {'BB/AH':>14}"
print(hdr)
print("  " + "-"*76)
for r in results:
    bb_str   = fmt(r.get("bb_win"), r.get("bb_lose"), r.get("bb_acc"))
    ou_bb_s  = fmt(r.get("bb_ou_win"), r.get("bb_ou_lose"), r.get("bb_ou_acc"))
    ah_bb_s  = fmt(r.get("bb_ah_win"), r.get("bb_ah_lose"), r.get("bb_ah_acc"))
    print(f"  {r['label']}  {bb_str:>16}  {str(r.get('bb_push','?')):>5}  "
          f"{str(r.get('ou_acc','?')):>5}%  {str(r.get('ou_floored','?')):>7}  "
          f"{ou_bb_s:>14}  {ah_bb_s}")
print()
