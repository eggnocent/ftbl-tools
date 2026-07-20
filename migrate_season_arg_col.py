"""
Migrasi season Liga Profesional (Argentina) & Liga BetPlay (Kolombia) → kalender.

Masalah (ditemukan 2026-07-19): kedua liga TIDAK ada di `_CALENDAR_YEAR_LEAGUES`
padahal liga kalender (Feb–Des) → `canonical_season()` memberi format Eropa
"2026-2027". Akibatnya baris TeamStats pecah dua label untuk MUSIM RIIL YANG SAMA:
  • "2025-2026" — punya xG (TSDL) + sc_* lama
  • "2026-2027" — sc_* segar (bulk scrape 2026-07-19), xG NULL
Read-path prediksi me-resolve ke "2026-2027" → xG hilang diam-diam.

Migrasi: merge kolom-wise per (tim, liga) → season "2026".
  - Tim di KEDUA baris: nilai baris BARU menang; kolom yang NULL di baru diisi
    dari baris lama (praktis: xG lama terselamatkan, sc_* tetap yang segar).
  - Tim hanya di salah satu: baris itu di-relabel "2026".
Idempotent: baris yang sudah season="2026" dilewati.

Jalankan:
  venv/bin/python -u migrate_season_arg_col.py            # dry-run (default)
  venv/bin/python -u migrate_season_arg_col.py --apply    # tulis perubahan
"""
import argparse
import sqlite3

LEAGUES = ["Liga Profesional", "Liga BetPlay"]
OLD_SEASONS = ("2025-2026", "2026-2027")
TARGET = "2026"
SKIP_COLS = {"id", "team_name", "league", "season", "created_at"}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="tulis perubahan (default dry-run)")
    ap.add_argument("--db", default="football.db")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cols = [r[1] for r in cur.execute("PRAGMA table_info(team_stats)")]
    data_cols = [c for c in cols if c not in SKIP_COLS]

    total_merged = total_relabel = total_deleted = 0
    for lg in LEAGUES:
        rows = cur.execute(
            "SELECT * FROM team_stats WHERE league = ? AND season IN (?, ?)",
            (lg, *OLD_SEASONS),
        ).fetchall()
        if not rows:
            print(f"[{lg}] tidak ada baris {OLD_SEASONS} — skip")
            continue

        by_team: dict[str, dict[str, sqlite3.Row]] = {}
        for r in rows:
            by_team.setdefault(r["team_name"], {})[r["season"]] = r

        merged = relabel = deleted = 0
        for team, per_season in by_team.items():
            old = per_season.get("2025-2026")
            new = per_season.get("2026-2027")

            if old is not None and new is not None:
                # kolom NULL di baris baru → isi dari baris lama (xG terselamatkan)
                fills = {c: old[c] for c in data_cols
                         if new[c] is None and old[c] is not None}
                if args.apply:
                    if fills:
                        sets = ", ".join(f"{c} = ?" for c in fills)
                        cur.execute(
                            f"UPDATE team_stats SET {sets}, season = ? WHERE id = ?",
                            (*fills.values(), TARGET, new["id"]),
                        )
                    else:
                        cur.execute("UPDATE team_stats SET season = ? WHERE id = ?",
                                    (TARGET, new["id"]))
                    cur.execute("DELETE FROM team_stats WHERE id = ?", (old["id"],))
                merged += 1
                deleted += 1
                if merged <= 3:
                    xg = fills.get("xg_per_match")
                    print(f"  [{lg}] merge {team:<28} kolom-dari-lama={len(fills):<3}"
                          + (f" xg_per_match={xg}" if xg is not None else ""))
            else:
                row = old or new
                if args.apply:
                    cur.execute("UPDATE team_stats SET season = ? WHERE id = ?",
                                (TARGET, row["id"]))
                relabel += 1

        print(f"[{lg}] merge={merged} relabel={relabel} hapus-baris-lama={deleted}")
        total_merged += merged
        total_relabel += relabel
        total_deleted += deleted

    if args.apply:
        conn.commit()
        print("\n=== VERIFIKASI ===")
        for lg in LEAGUES:
            for r in cur.execute(
                """SELECT season, COUNT(*), SUM(xg_per_match > 0), SUM(sc_big_chances_pm IS NOT NULL)
                   FROM team_stats WHERE league = ? AND season NOT IN ('PIT','NT_PIT')
                   GROUP BY season""", (lg,)
            ):
                print(f"  {lg:<20} season={r[0]:<10} n={r[1]:<3} xg>0={r[2]} sc={r[3]}")
    else:
        print(f"\nDRY-RUN — tidak ada perubahan ditulis. "
              f"Rencana: merge={total_merged} relabel={total_relabel} hapus={total_deleted}")
        print("Jalankan dengan --apply untuk menerapkan.")
    conn.close()


if __name__ == "__main__":
    main()
