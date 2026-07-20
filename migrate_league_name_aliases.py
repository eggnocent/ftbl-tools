"""
Konsolidasi nama liga alias → nama kanonik (satu slug ESPN = satu nama).

Masalah: `LEAGUES` di espn.py punya beberapa slug dengan DUA nama display
(mis. jpn.1 = "J1 League" + "Japanese J.League"). Sebelum whitelist
REFRESH_LEAGUES (2026-07-17) loop refresh men-scrape kedua nama → match untuk
liga yang SAMA terpecah dua label. Efeknya:
  • match berlabel alias tak menemukan TeamStats (tersimpan di nama kanonik)
    → λ jatuh ke default, data_quality turun;
  • pool fit DC-ratings & korpus backtest/akurasi terbelah dua untuk liga sama.

Target = nama yang dipakai refresh (TIERED_LEAGUES / CUP_LEAGUES); bila tak ada,
nama dgn match terbanyak. Kolom yang di-update: matches.league, team_stats.league,
standings.league, player_stats.league (head_to_head.competition dibiarkan — isinya
nama kompetisi bebas dari Sofascore, bukan kunci join liga kita).

AMAN: audit 2026-07-19 menemukan 0 duplikat fixture (home+away+tanggal sama di
dua label) di SEMUA slug → rename murni, tak ada baris yang perlu di-merge/hapus.
Script tetap mengecek ulang dan MENOLAK rename bila duplikat muncul.

Jalankan:
  venv/bin/python -u migrate_league_name_aliases.py            # dry-run
  venv/bin/python -u migrate_league_name_aliases.py --apply
"""
import argparse
import sqlite3
import sys

sys.path.insert(0, "/home/egnooc/Documents/footballTools")
from backend.scraper.espn import LEAGUES, TIERED_LEAGUES, CUP_LEAGUES

TABLES = [("matches", "league"), ("team_stats", "league"),
          ("standings", "league"), ("player_stats", "league")]


def build_plan(cur) -> list[tuple[str, str, list[str]]]:
    by_slug: dict[str, list[str]] = {}
    for name, slug in LEAGUES.items():
        by_slug.setdefault(slug, []).append(name)
    canon = set(TIERED_LEAGUES) | {n for n in LEAGUES if n in CUP_LEAGUES}

    plan = []
    for slug, names in sorted(by_slug.items()):
        if len(names) < 2:
            continue
        counts = {n: cur.execute("SELECT COUNT(*) FROM matches WHERE league = ?", (n,)).fetchone()[0]
                  for n in names}
        target = next((n for n in names if n in canon), max(counts, key=counts.get))
        sources = [n for n in names if n != target
                   and any(cur.execute(f"SELECT COUNT(*) FROM {t} WHERE {col} = ?", (n,)).fetchone()[0]
                           for t, col in TABLES)]
        if sources:
            plan.append((slug, target, sources))
    return plan


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--db", default="football.db")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    cur = conn.cursor()
    plan = build_plan(cur)
    if not plan:
        print("Tidak ada alias tersisa — sudah konsolidasi.")
        return

    total = {t: 0 for t, _ in TABLES}
    blocked = []
    for slug, target, sources in plan:
        print(f"\n{slug}  →  '{target}'")
        for src in sources:
            dups = cur.execute(
                """SELECT COUNT(*) FROM matches a JOIN matches b
                   ON a.home_team = b.home_team AND a.away_team = b.away_team
                   AND substr(a.match_date,1,10) = substr(b.match_date,1,10)
                   WHERE a.league = ? AND b.league = ?""", (src, target)).fetchone()[0]
            if dups:
                blocked.append((src, target, dups))
                print(f"   ⚠ SKIP '{src}': {dups} duplikat fixture — perlu merge manual")
                continue
            per_tab = []
            for tab, col in TABLES:
                n = cur.execute(f"SELECT COUNT(*) FROM {tab} WHERE {col} = ?", (src,)).fetchone()[0]
                if n:
                    per_tab.append(f"{tab}={n}")
                    total[tab] += n
                    if args.apply:
                        cur.execute(f"UPDATE {tab} SET {col} = ? WHERE {col} = ?", (target, src))
            print(f"   '{src}' → {', '.join(per_tab) or 'kosong'}")

    if args.apply:
        conn.commit()
        print("\n=== VERIFIKASI ===")
        leftovers = 0
        for slug, target, sources in plan:
            for src in sources:
                n = cur.execute("SELECT COUNT(*) FROM matches WHERE league = ?", (src,)).fetchone()[0]
                leftovers += n
                if n:
                    print(f"  sisa '{src}': {n} match")
            tn = cur.execute("SELECT COUNT(*) FROM matches WHERE league = ?", (target,)).fetchone()[0]
            print(f"  '{target}': {tn} match")
        print(f"  sisa di nama alias: {leftovers}")
    else:
        print(f"\nDRY-RUN — rencana update: "
              + ", ".join(f"{t}={n}" for t, n in total.items() if n))
        if blocked:
            print(f"  ⚠ {len(blocked)} sumber di-skip karena duplikat")
        print("Jalankan dengan --apply untuk menerapkan.")
    conn.close()


if __name__ == "__main__":
    main()
