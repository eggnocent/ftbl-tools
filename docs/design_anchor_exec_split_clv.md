# Desain: Anchor/Execution Source Split + CLV Schema (review eksternal #4)

Status: **DESIGN** (belum diimplementasi — butuh keputusan sumber dari user).
Tanggal: 2026-06-14.

## Masalah (dari review eksternal)

Sekarang **1xBet dipakai untuk SEMUA peran**:
1. **Anchor/kalibrasi** — λ NT guard di-shrink ke market-implied dari 1xBet (`market_implied_lambdas`); Platt + de-vig (Shin) juga berbasis 1xBet.
2. **Eksekusi & edge** — `detect_value_bets` ukur edge = model_prob − implied(1xBet); CLV = implied_close − implied_open (dua-duanya 1xBet).

**Konsekuensi (sirkularitas):** saat λ di-anchor ke 1xBet lalu edge diukur vs 1xBet juga →
edge sisi yg di-anchor mekanis ≈ 0. "Value discovery" jadi terkompresi by-design. Plus CLV
sekarang = gerak harga 1xBet sendiri (open→close), bukan "apakah kita ngalahin sharp close".

## Prinsip desain

Pisahkan DUA PERAN sumber odds:

| Peran | Sumber | Dipakai untuk |
|-------|--------|---------------|
| **ANCHOR / REFERENCE** (sharp) | konsensus/closing — kandidat: **The Odds API** (consensus lintas-bookmaker) atau closing line | anchor λ NT guard, benchmark kalibrasi, "true prob" reference, sharp-CLV |
| **EXECUTION** (where we bet) | **1xBet** (harga yg benar-benar bisa dimainkan) | edge value-bet, entry price, CLV eksekusi |

Edge sejati = `model/anchor_prob − implied(EXECUTION)`. Kalau anchor (sharp) bilang prob 50%
tapi 1xBet kasih harga implied 45% → ada value 5% di EXECUTION yg nyata (1xBet mispriced vs
sharp). Itu yg mau kita tangkap, bukan model-vs-dirinya-sendiri.

## Constraint NYATA (harus disadari)

**The Odds API coverage TERBATAS**: cuma turnamen besar + 5 liga top (lihat CLAUDE.md
`LEAGUE_MAP`). Untuk liga lain / NT minor → **tak ada sumber anchor terpisah** → fallback ke
single-source (1xBet) → split TAK BISA diterapkan di situ. Jadi split ini **per-match
conditional**: aktif hanya bila kedua sumber tersedia; else degrade ke mode sekarang (jujur
ditandai). Ini bukan kelemahan desain — ini batas data.

## Perubahan Schema (minimal, di atas yg sudah ada)

`MatchOdds` SUDAH punya kolom `source` → bisa simpan banyak sumber per match (1xbet +
the_odds_api). **Tak perlu kolom baru di MatchOdds.**

`Prediction` (tambah kolom, ALTER idempotent — pola init_db existing):
```
exec_implied_prob    REAL   # implied di EXECUTION book (1xBet) utk pick — dasar edge
anchor_implied_prob  REAL   # implied di ANCHOR/sharp (The Odds API consensus) utk pick
exec_odds_close      TEXT   # snapshot closing EXECUTION (rename konseptual odds_at_close)
anchor_odds_open     TEXT   # snapshot anchor saat prediksi (utk sharp-CLV)
anchor_odds_close    TEXT   # snapshot anchor closing
```
(`odds_at_prediction`/`odds_at_close` existing tetap = EXECUTION open/close; dua kolom anchor
baru = sharp. Tak ada breaking change.)

## CLV semantics baru

Tiga metrik (semua per pick, pp):
1. **exec_CLV** = implied(exec_close) − implied(exec_open) — gerak harga di book kita (yg lama).
2. **sharp_CLV** = implied(sharp_close) − implied(exec_open) — **apakah entry kita ngalahin
   sharp closing line** (gold standard CLV; bukti edge paling kuat per literatur).
3. **edge_at_entry** = anchor_implied(open) − exec_implied(open) — value vs sharp saat masuk.

Eval forward: korelasi sharp_CLV>0 konsisten = bukti edge nyata terlepas hasil. `compute_clv`
+ `compute_clv_summary` di-extend hitung ketiganya (degrade graceful bila anchor absen).

## Yang TIDAK berubah (penting)

- Arah pick, λ pipeline (kecuali anchor source utk NT guard bisa pindah ke sharp — opsi).
- Mode single-source (1xBet) tetap fallback default untuk liga tanpa coverage The Odds API.
- de-vig (Shin) — sudah dibenchmark setara (lihat `benchmark_devig.py`).

## Decision points (BUTUH input user)

1. **Sumber ANCHOR**: The Odds API consensus? (satu-satunya yg realistis kita punya, tapi
   coverage terbatas + kuota 500/bln). Atau pakai 1xBet closing sebagai proxy sharp (lebih
   luas tapi bukan konsensus)?
2. **Anchor λ NT guard pindah ke sharp?** Sekarang anchor ke 1xBet. Kalau sharp tersedia,
   anchor ke sharp lebih bener (1xBet bisa jadi yg mispriced). Tapi nambah dependency The
   Odds API di jalur λ.
3. **Kuota**: The Odds API 500 req/bln. Closing-snapshot per match = +1 call. OK utk turnamen
   besar (WC), tapi perlu budget. Batasi ke match high-stakes?

## Rollout (forward-only, konsisten disiplin proyek)

Fase 1: tambah kolom + snapshot anchor saat prediksi & close (dual-source capture).
Fase 2: extend CLV compute (3 metrik) + dashboard.
Fase 3: setelah korpus sharp-CLV numpuk → validasi apakah split mengungkap value yg
single-source sembunyikan. Baru (opsional) pindahkan anchor λ NT guard ke sharp.
