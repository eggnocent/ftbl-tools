"""
Rapikan mapping provider tim: pindahkan mapping (whoscored/fotmob) dari canonical
ORPHAN → canonical yang BER-MATCH untuk klub yang sama.

Masalah: `teams_canonical` punya entri kembar untuk satu klub nyata —
  • baris dari data provider (nama pendek, ber-country): "Newcastle" (England),
    punya mapping WhoScored, TAPI 0 match;
  • baris dari backfill ESPN (nama panjang, country NULL): "Newcastle United",
    punya 39 match, TAPI tanpa mapping WhoScored.
Akibatnya planner `/scrape/match/{id}/all` menilai match TIDAK ter-mapping →
selalu jatuh ke fallback Sofascore, bahkan untuk Premier League (Tier A).

Fix: PINDAHKAN baris `team_provider_ids` dari orphan ke target ber-match.
Matches TIDAK disentuh (nol risiko re-label); orphan dibiarkan (tak dirujuk lagi).

Gate keyakinan (semua harus lolos):
  1. target ber-match & belum punya mapping provider tsb;
  2. nama mirip: containment token-aware ATAU SequenceMatcher ≥ 0.80;
  3. NEGARA cocok — country orphan == country liga match target
     (peta LEAGUES_BY_COUNTRY). Tanpa gate ini "Newcastle"(England) bisa
     nyasar ke "Newcastle Jets"(Australia).
Pasangan yang tak lolos gate dilaporkan sebagai `review` (tidak diubah).

Jalankan:
  venv/bin/python -u merge_canonical_team_mappings.py                 # dry-run
  venv/bin/python -u merge_canonical_team_mappings.py --apply
  venv/bin/python -u merge_canonical_team_mappings.py --provider fotmob --apply
"""
import argparse
import sqlite3
import sys
from difflib import SequenceMatcher

sys.path.insert(0, "/home/egnooc/Documents/footballTools")
from backend.scraper.espn import LEAGUES_BY_COUNTRY

VERIFIED = ("AUTO_VERIFIED", "MANUAL_APPROVED")
_SUFFIX = {"fc", "afc", "cf", "sc", "ac", "united", "city", "town", "club",
           "hotspur", "albion", "wanderers", "rovers", "county", "athletic"}


# Penulisan negara beda antara teams_canonical (data provider) dan
# LEAGUES_BY_COUNTRY (label UI kita) — samakan sebelum dibandingkan.
_COUNTRY_ALIAS = {
    "united arab emirates": "uae", "united states": "usa", "u.s.a.": "usa",
    "south korea": "korea republic", "korea": "korea republic",
    "czechia": "czech republic", "türkiye": "turkey", "turkiye": "turkey",
    "russian federation": "russia", "china pr": "china",
}


def _country_key(c: str | None) -> str | None:
    if not c:
        return None
    k = c.strip().lower()
    return _COUNTRY_ALIAS.get(k, k)


def _league_country() -> dict[str, str]:
    out = {}
    for country, leagues in LEAGUES_BY_COUNTRY.items():
        for lg in leagues:
            out[lg] = country
    return out


def _norm(s: str) -> str:
    return " ".join(s.lower().replace(".", " ").replace("-", " ").split())


def _core_tokens(s: str) -> set[str]:
    return {t for t in _norm(s).split() if t not in _SUFFIX}


def _name_match(a: str, b: str) -> bool:
    na, nb = _norm(a), _norm(b)
    if na == nb:
        return True
    ta, tb = _core_tokens(a), _core_tokens(b)
    if ta and tb and (ta <= tb or tb <= ta):
        return True
    return SequenceMatcher(None, na, nb).ratio() >= 0.80


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--provider", default="whoscored", choices=["whoscored", "fotmob"])
    ap.add_argument("--db", default="football.db")
    args = ap.parse_args()
    prov = args.provider

    conn = sqlite3.connect(args.db)
    cur = conn.cursor()
    lc = _league_country()

    orphans = cur.execute(f"""
        SELECT tc.id, tc.canonical_name, tc.country FROM teams_canonical tc
        WHERE EXISTS(SELECT 1 FROM team_provider_ids t WHERE t.canonical_team_id = tc.id
                     AND t.provider = ? AND t.status IN {VERIFIED})
          AND NOT EXISTS(SELECT 1 FROM matches m WHERE m.home_canonical_team_id = tc.id
                         OR m.away_canonical_team_id = tc.id)""", (prov,)).fetchall()

    targets = cur.execute(f"""
        SELECT tc.id, tc.canonical_name FROM teams_canonical tc
        WHERE EXISTS(SELECT 1 FROM matches m WHERE m.home_canonical_team_id = tc.id
                     OR m.away_canonical_team_id = tc.id)
          AND NOT EXISTS(SELECT 1 FROM team_provider_ids t WHERE t.canonical_team_id = tc.id
                         AND t.provider = ? AND t.status IN {VERIFIED})""", (prov,)).fetchall()

    # negara tiap target dari liga match-nya (mayoritas)
    tgt_country: dict[int, str | None] = {}
    for tid, _ in targets:
        rows = cur.execute("""SELECT league, COUNT(*) c FROM matches
                              WHERE home_canonical_team_id = ? OR away_canonical_team_id = ?
                              GROUP BY league ORDER BY c DESC""", (tid, tid)).fetchall()
        tgt_country[tid] = next((lc[lg] for lg, _ in rows if lg in lc), None)

    moves, review = [], []
    used_targets: set[int] = set()
    for oid, oname, ocountry in orphans:
        cands = [(tid, tname) for tid, tname in targets
                 if tid not in used_targets and _name_match(oname, tname)]
        if not cands:
            continue
        ok = [(tid, tname) for tid, tname in cands
               if _country_key(ocountry) and _country_key(tgt_country.get(tid)) == _country_key(ocountry)]
        if len(ok) == 1:
            moves.append((oid, oname, ocountry, *ok[0]))
            used_targets.add(ok[0][0])
        else:
            review.append((oid, oname, ocountry, [(t, n, tgt_country.get(t)) for t, n in cands]))

    print(f"provider={prov} | orphan={len(orphans)} target-tanpa-mapping={len(targets)}")
    print(f"  → cocok & lolos gate : {len(moves)}")
    print(f"  → perlu review manual: {len(review)}\n")
    for oid, oname, oc, tid, tname in moves[:15]:
        print(f"   {oname[:24]:<26}({oc[:12]:<12}) [{oid}] → [{tid}] {tname}")
    if len(moves) > 15:
        print(f"   … +{len(moves) - 15} lagi")
    if review:
        print("\n  contoh perlu review (nama mirip tapi negara tak cocok/ambigu):")
        for oid, oname, oc, cands in review[:5]:
            print(f"   {oname} ({oc}) ?→ {[(n, c) for _, n, c in cands][:3]}")

    if args.apply and moves:
        moved = 0
        for oid, _, _, tid, _ in moves:
            cur.execute("""UPDATE team_provider_ids SET canonical_team_id = ?
                           WHERE canonical_team_id = ? AND provider = ?""", (tid, oid, prov))
            moved += cur.rowcount
        conn.commit()
        print(f"\nAPPLIED: {moved} baris team_provider_ids dipindah ke canonical ber-match.")
        left = cur.execute(f"""SELECT COUNT(*) FROM teams_canonical tc
            WHERE EXISTS(SELECT 1 FROM matches m WHERE m.home_canonical_team_id = tc.id
                         OR m.away_canonical_team_id = tc.id)
              AND NOT EXISTS(SELECT 1 FROM team_provider_ids t WHERE t.canonical_team_id = tc.id
                             AND t.provider = ? AND t.status IN {VERIFIED})""", (prov,)).fetchone()[0]
        print(f"Sisa canonical ber-match tanpa mapping {prov}: {left} (dari {len(targets)})")
    elif not args.apply:
        print("\nDRY-RUN — tidak ada perubahan. Tambah --apply untuk menerapkan.")
    conn.close()


if __name__ == "__main__":
    main()
